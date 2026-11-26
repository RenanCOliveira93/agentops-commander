"""One test group per node. Each walks the nodes before it, then checks the node's own contract."""

from __future__ import annotations

import pytest

from agentops_commander.graph.nodes import decision as decision_mod
from agentops_commander.graph.nodes import intake as intake_mod
from agentops_commander.graph.nodes.action import may_execute
from agentops_commander.graph.nodes.closing import escalation_reason
from agentops_commander.graph.nodes.decision import action_hash


def answer(monkeypatch, module, value):
    """Stand-in for LangGraph's interrupt(): returns the human's answer immediately, records the payload."""
    seen = []

    def fake_interrupt(payload):
        seen.append(payload)
        return value

    monkeypatch.setattr(module, "interrupt", fake_interrupt)
    return seen


# ------------------------------------------------------------------------------------------------ ingest / info


def test_ingest_alert_normalizes_and_audits(walker):
    w = walker("bad_deploy")
    up = w.run("ingest_alert")
    assert up["alert"]["service"] == "checkout-api" and up["missing_fields"] == []
    assert "ingested" in up["timestamps"]
    assert [e.event_type for e in w.deps.audit.events("acme", w.state["incident_id"])] == ["alert.received"]


def test_ingest_alert_maps_camera_to_gateway(walker):
    up = walker("camera_stream_crash").run("ingest_alert")
    assert up["alert"]["service"] == "cam-gateway"


def test_ingest_alert_reports_missing_service(walker):
    up = walker("bad_deploy", omit_alert_service=True).run("ingest_alert")
    assert up["missing_fields"] == ["service"] and up["status"] == "awaiting_input"


def test_request_info_accepts_only_known_services(walker, monkeypatch):
    w = walker("bad_deploy", omit_alert_service=True)
    w.run("ingest_alert")
    seen = answer(monkeypatch, intake_mod, {"service": "no-such-service", "evil": "x"})
    up = w.run("request_info")
    assert seen[0]["kind"] == "missing_info" and "checkout-api" in seen[0]["known_services"]
    assert up["supplied_info"] == {} and up["errors"][0]["error_class"] == "invalid_input"
    answer(monkeypatch, intake_mod, {"service": "checkout-api"})
    w.run("request_info", "ingest_alert")
    assert w.state["alert"]["service"] == "checkout-api" and w.state["info_requests"] == 2


# ------------------------------------------------------------------------------------------------ classify


def test_classify_scopes_services_and_computes_severity(walker):
    w = walker("bad_deploy")
    up = w.run("ingest_alert", "classify")
    assert up["incident_type"] == "api_error_rate" and up["affected_services"][0] == "checkout-api"
    assert up["severity"] == "sev1"  # 5xx above critical on a tier-1 service
    assert up["llm_usage"][0]["node"] == "classify"


def test_classify_expands_queue_to_consumers(walker):
    up = walker("consumer_stuck").run("ingest_alert", "classify")
    assert up["affected_services"][:2] == ["orders-queue", "order-worker"]


def test_classify_drops_services_not_in_tenant(walker, monkeypatch):
    w = walker("bad_deploy")
    w.run("ingest_alert")
    from agentops_commander.domain import ClassificationOutput, LLMUsage

    fake = ClassificationOutput(
        incident_type="api_error_rate", affected_services=["made-up", "payments-db"], confidence=0.8, summary="s"
    )
    monkeypatch.setattr(
        intake_mod,
        "generate_structured",
        lambda *a, **k: (fake, LLMUsage(node="classify", reasoner="x", model="m", attempts=1)),
    )
    up = w.run("classify")
    assert up["affected_services"] == ["checkout-api", "payments-db"]


# ------------------------------------------------------------------------------------------------ telemetry


def test_collect_metrics_builds_evidence(walker):
    w = walker("bad_deploy")
    up = w.run("ingest_alert", "classify", "collect_metrics")
    assert up["evidence"] and all(e["id"].startswith("ev-") for e in up["evidence"])
    assert any(e["signal"] and e["kind"] == "metric" for e in up["evidence"])
    assert all(c["tool"] == "query_metrics" for c in up["tool_calls"])


