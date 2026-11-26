"""Nodes 1–3: ingest_alert, request_info, classify."""

from __future__ import annotations

from typing import Any

from langgraph.types import interrupt

from agentops_commander.domain import Alert, ClassificationOutput, dump
from agentops_commander.graph.deps import AgentDeps
from agentops_commander.graph.nodes.common import error
from agentops_commander.policy.severity import compute_severity
from agentops_commander.reasoning.prompts import classify_prompt
from agentops_commander.reasoning.structured import generate_structured

MAX_INFO_REQUESTS = 2


def ingest_alert(state: dict[str, Any], deps: AgentDeps) -> dict[str, Any]:
    """Normalize the alert and find which required fields are still missing.

    The service can come from (in order): a human answer (``supplied_info``), the alert's ``service`` field, the
    ``service`` label, or the camera gateway that owns the ``camera_id`` label. It must exist in the tenant catalog.
    """
    tenant = deps.tenant(state)
    alert = Alert.model_validate(state["alert"])
    supplied = state.get("supplied_info") or {}
    candidates = [supplied.get("service"), alert.service, alert.labels.get("service")]
    camera = alert.labels.get("camera_id")
    if camera and (gw := tenant.camera_gateway_for(camera)):
        candidates.append(gw.name)
    service = next((c.strip().lower() for c in candidates if c and c.strip().lower() in tenant.services), None)
    normalized = alert.model_copy(update={"service": service, "title": alert.title.strip() or "(untitled alert)"})
    missing = [] if service else ["service"]
    deps.audit_event(
        state,
        "first",
        "alert.received",
        {"source": alert.source, "dedup_key": alert.dedup_key, "title": normalized.title, "service": service},
    )
    return {
        "alert": dump(normalized),
        "missing_fields": missing,
        "status": "awaiting_input" if missing else "investigating",
        "timestamps": {"ingested": deps.now_iso()},
    }


def request_info(state: dict[str, Any], deps: AgentDeps) -> dict[str, Any]:
    """Pause and ask a human for the missing fields (LangGraph ``interrupt``).

    Everything before ``interrupt()`` re-runs on resume, so nothing here has side effects before it. The answer is
    validated: only the requested fields, non-empty, and a service must exist in the tenant catalog.
    """
    fields = state.get("missing_fields") or []
    answer = interrupt(
        {
            "kind": "missing_info",
            "fields": fields,
            "question": "Which service is affected by this alert? (must be a service of your tenant)",
            "known_services": sorted(deps.tenant(state).services),
        }
    )
    supplied = dict(state.get("supplied_info") or {})
    errors = []
    if isinstance(answer, dict):
        for f in fields:
            value = answer.get(f)
            if isinstance(value, str) and value.strip():
                supplied[f] = value.strip()[:100]
    if "service" in fields and supplied.get("service", "").lower() not in deps.tenant(state).services:
        errors.append(error(deps, "request_info", "invalid_input", f"unknown service {supplied.get('service')!r}"))
        supplied.pop("service", None)
    deps.audit_event(
        state,
        f"info-{state.get('info_requests', 0) + 1}",
        "input.received",
        {"fields": fields, "accepted": sorted(supplied)},
        actor="human",
    )
    return {"supplied_info": supplied, "info_requests": 1, "errors": errors}


def classify(state: dict[str, Any], deps: AgentDeps) -> dict[str, Any]:
    """Probabilistic classification (reasoner) + deterministic severity and service scoping."""
    tenant = deps.tenant(state)
    alert = state["alert"]
    services = {n: {"kind": s.kind, "tier": s.tier, "depends_on": s.depends_on} for n, s in tenant.services.items()}
    output, usage = generate_structured(
        deps.reasoner,
        "classify",
        classify_prompt(alert, services),
        ClassificationOutput,
        node="classify",
        max_retries=deps.max_structured_retries,
    )

    # The reasoner may only *select* services that exist; the alert's own service is always in scope.
    affected = [s for s in output.affected_services if s in tenant.services]
    if alert.get("service") and alert["service"] not in affected:
        affected.insert(0, alert["service"])
    # Deterministic expansion: a queue's consumers are affected by the queue.
    for name in list(affected):
        if tenant.services[name].kind == "queue":
            affected += [
                w.name
                for w in tenant.services.values()
                if w.kind == "worker" and name in w.depends_on and w.name not in affected
            ]
    affected = affected[:4]

    primary = tenant.services[affected[0]] if affected else None
    severity = compute_severity(
        deps.policy_cfg, alert.get("metric"), alert.get("value"), primary.tier if primary else 3
    )
    return {
        "classification": dump(output),
        "incident_type": output.incident_type.value,
        "affected_services": affected,
        "severity": severity,
        "llm_usage": [dump(usage)],
        "cost_usd": usage.cost_usd,
        "status": "investigating",
        "timestamps": {"classified": deps.now_iso()},
    }
