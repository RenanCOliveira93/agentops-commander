"""Every simulator scenario, end to end through the compiled graph (in-memory checkpointer, virtual clock)."""

from __future__ import annotations

import json

import pytest

from agentops_commander.simulator.runner import run_scenario
from agentops_commander.simulator.scenarios import SCENARIOS

BY_NAME = SCENARIOS


@pytest.mark.parametrize("name", sorted(BY_NAME))
def test_scenario_meets_expectation(name, static):
    run = run_scenario(BY_NAME[name], static=static)
    assert run.check() == [], run.summary()


@pytest.mark.parametrize("name", sorted(BY_NAME))
def test_no_secret_in_state_audit_or_checkpoints(name, static):
    run = run_scenario(BY_NAME[name], static=static)
    secret = run.env.world.api_token
    assert secret not in json.dumps(run.state, default=str)
    assert secret not in json.dumps([e.as_dict() for e in run.audit_events()], default=str)
    for snap in run.env.runtime.graph.get_state_history(run.env.runtime.config(run.result.thread_id)):
        assert secret not in json.dumps(snap.values, default=str)


@pytest.mark.parametrize("name", ["bad_deploy_rollback", "duplicate_tool_loop", "crash_resume", "rate_limited_metrics"])
def test_scenarios_are_reproducible(name, static):
    def fingerprint(run):
        s = run.summary()
        s.pop("wall_s")
        calls = [(c["call_id"], c["tool"], c["status"], c["fingerprint"]) for c in run.state["tool_calls"]]
        return s, calls, [e.hash for e in run.audit_events()]

    assert fingerprint(run_scenario(BY_NAME[name], static=static)) == fingerprint(
        run_scenario(BY_NAME[name], static=static)
    )


def test_every_remediation_was_authorized(static):
    """Policy compliance from the audit trail: each executed remediation has a policy allow or a human approval."""
    for sc in SCENARIOS.values():
        run = run_scenario(sc, static=static)
        events = run.audit_events()
        for ev in (e for e in events if e.event_type == "action.executed"):
            auth = ev.payload["authorization"]
            assert auth in ("policy allowed (low risk)", "approved by a human"), (sc.name, auth)
            if auth == "approved by a human":
                decided = [e for e in events if e.event_type == "approval.decided"]
                assert decided and decided[-1].payload["status"] == "approved"
