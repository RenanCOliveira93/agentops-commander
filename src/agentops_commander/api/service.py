"""``IncidentService``: what the HTTP layer calls. Owns the shared stores and one simulated environment per thread.

Why an environment per thread: the target systems are *simulated*. Each incident runs against a seeded
``SimulatedWorld`` (with its own virtual clock), so a scenario injected through the demo endpoint gets exactly its
world, faults and reasoner mode. Persistence (checkpointer, audit, approvals, idempotency, incident index) is shared
— with ``AGENTOPS_DATABASE_URL`` set, all of it lives in PostgreSQL.

Alerts posted to ``/v1/alerts`` run against the tenant's *fleet*: the world of ``AGENTOPS_SIM_SCENARIO``.

Runs execute on a worker pool; the HTTP request returns ``202`` immediately. A ``SimulatedCrash`` (the simulator's
"process died") is handled like a supervisor would: rebuild the runtime and ``recover`` the thread from its last
checkpoint.

Limitation (documented in the README): the simulated world lives in memory. After an API restart, checkpointed
threads are still readable and resumable, but tools then act on a freshly seeded world.
"""

from __future__ import annotations

import concurrent.futures as cf
import dataclasses
import logging
import threading
from collections.abc import Callable
from typing import Any

from agentops_commander.config import Settings
from agentops_commander.domain import Alert
from agentops_commander.errors import SimulatedCrash
from agentops_commander.factory import Persistence, StaticConfig
from agentops_commander.graph.runtime import GraphRuntime, InputRejected, RunResult, alert_fingerprint
from agentops_commander.persistence.audit import verify_chain
from agentops_commander.security import Principal
from agentops_commander.simulator.env import SimulationEnv
from agentops_commander.simulator.scenarios import SCENARIOS, Scenario

log = logging.getLogger(__name__)
MAX_RECOVERIES = 3


class NotFound(LookupError):
    pass


class Unavailable(RuntimeError):
    pass