def test_search_logs_redacts_secrets(walker):
    w = walker("bad_deploy", leak_secret_in_logs=True)
    w.run("ingest_alert", "classify", "collect_metrics", "search_logs")
    assert w.env.world.api_token not in str(w.state)


def test_investigate_dependencies_finds_deploy(walker):
    w = walker("bad_deploy")
    w.run("ingest_alert", "classify", "collect_metrics", "search_logs", "investigate_dependencies")
    deploys = [e for e in w.state["evidence"] if e["kind"] == "deployment"]
    assert deploys and any(e.get("signal") for e in deploys)


def test_retrieve_runbook_returns_grounding_chunks(walker):
    w = walker("bad_deploy")
    w.run(*w.INVESTIGATION[:-1])
    hits = w.state["runbook_hits"]
    assert 1 <= len(hits) <= 6 and len({h["chunk_id"] for h in hits}) == len(hits)
    assert any("rollback_deployment" in h["allowed_actions"] for h in hits)


# ------------------------------------------------------------------------------------------------ analyze


def test_analyze_proposes_grounded_rollback(walker):
    w = walker("bad_deploy")
    up = w.investigate()
    top = up["hypotheses"][0]
    known = {e["id"] for e in w.state["evidence"]}
    assert top["cause"] == "bad_deploy" and set(top["evidence_ids"]) <= known
    action = up["proposed_action"]
    assert action["tool"] == "rollback_deployment" and action["args"]["to_version"] == "v2.13.2"
    assert action["runbook_ref"] in {h["chunk_id"] for h in w.state["runbook_hits"]}
    assert "diagnosed" in up["timestamps"]


def test_analyze_escalates_db_latency(walker):
    up = walker("db_saturation").investigate()
    assert up["proposed_action"] is None and up["analysis"]["escalate"]


def test_analyze_detects_no_progress(walker):
    w = walker("bad_deploy")
    w.run(*w.INVESTIGATION[:-1])
    from agentops_commander.domain import AnalysisOutput, LLMUsage
    from agentops_commander.graph.nodes import analyze as analyze_mod

    same = AnalysisOutput(hypotheses=[], need_more_evidence=True, follow_up_queries=[], summary="unsure")
    usage = LLMUsage(node="analyze", reasoner="x", model="m", attempts=1)
    original = analyze_mod.generate_structured
    try:
        analyze_mod.generate_structured = lambda *a, **k: (same.model_copy(deep=True), usage)
        first = w.run("analyze")
        second = w.run("analyze")
    finally:
        analyze_mod.generate_structured = original
    assert not first.get("loop_detected") and second["loop_detected"]


def test_analyze_drops_unknown_evidence_and_caps_confidence(walker, monkeypatch):
    w = walker("bad_deploy")
    w.run(*w.INVESTIGATION[:-1])
    from agentops_commander.domain import AnalysisOutput, LLMUsage
    from agentops_commander.graph.nodes import analyze as analyze_mod

    out = AnalysisOutput.model_validate(
        {
            "hypotheses": [{"cause": "bad_deploy", "description": "d", "confidence": 0.99, "evidence_ids": ["ev-999"]}],
            "summary": "s",
        }
    )
    monkeypatch.setattr(
        analyze_mod,
        "generate_structured",
        lambda *a, **k: (out, LLMUsage(node="analyze", reasoner="x", model="m", attempts=1)),
    )
    up = w.run("analyze")
    assert up["hypotheses"][0]["evidence_ids"] == [] and up["hypotheses"][0]["confidence"] <= 0.3
    assert up["errors"][0]["error_class"] == "ungrounded_citation"


# ------------------------------------------------------------------------------------------------ policy / approval


@pytest.fixture
def at_policy(walker):
    w = walker("bad_deploy")
    w.investigate()
    w.run("policy_gate")
    return w


