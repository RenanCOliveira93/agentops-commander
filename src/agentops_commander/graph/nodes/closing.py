"""Nodes 16–17: escalate and report. Both always run to the end, even when budgets are exhausted."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from agentops_commander.clock import iso, parse_iso
from agentops_commander.domain import EscalationReason, IncidentReport, Outcome, RunLimits, dump
from agentops_commander.graph.deps import AgentDeps
from agentops_commander.graph.guards import budget_exhausted
from agentops_commander.graph.nodes.common import error, primary_service
from agentops_commander.observability import metrics

# Escalation must be able to open a ticket and page even when the run is out of budget: it gets a small reserve.
ESCALATION_RESERVE_CALLS = 4
ESCALATION_RESERVE_SECONDS = 600


def escalation_reason(state: dict[str, Any], deps: AgentDeps) -> EscalationReason:
    """Why the run is escalating. Ordered: the first matching rule wins (docs/node-catalog.md §16)."""
    fatal = state.get("fatal_error")
    if fatal:
        return (
            EscalationReason.STRUCTURED_OUTPUT_INVALID
            if fatal["error_class"] == "structured_output_invalid"
            else EscalationReason.UNKNOWN_ERROR
        )
    if state.get("loop_detected"):
        return EscalationReason.LOOP_DETECTED
    if state.get("verification_result") and not state["verification_result"]["healthy"]:
        return EscalationReason.VERIFICATION_FAILED
    if state.get("execution_status") == "failed":
        last = next((c for c in reversed(state.get("tool_calls", [])) if c["node"] == "execute_action"), None)
        if last and last.get("error_class") == "permission_denied":
            return EscalationReason.PERMISSION_DENIED
        if last and last.get("error_class") == "budget_exhausted":
            return EscalationReason.BUDGET_EXHAUSTED
        return EscalationReason.EXECUTION_FAILED
    approval = state.get("approval_status")
    if approval == "rejected":
        return EscalationReason.APPROVAL_REJECTED
    if approval == "expired":
        return EscalationReason.APPROVAL_EXPIRED
    if approval == "invalid":
        return EscalationReason.APPROVAL_INVALID
    if (state.get("policy_decision") or {}).get("decision") == "deny":
        return EscalationReason.POLICY_DENIED
    if budget_exhausted(state, deps.clock):
        return EscalationReason.BUDGET_EXHAUSTED
    if (state.get("analysis") or {}).get("escalate"):
        return EscalationReason.NEEDS_HUMAN
    return EscalationReason.LOW_CONFIDENCE


def _escalation_team(state: dict[str, Any], deps: AgentDeps, reason: EscalationReason) -> str:
    """The runbook's escalation team when the runbook said so; otherwise the owner of the primary service."""
    tenant = deps.tenant(state)
    top = (state.get("hypotheses") or [None])[0]
    if reason == EscalationReason.NEEDS_HUMAN and top:
        for hit in state.get("runbook_hits", []):
            if not hit["allowed_actions"] and hit.get("escalation_team") in tenant.oncall:
                if top["cause"] == "db_saturation" and "database" in hit["title"].lower():
                    return hit["escalation_team"]
                if top["cause"] == "external_outage" and "external" in hit["title"].lower():
                    return hit["escalation_team"]
    svc = tenant.service(primary_service(state))
    return svc.team if svc else "platform"


