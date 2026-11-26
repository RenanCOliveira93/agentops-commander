"""Shared fixtures. Everything runs in memory with a virtual clock unless a test is marked ``postgres``/``redis``."""

from __future__ import annotations

import os
from typing import Any

import pytest

os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")
os.environ.pop("MLFLOW_TRACKING_URI", None)

from agentops_commander.config import Settings  # noqa: E402
from agentops_commander.domain import dump  # noqa: E402
from agentops_commander.factory import StaticConfig, load_static  # noqa: E402
from agentops_commander.graph.runtime import alert_fingerprint  # noqa: E402
from agentops_commander.simulator.env import SimulationEnv  # noqa: E402
from agentops_commander.simulator.scenarios import Expectation, Scenario  # noqa: E402
from agentops_commander.simulator.world import WorldSpec  # noqa: E402


@pytest.fixture(scope="session")
def static() -> StaticConfig:
    return load_static(Settings(database_url="", redis_url=""))


@pytest.fixture
def make_env(static):  # type: ignore[no-untyped-def]
    """Build a SimulationEnv for a cause (or a full Scenario) without running anything."""

    def _make(cause: str = "bad_deploy", *, scenario: Scenario | None = None, **world_kw: Any) -> SimulationEnv:
        sc = scenario or Scenario("test", "test", WorldSpec(cause=cause, **world_kw), Expectation("resolved"))
        return SimulationEnv.build(sc, static=static)

    return _make


def initial_state(env: SimulationEnv, **overrides: Any) -> dict[str, Any]:
    """The state ``GraphRuntime.start`` would create, for calling nodes directly in unit tests."""
    alert = env.world.alert()
    tenant = env.scenario.world.tenant_id
    fp = alert_fingerprint(tenant, alert)
    incident = "inc-" + fp[:12]
    state: dict[str, Any] = {
        "thread_id": f"{tenant}:{incident}",
        "incident_id": incident,
        "tenant_id": tenant,
        "alert": dump(alert),
        "alert_fingerprint": fp,
        "limits": dump(env.runtime.initial_limits()),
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
        "evidence": [],
        "tool_calls": [],
        "tool_results": [],
        "errors": [],
        "timestamps": {},
        "analysis_fingerprints": [],
    }
    state.update(overrides)
    return state


def apply(state: dict[str, Any], update: dict[str, Any]) -> dict[str, Any]:
    """Merge a node's partial update the way LangGraph's reducers would (append lists, add counters)."""
    from agentops_commander.graph.state import keep_first

    additive_lists = {
        "telemetry_queries",
        "tool_calls",
        "tool_results",
        "evidence",
        "analysis_fingerprints",
        "llm_usage",
        "loop_signals",
        "errors",
    }
    additive_numbers = {"step_count", "tool_call_count", "retry_count", "cost_usd", "info_requests"}
    out = dict(state)
    for k, v in update.items():
        if k in additive_lists:
            out[k] = list(out.get(k, [])) + list(v)
        elif k in additive_numbers:
            out[k] = out.get(k, 0) + v
        elif k == "timestamps":
            out[k] = keep_first(out.get(k), v)
        else:
            out[k] = v
    return out


class Walker:
    """Run node functions one at a time against a SimulationEnv, merging updates like the graph does.

    Unit tests of a node call it directly (``walker.run("classify")``) after walking the nodes before it, so the
    state it sees is exactly what the graph would give it — without the graph, routers or checkpointer.
    """

    def __init__(self, env: SimulationEnv, **overrides: Any) -> None:
        from agentops_commander.graph.builder import NODES

        self.env = env
        self.deps = env.runtime.deps
        self.nodes = NODES
        self.state = initial_state(env, **overrides)
        self.updates: dict[str, dict[str, Any]] = {}

    def run(self, *names: str) -> dict[str, Any]:
        update: dict[str, Any] = {}
        for name in names:
            update = self.nodes[name](self.state, deps=self.deps)
            self.updates[name] = update
            self.state = apply(self.state, update)
        return update

    INVESTIGATION = (
        "ingest_alert",
        "classify",
        "collect_metrics",
        "search_logs",
        "investigate_dependencies",
        "retrieve_runbook",
        "analyze",
    )

    def investigate(self) -> dict[str, Any]:
        return self.run(*self.INVESTIGATION)


@pytest.fixture
def walker(make_env):  # type: ignore[no-untyped-def]
    def _walker(cause: str = "bad_deploy", *, scenario: Scenario | None = None, **world_kw: Any) -> Walker:
        return Walker(make_env(cause, scenario=scenario, **world_kw))

    return _walker
