"""Nodes 10–12: policy_gate, request_approval, await_approval (human in the loop)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from langgraph.types import interrupt
from pydantic import ValidationError

from agentops_commander.clock import iso, parse_iso
from agentops_commander.domain import (
    ApprovalCard,
    ApprovalDecision,
    ApprovalDecisionInput,
    ApprovalRequest,
    ApprovalStatus,
    PolicyVerdict,
    dump,
)
from agentops_commander.graph.deps import AgentDeps
from agentops_commander.graph.nodes.common import current_versions, error
from agentops_commander.observability import metrics
from agentops_commander.tools.base import canonical_json, sha256_hex

REMEDIATION_STATUSES = {"succeeded", "idempotent_replay", "unknown"}


def action_hash(action: dict[str, Any]) -> str:
    """SHA-256 of the canonical (tool, args). The approver approves exactly this hash (docs/adr/0006)."""
    return sha256_hex(canonical_json({"tool": action["tool"], "args": action["args"]}))


def policy_gate(state: dict[str, Any], deps: AgentDeps) -> dict[str, Any]:
    """Deterministic policy evaluation of the proposed action (docs/risk-matrix.md)."""
    action = state["proposed_action"]
    executed = [
        c for c in state.get("tool_calls", []) if c["node"] == "execute_action" and c["status"] in REMEDIATION_STATUSES
    ]
    decision = deps.policy.evaluate(
        action=action,
        tenant=deps.tenant(state),
        incident_id=state["incident_id"],
        affected_services=state.get("affected_services", []),
        runbook_hits=state.get("runbook_hits", []),
        executed_remediations=executed,
        current_versions=current_versions(state),
    )
    metrics.POLICY_DECISIONS.labels(decision.decision.value).inc()
    deps.audit_event(
        state,
        action_hash(action)[:16],
        "policy.decision",
        {"action": action, **decision.model_dump(mode="json", exclude={"impact"})},
        actor="policy",
    )
    approval_status = (
        ApprovalStatus.PENDING if decision.decision == PolicyVerdict.REQUIRE_APPROVAL else ApprovalStatus.NOT_REQUIRED
    )
    return {"policy_decision": dump(decision), "approval_status": approval_status.value}


def request_approval(state: dict[str, Any], deps: AgentDeps) -> dict[str, Any]:
    """Create the approval request and page the approver. Idempotent: safe to run again after a crash.

    * the approval id derives from (thread, action hash) — the store ignores a second insert;
    * the audit event id derives from the approval id;
    * the page uses a derived idempotency key — a second call returns the first page.
    """
    action = state["proposed_action"]
    decision = state["policy_decision"]
    a_hash = action_hash(action)
    approval_id = "apr-" + sha256_hex(f"{state['thread_id']}|{a_hash}")[:16]
    now = deps.clock.now()
    existing = state.get("approval_request")
    expires = (
        parse_iso(existing["expires_at"])
        if existing and existing.get("approval_id") == approval_id
        else now + timedelta(seconds=decision.get("approval_ttl_seconds") or 1800)
    )
    top = (state.get("hypotheses") or [None])[0]
    cited = set(top["evidence_ids"]) if top else set()
    evidence = [
        {k: e[k] for k in ("id", "source", "service", "summary")}
        for e in state.get("evidence", [])
        if e["id"] in cited or e.get("signal")
    ][:10]
    gaps = list(dict.fromkeys(e["summary"] for e in state.get("evidence", []) if e["kind"] == "unavailable"))[:10]
    card = ApprovalCard(
        incident_id=state["incident_id"],
        tenant_id=state["tenant_id"],
        severity=state.get("severity", "sev4"),
        incident_type=state.get("incident_type", "unknown"),
        summary=(state.get("analysis") or {}).get("summary", ""),
        hypothesis=top,
        evidence=evidence,
        gaps=gaps,
        action=action,
        action_hash=a_hash,
        impact=decision.get("impact"),
        risk_level=decision["risk_level"],
        reasons=decision["reasons"],
        compensation_plan=decision.get("compensation_plan"),
        expires_at=iso(expires),
    )
    request = ApprovalRequest(
        approval_id=approval_id, action_hash=a_hash, requested_at=iso(now), expires_at=iso(expires), card=card
    )
    deps.approvals.upsert_request(
        approval_id=approval_id,
        tenant_id=state["tenant_id"],
        incident_id=state["incident_id"],
        thread_id=state["thread_id"],
        action_hash=a_hash,
        action=action,
        risk_level=decision["risk_level"],
        card=dump(card),
        requested_at=now,
        expires_at=expires,
    )
    deps.audit_event(
        state,
        approval_id,
        "approval.requested",
        {
            "approval_id": approval_id,
            "action_hash": a_hash,
            "risk_level": decision["risk_level"],
            "expires_at": iso(expires),
        },
    )
    tenant = deps.tenant(state)
    target = tenant.service(action["args"].get("service"))
    ctx = deps.tool_context(state, "request_approval")
    page = deps.tools.call(
        "notify_on_call",
        {
            "team": target.team if target else "platform",
            "severity": state.get("severity", "sev3"),
            "summary": f"Approval needed for {action['tool']} on {action['args'].get('service')} "
            f"(incident {state['incident_id']}, risk {decision['risk_level']})",
            "incident_id": state["incident_id"],
        },
        ctx,
    )
    errors = (
        []
        if page.ok
        else [
            error(
                deps,
                "request_approval",
                page.error_class or "failed",
                "could not page the approver",
                tool="notify_on_call",
            )
        ]
    )
    return {
        **ctx.state_update(),
        "approval_request": dump(request),
        "approval_status": ApprovalStatus.PENDING.value,
        "status": "awaiting_approval",
        "errors": errors,
        "timestamps": {"approval_requested": iso(now)},
    }


def await_approval(state: dict[str, Any], deps: AgentDeps) -> dict[str, Any]:
    """Pause until a human decides; then validate the decision.

    Only ``interrupt()`` and validation live here (no side effects before the interrupt — this node re-runs from
    the top on resume). The API already authenticated the approver; we re-check what the graph can verify itself.
    """
    request = state["approval_request"]
    payload = interrupt({"kind": "approval", "approval_id": request["approval_id"], "card": request["card"]})

    now = deps.clock.now()
    problems: list[str] = []
    decision: ApprovalDecisionInput | None = None
    try:
        decision = ApprovalDecisionInput.model_validate(payload)
    except ValidationError as exc:
        problems.append(f"malformed decision: {exc.error_count()} validation errors")
    if decision is not None:
        if decision.action_hash != request["action_hash"]:
            problems.append("decision is for a different action (action_hash mismatch)")
        if decision.approver_tenant != state["tenant_id"]:
            problems.append("approver belongs to another tenant")
        if not deps.principals.has_role(decision.approver, state["tenant_id"], "approver"):
            problems.append(f"{decision.approver} does not hold the approver role in {state['tenant_id']}")
    expired = now > parse_iso(request["expires_at"])

    if expired:
        status = ApprovalStatus.EXPIRED
    elif problems or decision is None:
        status = ApprovalStatus.INVALID
    elif decision.decision == "approve":
        status = ApprovalStatus.APPROVED
    else:
        status = ApprovalStatus.REJECTED
    record = ApprovalDecision(
        approval_id=request["approval_id"],
        status=status,
        approver=decision.approver if decision else None,
        decided_at=iso(now),
        reason=(decision.reason if decision else "")[:1000],
        problems=problems,
    )
    deps.approvals.record_decision(
        request["approval_id"], status=status.value, decided_by=record.approver, decided_at=now, reason=record.reason
    )
    deps.audit_event(
        state,
        request["approval_id"],
        "approval.decided",
        dump(record),
        actor=f"human:{record.approver}" if record.approver else "human:unknown",
    )
    metrics.APPROVALS.labels(status.value).inc()
    # Time spent waiting for a human does not consume the investigation deadline: extend it by the wait.
    waited = max((now - parse_iso(request["requested_at"])).total_seconds(), 0.0)
    limits = {
        **state["limits"],
        "deadline_at": iso(parse_iso(state["limits"]["deadline_at"]) + timedelta(seconds=waited)),
    }
    return {
        "approval": dump(record),
        "approval_status": status.value,
        "status": "investigating",
        "limits": limits,
        "timestamps": {"approval_decided": iso(now)},
    }