def escalate(state: dict[str, Any], deps: AgentDeps) -> dict[str, Any]:
    reason = escalation_reason(state, deps)
    team = _escalation_team(state, deps, reason)
    top = (state.get("hypotheses") or [None])[0]
    limits = RunLimits.model_validate(state["limits"])
    reserve = limits.model_copy(
        update={
            "max_tool_calls": max(limits.max_tool_calls, state.get("tool_call_count", 0)) + ESCALATION_RESERVE_CALLS,
            "deadline_at": iso(
                max(parse_iso(limits.deadline_at), deps.clock.now()) + timedelta(seconds=ESCALATION_RESERVE_SECONDS)
            ),
            "max_total_retries": limits.max_total_retries + 4,
        }
    )
    ctx = deps.tool_context(state, "escalate")
    ctx.limits = reserve
    service = primary_service(state) or "unassigned"
    severity = state.get("severity") or "sev3"
    alert = state.get("alert") or {}
    attempted = state.get("proposed_action")
    lines = [
        f"Incident {state['incident_id']} escalated: {reason.value}.",
        f"Alert: {alert.get('title', '')}",
        f"Type: {state.get('incident_type')}; severity: {severity}; "
        f"services: {', '.join(state.get('affected_services', []))}",
        f"Top hypothesis: {top['cause']} ({top['confidence']}) — {top['description']}" if top else "No hypothesis.",
        f"Evidence: {', '.join(top['evidence_ids']) if top else '-'}",
        f"Proposed action: {attempted['tool']} {attempted['args']}" if attempted else "No action proposed.",
        f"Policy: {(state.get('policy_decision') or {}).get('decision', 'n/a')}; approval: "
        f"{state.get('approval_status', 'n/a')}; execution: {state.get('execution_status', 'not_started')}",
    ]
    if state.get("compensation"):
        lines.append(
            f"Compensation: {state['compensation'].get('status', 'n/a')} "
            f"({state['compensation'].get('description', '')})"
        )
    ticket = deps.tools.call(
        "create_ticket",
        {
            "title": f"[{severity}] {alert.get('title', 'incident')}"[:120],
            "description": "\n".join(lines)[:4000],
            "severity": severity,
            "service": service,
            "labels": ["agentops", reason.value],
        },
        ctx,
    )
    page = deps.tools.call(
        "notify_on_call",
        {
            "team": team,
            "severity": severity,
            "incident_id": state["incident_id"],
            "summary": f"{reason.value}: {alert.get('title', '')}"[:500],
        },
        ctx,
    )
    delivery_errors = [
        error(deps, "escalate", o.error_class or o.status, f"{name} not delivered", tool=name)
        for name, o in (("create_ticket", ticket), ("notify_on_call", page))
        if not o.ok
    ]
    escalation = {
        "reason": reason.value,
        "team": team,
        "ticket_id": (ticket.output or {}).get("ticket_id"),
        "page_id": (page.output or {}).get("page_id"),
        "delivery_errors": [e["message"] for e in delivery_errors],
    }
    deps.audit_event(state, "final", "escalation.created", escalation)
    return {
        **ctx.state_update(),
        "escalation_reason": reason.value,
        "escalation": escalation,
        "errors": delivery_errors,
        "status": "escalating",
    }


def report(state: dict[str, Any], deps: AgentDeps) -> dict[str, Any]:
    """Build the structured incident report, update the incident index, audit the closure."""
    escalated = bool(state.get("escalation_reason"))
    healthy = bool((state.get("verification_result") or {}).get("healthy"))
    outcome = Outcome.RESOLVED if healthy and not escalated else Outcome.ESCALATED
    top = (state.get("hypotheses") or [None])[0]
    closed = deps.now_iso()
    timeline = {**state.get("timestamps", {}), "closed": state.get("timestamps", {}).get("closed", closed)}
    report_model = IncidentReport(
        incident_id=state["incident_id"],
        tenant_id=state["tenant_id"],
        thread_id=state["thread_id"],
        outcome=outcome,
        title=(state.get("alert") or {}).get("title", ""),
        severity=state.get("severity"),
        incident_type=state.get("incident_type"),
        root_cause=top["cause"] if top else None,
        root_cause_confidence=top["confidence"] if top else None,
        summary=(state.get("analysis") or {}).get("summary", "no analysis"),
        affected_services=state.get("affected_services", []),
        action=state.get("proposed_action"),
        policy=state.get("policy_decision"),
        approval=state.get("approval"),
        execution_status=state.get("execution_status", "not_started"),
        verification=state.get("verification_result"),
        compensation=state.get("compensation"),
        escalation_reason=state.get("escalation_reason"),
        escalation=state.get("escalation"),
        timeline=timeline,
        counters={
            "steps": state.get("step_count", 0) + 1,
            "tool_calls": state.get("tool_call_count", 0),
            "retries": state.get("retry_count", 0),
            "cost_usd": round(state.get("cost_usd", 0.0), 6),
            "evidence": len(state.get("evidence", [])),
            "errors": len(state.get("errors", [])),
        },
        errors=state.get("errors", [])[-20:],
        evidence_ids=top["evidence_ids"] if top else [],
    )
    report_dict = dump(report_model)
    deps.incidents.update(
        state["tenant_id"],
        state["incident_id"],
        at=deps.clock.now(),
        status="closed",
        outcome=outcome.value,
        severity=state.get("severity"),
        incident_type=state.get("incident_type"),
        escalation_reason=state.get("escalation_reason"),
        report=report_dict,
    )
    deps.audit_event(
        state,
        "final",
        "incident.closed",
        {"outcome": outcome.value, "escalation_reason": state.get("escalation_reason")},
    )
    metrics.INCIDENTS.labels(outcome.value, state.get("escalation_reason") or "none").inc()
    return {"report": report_dict, "outcome": outcome.value, "status": "closed", "timestamps": {"closed": closed}}