class IncidentService:
    def __init__(self, settings: Settings, static: StaticConfig, persistence: Persistence) -> None:
        self.settings = settings
        self.static = static
        self.persistence = persistence
        self._envs: dict[str, SimulationEnv] = {}  # thread_id → environment
        self._fleets: dict[str, SimulationEnv] = {}  # tenant → default fleet environment
        self._lock = threading.Lock()
        self._pool = cf.ThreadPoolExecutor(max_workers=settings.api_workers, thread_name_prefix="incident")
        self._futures: dict[str, cf.Future[Any]] = {}

    def close(self) -> None:
        self._pool.shutdown(wait=True, cancel_futures=False)

    # ------------------------------------------------------------------------------------------------ environments

    def _build_env(self, scenario: Scenario) -> SimulationEnv:
        return SimulationEnv.build(scenario, settings=self.settings, persistence=self.persistence, static=self.static)

    def _fleet(self, tenant: str) -> SimulationEnv:
        with self._lock:
            if tenant not in self._fleets:
                candidates = [SCENARIOS.get(self.settings.sim_scenario), *SCENARIOS.values()]
                scenario = next((s for s in candidates if s and s.world.tenant_id == tenant), None)
                if scenario is None:
                    raise Unavailable(f"no simulated fleet configured for tenant {tenant}")
                world = dataclasses.replace(scenario.world, seed=self.settings.sim_seed)
                self._fleets[tenant] = self._build_env(dataclasses.replace(scenario, world=world))
            return self._fleets[tenant]

    def _env_for(self, thread_id: str, tenant: str) -> SimulationEnv:
        with self._lock:
            env = self._envs.get(thread_id)
        return env or self._fleet(tenant)

    def _runtime(self, thread_id: str, tenant: str) -> GraphRuntime:
        return self._env_for(thread_id, tenant).runtime

    # ------------------------------------------------------------------------------------------------ intake

    def submit_alert(self, principal: Principal, alert: Alert) -> dict[str, Any]:
        env = self._fleet(principal.tenant)
        return self._start(env, principal.tenant, alert, limits=None)

    def run_scenario(self, principal: Principal, name: str, seed: int | None = None) -> dict[str, Any]:
        scenario = SCENARIOS.get(name)
        if scenario is None:
            raise NotFound(f"unknown scenario {name!r}")
        if scenario.world.tenant_id != principal.tenant:
            raise NotFound(f"scenario {name!r} is not defined for tenant {principal.tenant}")
        if seed is not None:
            scenario = dataclasses.replace(scenario, world=dataclasses.replace(scenario.world, seed=seed))
        env = self._build_env(scenario)
        result = self._start(env, principal.tenant, env.world.alert(), limits=scenario.limits)
        return {**result, "scenario": name, "description": scenario.description}

    def _start(self, env: SimulationEnv, tenant: str, alert: Alert, *, limits: dict[str, Any] | None) -> dict[str, Any]:
        fingerprint = alert_fingerprint(tenant, alert)
        incident_id = "inc-" + fingerprint[:12]
        thread_id = f"{tenant}:{incident_id}"
        if self.persistence.incidents.get(tenant, incident_id):
            return {"incident_id": incident_id, "thread_id": thread_id, "status": "duplicate"}
        with self._lock:
            self._envs.setdefault(thread_id, env)
        self._submit(thread_id, lambda: env.runtime.start(tenant, alert, limits=limits), env)
        return {"incident_id": incident_id, "thread_id": thread_id, "status": "accepted"}

    def _submit(self, thread_id: str, fn: Callable[[], RunResult], env: SimulationEnv) -> None:
        def job() -> RunResult | None:
            try:
                return self._supervised(thread_id, fn, env)
            except Exception:
                log.exception("run failed for %s", thread_id)
                raise

        self._futures[thread_id] = self._pool.submit(job)

    @staticmethod
    def _supervised(thread_id: str, fn: Callable[[], RunResult], env: SimulationEnv) -> RunResult:
        try:
            return fn()
        except SimulatedCrash:
            log.warning("simulated crash in %s; recovering from the last checkpoint", thread_id)
        for _ in range(MAX_RECOVERIES):
            try:
                return env.new_process().recover(thread_id)
            except SimulatedCrash:
                log.warning("crashed again during recovery of %s", thread_id)
        raise RuntimeError(f"{thread_id}: gave up after {MAX_RECOVERIES} recoveries")

    def wait(self, incident_id: str, tenant: str, timeout: float = 30.0) -> None:
        """Block until the background run of an incident has paused or finished (tests, CLI demo)."""
        future = self._futures.get(f"{tenant}:{incident_id}")
        if future is not None:
            future.result(timeout=timeout)

    # ------------------------------------------------------------------------------------------------ reads

    def _row(self, principal: Principal, incident_id: str) -> dict[str, Any]:
        row = self.persistence.incidents.get(principal.tenant, incident_id)
        if row is None:
            raise NotFound("incident not found")  # same answer for "other tenant" and "does not exist"
        return row

    def list_incidents(self, principal: Principal, limit: int = 50) -> list[dict[str, Any]]:
        return self.persistence.incidents.list(principal.tenant, limit)

    def get(self, principal: Principal, incident_id: str) -> dict[str, Any]:
        row = self._row(principal, incident_id)
        result = self._runtime(row["thread_id"], principal.tenant).inspect(row["thread_id"])
        s = result.state
        running = (f := self._futures.get(row["thread_id"])) is not None and not f.done()
        return {
            "incident": row,
            "running": running,
            "pending": result.pending,
            "next_nodes": result.next_nodes,
            "state": {
                k: s.get(k)
                for k in (
                    "status",
                    "severity",
                    "incident_type",
                    "affected_services",
                    "hypotheses",
                    "proposed_action",
                    "policy_decision",
                    "approval_status",
                    "approval",
                    "execution_status",
                    "verification_result",
                    "compensation",
                    "escalation_reason",
                    "escalation",
                    "outcome",
                    "step_count",
                    "tool_call_count",
                    "retry_count",
                    "cost_usd",
                    "loop_detected",
                    "timestamps",
                )
            },
            "evidence": s.get("evidence", []),
            "tool_calls": s.get("tool_calls", []),
            "errors": s.get("errors", []),
            "report": s.get("report"),
        }

    def audit(self, principal: Principal, incident_id: str) -> dict[str, Any]:
        self._row(principal, incident_id)
        events = self.persistence.audit.events(principal.tenant, incident_id)
        ok, message = verify_chain(events)
        return {"chain_valid": ok, "message": message, "events": [e.as_dict() for e in events]}

    def history(self, principal: Principal, incident_id: str, limit: int = 100) -> list[dict[str, Any]]:
        row = self._row(principal, incident_id)
        return self._runtime(row["thread_id"], principal.tenant).history(row["thread_id"], limit)

    # ------------------------------------------------------------------------------------------------ human input

    def decide(
        self, principal: Principal, incident_id: str, *, decision: str, action_hash: str, reason: str
    ) -> dict[str, Any]:
        row = self._row(principal, incident_id)
        env = self._env_for(row["thread_id"], principal.tenant)
        self._ensure_idle(row["thread_id"])
        result = self._supervised(
            row["thread_id"],
            lambda: env.runtime.submit_approval(
                row["thread_id"], principal, decision=decision, action_hash=action_hash, reason=reason
            ),
            env,
        )
        return {
            "incident_id": incident_id,
            "status": result.state.get("status"),
            "outcome": result.state.get("outcome"),
            "approval_status": result.state.get("approval_status"),
            "pending": result.pending,
        }

    def supply_info(self, principal: Principal, incident_id: str, values: dict[str, str]) -> dict[str, Any]:
        row = self._row(principal, incident_id)
        env = self._env_for(row["thread_id"], principal.tenant)
        self._ensure_idle(row["thread_id"])
        result = self._supervised(
            row["thread_id"], lambda: env.runtime.submit_info(row["thread_id"], principal, values), env
        )
        return {"incident_id": incident_id, "status": result.state.get("status"), "pending": result.pending}

    def _ensure_idle(self, thread_id: str) -> None:
        f = self._futures.get(thread_id)
        if f is not None and not f.done():
            raise InputRejected("the incident is still running; retry when it is waiting for input")
