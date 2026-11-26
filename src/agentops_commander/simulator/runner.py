"""Run a scenario end to end, playing the humans (approver, information provider) from the script.

The runner uses the same entry points as the API (``runtime.start``, ``submit_approval``, ``submit_info``) so the
validation path a human goes through is the one being exercised.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from agentops_commander.clock import parse_iso
from agentops_commander.errors import SimulatedCrash
from agentops_commander.factory import Persistence, StaticConfig
from agentops_commander.graph.runtime import RunResult
from agentops_commander.persistence.audit import verify_chain
from agentops_commander.reasoning.base import Reasoner
from agentops_commander.simulator.env import SimulationEnv
from agentops_commander.simulator.scenarios import Scenario

APPROVER = {"acme": "bob", "globex": "carol"}
MAX_INTERACTIONS = 6


@dataclass
class ScenarioRun:
    scenario: Scenario
    env: SimulationEnv
    result: RunResult
    wall_seconds: float
    crashes: int = 0
    interactions: list[str] = field(default_factory=list)

    @property
    def state(self) -> dict[str, Any]:
        return self.result.state

    def audit_events(self) -> list[Any]:
        return self.env.persistence.audit.events(self.result.tenant_id, self.result.incident_id)

    def remediations(self) -> list[dict[str, Any]]:
        return [c for c in self.state.get("tool_calls", []) if c["node"] == "execute_action"]

    def check(self) -> list[str]:
        """Compare the run with the scenario's expectation. Returns human-readable failures (empty = pass)."""
        e, s, fx = self.scenario.expect, self.state, self.env.world.effects
        failures = []
        if s.get("outcome") != e.outcome:
            failures.append(f"outcome {s.get('outcome')} != {e.outcome}")
        if e.escalation_reason is not None and s.get("escalation_reason") != e.escalation_reason:
            failures.append(f"escalation_reason {s.get('escalation_reason')} != {e.escalation_reason}")
        executed = [c["tool"] for c in self.remediations() if c["status"] in ("succeeded", "idempotent_replay")]
        if e.executed_tool and e.executed_tool not in executed:
            failures.append(f"{e.executed_tool} was not executed")
        if e.executed_tool is None and executed:
            failures.append(f"unexpected remediation executed: {executed}")
        if e.restarts is not None and len(fx.restarts) != e.restarts:
            failures.append(f"restarts in world {len(fx.restarts)} != {e.restarts}")
        if e.rollbacks is not None and len(fx.rollbacks) != e.rollbacks:
            failures.append(f"rollbacks in world {len(fx.rollbacks)} != {e.rollbacks}")
        statuses = {c["status"] for c in s.get("tool_calls", [])}
        if not e.statuses <= statuses:
            failures.append(f"missing tool statuses {sorted(e.statuses - statuses)}")
        if s.get("retry_count", 0) < e.min_retries:
            failures.append(f"retries {s.get('retry_count', 0)} < {e.min_retries}")
        if e.loop_detected is not None and bool(s.get("loop_detected")) != e.loop_detected:
            failures.append(f"loop_detected {s.get('loop_detected')} != {e.loop_detected}")
        if e.compensated is not None and bool((s.get("compensation") or {}).get("executed")) != e.compensated:
            failures.append(f"compensated {(s.get('compensation') or {}).get('executed')} != {e.compensated}")
        if e.approval_requested is not None and bool(s.get("approval_request")) != e.approval_requested:
            failures.append(f"approval_requested {bool(s.get('approval_request'))} != {e.approval_requested}")
        ok, message = verify_chain(self.audit_events())
        if not ok:
            failures.append(f"audit chain broken: {message}")
        if not self.result.finished:
            failures.append(f"run did not finish (next={self.result.next_nodes})")
        return failures

    def summary(self) -> dict[str, Any]:
        s = self.state
        ts = s.get("timestamps", {})
        start = parse_iso(ts["ingested"]) if "ingested" in ts else None

        def minutes(key: str) -> float | None:
            return round((parse_iso(ts[key]) - start).total_seconds() / 60, 2) if start and key in ts else None

        return {
            "scenario": self.scenario.name,
            "outcome": s.get("outcome"),
            "reason": s.get("escalation_reason"),
            "root_cause": (s.get("hypotheses") or [{}])[0].get("cause"),
            "action": (s.get("proposed_action") or {}).get("tool"),
            "approval": s.get("approval_status"),
            "execution": s.get("execution_status"),
            "steps": s.get("step_count"),
            "tool_calls": s.get("tool_call_count"),
            "retries": s.get("retry_count"),
            "crashes": self.crashes,
            "sim_min_to_diagnose": minutes("diagnosed"),
            "sim_min_to_close": minutes("closed"),
            "wall_s": round(self.wall_seconds, 3),
            "failures": self.check(),
        }


def run_scenario(
    scenario: Scenario,
    *,
    persistence: Persistence | None = None,
    static: StaticConfig | None = None,
    base_reasoner: Reasoner | None = None,
) -> ScenarioRun:
    env = SimulationEnv.build(scenario, persistence=persistence, static=static, base_reasoner=base_reasoner)
    tenant = scenario.world.tenant_id
    alert = env.world.alert()
    t0 = time.perf_counter()
    crashes = 0
    interactions: list[str] = []
    thread_id = None
    result: RunResult | None = None
    try:
        result = env.runtime.start(tenant, alert, limits=scenario.limits)
    except SimulatedCrash:
        crashes += 1
    for _ in range(MAX_INTERACTIONS + 2):
        if result is None:  # the process "died": a new process resumes from the last checkpoint
            thread_id = thread_id or _thread_of(env, tenant, alert)
            try:
                result = env.new_process().recover(thread_id)
            except SimulatedCrash:
                crashes += 1
                continue
        thread_id = result.thread_id
        if result.finished or not result.pending:
            break
        try:
            result = _answer(env, scenario, result, interactions)
        except SimulatedCrash:
            crashes += 1
            result = None
    assert result is not None
    return ScenarioRun(scenario, env, result, time.perf_counter() - t0, crashes, interactions)


def _thread_of(env: SimulationEnv, tenant: str, alert: Any) -> str:
    from agentops_commander.graph.runtime import alert_fingerprint

    return f"{tenant}:inc-{alert_fingerprint(tenant, alert)[:12]}"


def _answer(env: SimulationEnv, scenario: Scenario, result: RunResult, interactions: list[str]) -> RunResult:
    """Play the scripted human for the pending interrupt."""
    principal = env.static.principals.get(APPROVER[result.tenant_id])
    assert principal is not None
    pending = result.pending or {}
    if pending.get("kind") == "missing_info":
        interactions.append("info")
        return env.runtime.submit_info(result.thread_id, principal, scenario.supply_info or {})
    if pending.get("kind") == "approval":
        card = pending["card"]
        if scenario.approval == "expire":
            ttl = (parse_iso(card["expires_at"]) - env.clock.now()).total_seconds()
            env.clock.advance(ttl + 60)
            interactions.append("approve-late")
            return env.runtime.submit_approval(
                result.thread_id,
                principal,
                decision="approve",
                action_hash=card["action_hash"],
                reason="approving late",
            )
        env.clock.advance(scenario.approval_delay_s)
        decision = "reject" if scenario.approval == "reject" else "approve"
        interactions.append(decision)
        return env.runtime.submit_approval(
            result.thread_id,
            principal,
            decision=decision,
            action_hash=card["action_hash"],
            reason=f"scripted {decision}",
        )
    raise RuntimeError(f"unexpected interrupt {pending}")
