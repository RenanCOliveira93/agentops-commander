"""PolicyEngine: each rule, in order, and the risk matrix. The engine never trusts the reasoner's claims."""

from __future__ import annotations

import pytest

from agentops_commander.policy.engine import PolicyEngine

ROLLBACK_REF = "rb-api-5xx-after-deploy#remediation-rollback"
RESTART_REF = "rb-queue-backlog-consumer#remediation-restart-consumer"


@pytest.fixture
def engine(static):
    return PolicyEngine(static.policy_cfg)


@pytest.fixture
def acme(static):
    return static.catalog.tenant("acme")


def hits(static, *chunk_ids):
    out = []
    for cid in chunk_ids:
        c = static.retriever.runbook_of(cid)
        assert c is not None, cid
        out.append(
            {"chunk_id": c.chunk_id, "runbook_id": c.runbook.id, "allowed_actions": list(c.runbook.allowed_actions)}
        )
    return out


def rollback(**kw):
    args = {"service": "checkout-api", "to_version": "v2.13.2", "reason": "bad release v2.14.0 raised 5xx"}
    args.update(kw)
    return {"tool": "rollback_deployment", "args": args, "rationale": "r", "runbook_ref": ROLLBACK_REF}


def evaluate(engine, tenant, static, action, **kw):
    base = dict(
        action=action,
        tenant=tenant,
        incident_id="inc-1",
        affected_services=["checkout-api"],
        runbook_hits=hits(static, ROLLBACK_REF),
        executed_remediations=[],
        current_versions={"checkout-api": "v2.14.0"},
    )
    base.update(kw)
    return engine.evaluate(**base)


def test_rollback_on_tier1_requires_approval_with_compensation(engine, acme, static):
    d = evaluate(engine, acme, static, rollback())
    assert d.decision == "require_approval" and d.risk_level == "high" and d.requires_approval
    assert d.approval_ttl_seconds == 1800
    assert d.compensation_plan.reversible and d.compensation_plan.args["to_version"] == "v2.14.0"
    assert d.impact.tier == 1 and d.rule_ids[-1] == "R-COMPENSATION"


def test_restart_on_tier2_is_medium(engine, acme, static):
    action = {
        "tool": "restart_service",
        "args": {"service": "order-worker", "reason": "consumer stuck ten minutes"},
        "rationale": "r",
        "runbook_ref": RESTART_REF,
    }
    d = evaluate(
        engine,
        acme,
        static,
        action,
        affected_services=["orders-queue", "order-worker"],
        runbook_hits=hits(static, RESTART_REF),
    )
    assert d.decision == "require_approval" and d.risk_level == "medium" and d.approval_ttl_seconds == 3600
    assert not d.compensation_plan.reversible


@pytest.mark.parametrize(
    ("change", "rule"),
    [
        ({"action": {"tool": "drop_table", "args": {}, "rationale": "r"}}, "R-KNOWN-TOOL"),
        ({"action": {"tool": "query_metrics", "args": {"service": "checkout-api"}, "rationale": "r"}}, "R-KNOWN-TOOL"),
        ({"action": rollback(service="tracking-api")}, "R-TENANT-SCOPE"),
        ({"action": rollback(service="billing-api")}, "R-TARGET-SCOPE"),
        ({"action": {**rollback(), "runbook_ref": None}}, "R-GROUNDING"),
        ({"action": {**rollback(), "runbook_ref": "rb-made-up#x"}}, "R-GROUNDING"),
        ({"runbook_hits": []}, "R-GROUNDING"),
        ({"executed_remediations": [{"tool": "restart_service"}]}, "R-ONE-REMEDIATION"),
        ({"action": rollback(to_version="latest")}, "R-ARGS"),
    ],
)
def test_denials(engine, acme, static, change, rule):
    kw = dict(change)
    action = kw.pop("action", rollback())
    d = evaluate(engine, acme, static, action, **kw)
    assert d.decision == "deny" and d.rule_ids[-1] == rule and not d.requires_approval


def test_grounding_requires_runbook_to_allow_the_tool(engine, acme, static):
    restart_on_api = {
        "tool": "restart_service",
        "args": {"service": "checkout-api", "reason": "restart the api now"},
        "rationale": "r",
        "runbook_ref": ROLLBACK_REF,
    }
    d = evaluate(engine, acme, static, restart_on_api)
    assert d.decision == "deny" and "does not allow restart_service" in d.reasons[0]


def test_change_freeze(engine, acme, static):
    frozen = acme.model_copy(update={"change_freeze": True})
    assert evaluate(engine, frozen, static, rollback()).rule_ids[-1] == "R-FREEZE"


def test_rbac_uses_tenant_permissions(engine, acme, static):
    no_rollback = acme.model_copy(update={"agent_permissions": ["metrics:read", "service:restart"]})
    d = evaluate(engine, no_rollback, static, rollback())
    assert d.decision == "deny" and d.rule_ids[-1] == "R-RBAC"


def test_dependency_of_affected_service_is_in_scope(engine, acme, static):
    # payments-db is a direct dependency of checkout-api, so it passes target scope (then fails grounding).
    d = evaluate(engine, acme, static, rollback(service="payments-db"))
    assert "R-TARGET-SCOPE" in d.rule_ids and d.rule_ids[-1] != "R-TARGET-SCOPE"


def test_compensation_unknown_when_version_unknown(engine, acme, static):
    d = evaluate(engine, acme, static, rollback(), current_versions={})
    assert not d.compensation_plan.reversible
