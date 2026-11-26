from __future__ import annotations

from datetime import timedelta

import pytest

from agentops_commander.clock import SimClock, iso
from agentops_commander.errors import StructuredOutputError
from agentops_commander.graph import routing
from agentops_commander.graph.guards import budget_exhausted, guard_route, node_guard


@pytest.fixture
def clock():
    return SimClock()


def base(clock, **kw):
    limits = {
        "max_steps": 40,
        "max_tool_calls": 30,
        "max_investigation_rounds": 2,
        "loop_repeat_threshold": 3,
        "deadline_at": iso(clock.now() + timedelta(minutes=15)),
        "max_cost_usd": 0.5,
        "max_total_retries": 10,
    }
    return {"limits": limits, "step_count": 0, "tool_call_count": 0, "retry_count": 0, "cost_usd": 0.0, **kw}


@pytest.mark.parametrize(
    ("kw", "hit"),
    [
        ({}, None),
        ({"step_count": 40}, "max_steps"),
        ({"tool_call_count": 30}, "max_tool_calls"),
        ({"retry_count": 11}, "max_total_retries"),
        ({"cost_usd": 0.5}, "max_cost_usd"),
    ],
)
def test_budget_exhausted(clock, kw, hit):
    reason = budget_exhausted(base(clock, **kw), clock)
    assert (reason is None) if hit is None else (hit in reason)


def test_deadline(clock):
    s = base(clock)
    clock.advance(16 * 60)
    assert "deadline" in budget_exhausted(s, clock)


@pytest.mark.parametrize("kw", [{"fatal_error": {"x": 1}}, {"loop_detected": True}, {"step_count": 99}])
def test_guard_overrides_every_router(clock, kw):
    s = base(
        clock,
        **kw,
        analysis={"need_more_evidence": True},
        pending_follow_ups=[{}],
        proposed_action={"tool": "x"},
        policy_decision={"decision": "allow"},
    )
    assert guard_route(s, clock) == "escalate"
    assert routing.guarded("search_logs")(s, clock) == "escalate"
    assert routing.after_analyze(s, clock) == "escalate"
    assert routing.after_policy(s, clock) == "escalate"


def test_after_ingest(clock):
    assert routing.after_ingest({"missing_fields": []}, clock) == "classify"
    assert routing.after_ingest({"missing_fields": ["service"], "info_requests": 0}, clock) == "request_info"
    assert routing.after_ingest({"missing_fields": ["service"], "info_requests": 2}, clock) == "escalate"


def test_after_analyze(clock):
    follow = {"analysis": {"need_more_evidence": True}, "pending_follow_ups": [{"tool": "search_logs"}]}
    assert routing.after_analyze(base(clock, **follow), clock) == "follow_up"
    assert routing.after_analyze(base(clock, **follow, follow_up_rounds=2), clock) == "escalate"
    assert routing.after_analyze(base(clock, proposed_action={"tool": "x"}, analysis={}), clock) == "policy_gate"
    assert (
        routing.after_analyze(base(clock, analysis={"escalate": True}, proposed_action={"t": 1}), clock) == "escalate"
    )
    assert routing.after_analyze(base(clock, analysis={}), clock) == "escalate"


@pytest.mark.parametrize(
    ("decision", "dest"), [("allow", "execute_action"), ("require_approval", "request_approval"), ("deny", "escalate")]
)
def test_after_policy(clock, decision, dest):
    assert routing.after_policy(base(clock, policy_decision={"decision": decision}), clock) == dest


def test_after_approval_ignores_investigation_deadline(clock):
    s = base(clock, approval_status="approved")
    clock.advance(3600)
    assert routing.after_approval(s, clock) == "execute_action"
    assert routing.after_approval({**s, "approval_status": "rejected"}, clock) == "escalate"


@pytest.mark.parametrize(("status", "dest"), [("succeeded", "verify"), ("unknown", "verify"), ("failed", "escalate")])
def test_after_execute(clock, status, dest):
    assert routing.after_execute({"execution_status": status}, clock) == dest


def test_after_verify(clock):
    plan = {"policy_decision": {"compensation_plan": {"reversible": True}}}
    assert routing.after_verify({"verification_result": {"healthy": True}}, clock) == "report"
    assert routing.after_verify({"verification_result": {"healthy": False}, **plan}, clock) == "compensate"
    assert (
        routing.after_verify({"verification_result": {"healthy": False}, **plan, "compensation": {"x": 1}}, clock)
        == "escalate"
    )
    assert routing.after_verify({"verification_result": {"healthy": False}}, clock) == "escalate"


def test_node_guard_converts_errors_and_counts_steps(clock):
    def ok(state):
        return {"status": "x"}

    def boom(state):
        raise ValueError("bad")

    def invalid(state):
        raise StructuredOutputError("nope", attempts=3, last_output="x")

    assert node_guard("n", ok, clock)({}) == {"status": "x", "step_count": 1}
    up = node_guard("n", boom, clock)({})
    assert up["fatal_error"]["error_class"] == "unknown_error" and up["step_count"] == 1
    assert node_guard("n", invalid, clock)({})["fatal_error"]["error_class"] == "structured_output_invalid"


def test_node_guard_lets_crashes_through(clock):
    from agentops_commander.errors import SimulatedCrash

    def crash(state):
        raise SimulatedCrash()

    with pytest.raises(SimulatedCrash):
        node_guard("n", crash, clock)({})