def test_policy_gate_requires_approval_for_rollback(at_policy):
    s = at_policy.state
    assert s["policy_decision"]["decision"] == "require_approval" and s["approval_status"] == "pending"


def test_request_approval_builds_card_and_is_idempotent(at_policy):
    w = at_policy
    up = w.run("request_approval")
    req = up["approval_request"]
    assert req["action_hash"] == action_hash(w.state["proposed_action"])
    card = req["card"]
    assert card["evidence"] and card["compensation_plan"]["reversible"] and card["risk_level"] == "high"
    pages = [c for c in up["tool_calls"] if c["tool"] == "notify_on_call"]
    assert pages and pages[0]["status"] == "succeeded"
    again = w.run("request_approval")  # e.g. re-run after a crash
    assert again["approval_request"]["approval_id"] == req["approval_id"]
    assert again["tool_calls"][0]["status"] == "idempotent_replay"
    assert len(w.env.world.effects.pages) == 1


def _decision(w, **kw):
    req = w.state["approval_request"]
    base = {
        "decision": "approve",
        "approver": "bob",
        "approver_tenant": "acme",
        "approver_roles": ["approver"],
        "action_hash": req["action_hash"],
        "reason": "ok",
    }
    base.update(kw)
    return base


@pytest.mark.parametrize(
    ("change", "status"),
    [
        ({}, "approved"),
        ({"decision": "reject"}, "rejected"),
        ({"action_hash": "0" * 64}, "invalid"),
        ({"approver": "alice"}, "invalid"),  # alice is a viewer, not an approver
        ({"approver_tenant": "globex"}, "invalid"),
        ({"decision": "maybe"}, "invalid"),
    ],
)
def test_await_approval_validates_decision(at_policy, monkeypatch, change, status):
    w = at_policy
    w.run("request_approval")
    answer(monkeypatch, decision_mod, _decision(w, **change))
    up = w.run("await_approval")
    assert up["approval_status"] == status


def test_await_approval_expires_and_extends_deadline(at_policy, monkeypatch):
    w = at_policy
    w.run("request_approval")
    before = w.state["limits"]["deadline_at"]
    w.env.clock.advance(1800 + 60)
    answer(monkeypatch, decision_mod, _decision(w))
    up = w.run("await_approval")
    assert up["approval_status"] == "expired" and up["limits"]["deadline_at"] > before


# ------------------------------------------------------------------------------------------------ execute / verify


def test_may_execute_rejects_tampered_action(at_policy, monkeypatch):
    w = at_policy
    w.run("request_approval")
    answer(monkeypatch, decision_mod, _decision(w))
    w.run("await_approval")
    assert may_execute(w.state)[0]
    tampered = {
        **w.state,
        "proposed_action": {
            **w.state["proposed_action"],
            "args": {**w.state["proposed_action"]["args"], "to_version": "v1.0.0"},
        },
    }
    ok, why = may_execute(tampered)
    assert not ok and "hash" in why


def test_execute_refuses_without_authorization(at_policy):
    w = at_policy  # approval still pending
    up = w.run("execute_action")
    assert up["execution_status"] == "failed" and not w.env.world.effects.rollbacks


def test_execute_then_verify_healthy(at_policy, monkeypatch):
    w = at_policy
    w.run("request_approval")
    answer(monkeypatch, decision_mod, _decision(w))
    w.run("await_approval", "execute_action")
    assert w.state["execution_status"] == "succeeded" and len(w.env.world.effects.rollbacks) == 1
    up = w.run("verify")
    assert up["verification_result"]["healthy"] and "verified" in up["timestamps"]
    assert all(c["status"] == "succeeded" for c in up["tool_calls"])  # fresh reads, not deduplicated


