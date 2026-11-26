"""``GraphRuntime``: start, resume and inspect incident threads.

This is the only place that calls ``graph.invoke``. Responsibilities:

* **Identity and dedup** — derive ``incident_id``/``thread_id`` from the alert fingerprint and register it in the
  incident index; a re-delivered alert returns the existing incident instead of starting a second run.
* **Initial state** — identity fields and the frozen ``RunLimits``.
* **Run lock** — one runner per thread at a time (held while running, released while waiting for a human).
* **Resume** — ``Command(resume=payload)`` continues an interrupted thread; ``invoke(None)`` continues a thread
  whose process died mid-node (LangGraph re-runs the unfinished node from the last checkpoint).
* **Human input validation** — approvals and missing information are checked here *before* resuming (fail fast);
  the nodes check again.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from langgraph.types import Command

from agentops_commander.clock import iso
from agentops_commander.domain import Alert, RunLimits, dump
from agentops_commander.graph.builder import build_graph
from agentops_commander.graph.deps import AgentDeps
from agentops_commander.observability import tracing
from agentops_commander.persistence.locks import InMemoryRunLock, RunLock
from agentops_commander.security import Principal
from agentops_commander.tools.base import sha256_hex


class InputRejected(ValueError):
    """Human input that cannot be accepted (wrong tenant, role, hash, or nothing pending)."""


@dataclass
class RunResult:
    thread_id: str
    incident_id: str
    tenant_id: str
    state: dict[str, Any]
    pending: dict[str, Any] | None = None  # the interrupt payload when the run is paused
    next_nodes: list[str] = field(default_factory=list)
    deduplicated: bool = False

    @property
    def finished(self) -> bool:
        return not self.next_nodes and self.pending is None


def alert_fingerprint(tenant_id: str, alert: Alert) -> str:
    return sha256_hex(f"{tenant_id}|{alert.source}|{alert.dedup_key}")


class GraphRuntime:
    def __init__(self, deps: AgentDeps, checkpointer: Any, lock: RunLock | None = None) -> None:
        self.deps = deps
        self.checkpointer = checkpointer
        self.graph = build_graph(deps, checkpointer)
        self.lock = lock or InMemoryRunLock()

    # --------------------------------------------------------------------------------------------------- config

    def config(self, thread_id: str) -> dict[str, Any]:
        limits = self.deps.policy_cfg.limits
        # recursion_limit is only a backstop: the guard ends the run at max_steps with a report long before.
        return {"configurable": {"thread_id": thread_id}, "recursion_limit": limits.max_steps + 25}

    def initial_limits(self, overrides: dict[str, Any] | None = None) -> RunLimits:
        cfg = self.deps.policy_cfg.limits.model_dump()
        cfg.update(overrides or {})
        deadline = self.deps.clock.now() + timedelta(seconds=cfg.pop("deadline_seconds"))
        return RunLimits(deadline_at=iso(deadline), **cfg)

    # --------------------------------------------------------------------------------------------------- start

    def start(self, tenant_id: str, alert: Alert, *, limits: dict[str, Any] | None = None) -> RunResult:
        self.deps.catalog.tenant(tenant_id)  # unknown tenant → ConfigError
        fingerprint = alert_fingerprint(tenant_id, alert)
        incident_id = "inc-" + fingerprint[:12]
        thread_id = f"{tenant_id}:{incident_id}"
        created, _ = self.deps.incidents.register(
            tenant_id=tenant_id,
            incident_id=incident_id,
            thread_id=thread_id,
            fingerprint=fingerprint,
            title=alert.title,
            at=self.deps.clock.now(),
        )
        if not created:
            result = self.inspect(thread_id)
            result.deduplicated = True
            return result
        initial = {
            "thread_id": thread_id,
            "incident_id": incident_id,
            "tenant_id": tenant_id,
            "alert": dump(alert),
            "alert_fingerprint": fingerprint,
            "limits": dump(self.initial_limits(limits)),
            "status": "investigating",
            "step_count": 0,
            "tool_call_count": 0,
            "retry_count": 0,
            "cost_usd": 0.0,
            "info_requests": 0,
            "investigation_round": 0,
            "follow_up_rounds": 0,
            "loop_detected": False,
            "fatal_error": None,
            "execution_status": "not_started",
            "approval_status": "not_required",
        }
        return self._run(thread_id, initial, kind="start")

    # --------------------------------------------------------------------------------------------------- resume

    def resume(self, thread_id: str, payload: Any) -> RunResult:
        return self._run(thread_id, Command(resume=payload), kind="resume")

    def recover(self, thread_id: str) -> RunResult:
        """Continue a thread whose last run died mid-node (re-runs that node from its last checkpoint)."""
        return self._run(thread_id, None, kind="recover")

    def submit_approval(
        self, thread_id: str, principal: Principal, *, decision: str, action_hash: str, reason: str = ""
    ) -> RunResult:
        current = self.inspect(thread_id)
        if principal.tenant != current.tenant_id:
            raise InputRejected("incident not found")  # do not reveal other tenants' incidents
        if not current.pending or current.pending.get("kind") != "approval":
            raise InputRejected("no approval pending for this incident")
        if not principal.has("approver"):
            raise InputRejected("principal lacks the approver role")
        if decision not in ("approve", "reject"):
            raise InputRejected("decision must be approve or reject")
        if action_hash != current.pending["card"]["action_hash"]:
            raise InputRejected("action_hash does not match the pending approval")
        return self.resume(
            thread_id,
            {
                "decision": decision,
                "approver": principal.id,
                "approver_tenant": principal.tenant,
                "approver_roles": sorted(principal.roles),
                "action_hash": action_hash,
                "reason": reason,
            },
        )

    def submit_info(self, thread_id: str, principal: Principal, values: dict[str, str]) -> RunResult:
        current = self.inspect(thread_id)
        if principal.tenant != current.tenant_id:
            raise InputRejected("incident not found")
        if not current.pending or current.pending.get("kind") != "missing_info":
            raise InputRejected("no information request pending for this incident")
        return self.resume(thread_id, {k: v for k, v in values.items() if k in current.pending["fields"]})

    # --------------------------------------------------------------------------------------------------- inspect

    def inspect(self, thread_id: str) -> RunResult:
        snapshot = self.graph.get_state(self.config(thread_id))
        values = dict(snapshot.values or {})
        pending = next((i.value for task in snapshot.tasks for i in task.interrupts), None)
        tenant_id, _, incident_id = thread_id.partition(":")
        return RunResult(
            thread_id=thread_id,
            incident_id=values.get("incident_id", incident_id),
            tenant_id=values.get("tenant_id", tenant_id),
            state=values,
            pending=pending,
            next_nodes=list(snapshot.next),
        )

    def history(self, thread_id: str, limit: int = 100) -> list[dict[str, Any]]:
        """Checkpoints of a thread, newest first: which node ran, what comes next, a few counters."""
        out = []
        for snap in self.graph.get_state_history(self.config(thread_id), limit=limit):
            meta = snap.metadata or {}
            out.append(
                {
                    "checkpoint_id": snap.config["configurable"].get("checkpoint_id"),
                    "step": meta.get("step"),
                    "source": meta.get("source"),
                    "wrote": sorted((meta.get("writes") or {}).keys()),
                    "next": list(snap.next),
                    "created_at": snap.created_at,
                    "status": (snap.values or {}).get("status"),
                    "step_count": (snap.values or {}).get("step_count"),
                }
            )
        return out

    # --------------------------------------------------------------------------------------------------- run

    def _run(self, thread_id: str, graph_input: Any, *, kind: str) -> RunResult:
        tenant_id = thread_id.partition(":")[0]
        with self.lock.hold(thread_id), tracing.run_span(thread_id, tenant_id, kind) as span:
            self.graph.invoke(graph_input, self.config(thread_id))
            result = self.inspect(thread_id)
            tracing.set_outputs(
                span,
                {
                    "status": result.state.get("status"),
                    "next": result.next_nodes,
                    "pending": (result.pending or {}).get("kind"),
                },
            )
        if result.pending:
            status = "awaiting_approval" if result.pending.get("kind") == "approval" else "awaiting_input"
            self.deps.incidents.update(
                result.tenant_id,
                result.incident_id,
                at=self.deps.clock.now(),
                status=status,
                severity=result.state.get("severity"),
                incident_type=result.state.get("incident_type"),
            )
        return result