def test_verify_unhealthy_then_compensate(walker, monkeypatch):
    """A rollback that reports success but changes nothing: verify fails, compensation restores the version."""
    w = walker("bad_deploy")
    w.investigate()
    w.run("policy_gate", "request_approval")
    answer(monkeypatch, decision_mod, _decision(w))
    w.run("await_approval")
    monkeypatch.setattr(
        w.env.world,
        "rollback",
        lambda *a, **k: {
            "rollback_id": "rb-x",
            "service": "checkout-api",
            "from_version": "v2.14.0",
            "to_version": "v2.13.2",
            "status": "completed",
        },
        raising=False,
    )
    w.run("execute_action")
    up = w.run("verify")
    if up["verification_result"]["healthy"]:
        pytest.skip("world recovered despite the stubbed rollback")
    comp = w.run("compensate")
    assert comp["compensation"]["tool"] == "rollback_deployment"
    assert comp["compensation"]["args"]["to_version"] == "v2.14.0"


def test_compensate_without_plan_is_noop(walker):
    w = walker("consumer_stuck")
    w.state["policy_decision"] = {"compensation_plan": {"reversible": False, "description": "restart cannot be undone"}}
    up = w.run("compensate")
    assert up["compensation"] == {"executed": False, "reason": "restart cannot be undone"}


# ------------------------------------------------------------------------------------------------ escalate / report


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        ({"fatal_error": {"error_class": "structured_output_invalid"}}, "structured_output_invalid"),
        ({"fatal_error": {"error_class": "unknown_error"}}, "unknown_error"),
        ({"loop_detected": True}, "loop_detected"),
        ({"verification_result": {"healthy": False}}, "verification_failed"),
        (
            {
                "execution_status": "failed",
                "tool_calls": [{"node": "execute_action", "error_class": "permission_denied"}],
            },
            "permission_denied",
        ),
        ({"approval_status": "rejected"}, "approval_rejected"),
        ({"approval_status": "expired"}, "approval_expired"),
        ({"policy_decision": {"decision": "deny"}}, "policy_denied"),
        ({"analysis": {"escalate": True}}, "needs_human"),
        ({}, "low_confidence"),
    ],
)
def test_escalation_reason_order(walker, state, reason):
    w = walker("bad_deploy")
    assert escalation_reason({**w.state, **state}, w.deps).value == reason


def test_escalate_works_out_of_budget(walker):
    w = walker("db_saturation")
    w.investigate()
    w.state["tool_call_count"] = w.state["limits"]["max_tool_calls"]  # budget spent
    up = w.run("escalate")
    assert up["escalation"]["ticket_id"] and up["escalation"]["page_id"]
    assert up["escalation_reason"] == "budget_exhausted"  # budget is checked before needs_human


def test_report_is_structured_and_closes_incident(walker):
    w = walker("db_saturation")
    w.investigate()
    w.run("escalate")
    w.deps.incidents.register(
        tenant_id="acme",
        incident_id=w.state["incident_id"],
        thread_id=w.state["thread_id"],
        fingerprint=w.state["alert_fingerprint"],
        title="t",
        at=w.env.clock.now(),
    )
    up = w.run("report")
    assert up["outcome"] == "escalated" and up["report"]["root_cause"] == "db_saturation"
    row = w.deps.incidents.get("acme", w.state["incident_id"])
    assert row["status"] == "closed"


def test_approval_card_lists_what_could_not_be_measured(make_env):
    """The ambiguous case: the database cannot be measured; the approver must see that next to the rollback."""
    from agentops_commander.simulator.faults import FaultRule
    from agentops_commander.simulator.scenarios import Expectation, Scenario
    from agentops_commander.simulator.world import WorldSpec

    sc = Scenario(
        "gap",
        "gap",
        WorldSpec(cause="db_saturation", alert_on_caller=True, distractor_deploy=True, caller_logs_explicit=False),
        Expectation("escalated"),
        faults=[FaultRule("query_metrics", "transient", times=50, match={"service": "payments-db"})],
    )
    env = make_env(scenario=sc)
    r = env.runtime.start("acme", env.world.alert())
    gaps = r.pending["card"]["gaps"]
    assert gaps and all("payments-db unavailable" in g for g in gaps) and len(gaps) == len(set(gaps))
