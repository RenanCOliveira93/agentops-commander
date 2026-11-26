"""Node 7: retrieve_runbook — deterministic retrieval of runbook sections (no LLM)."""

from __future__ import annotations

from typing import Any

from agentops_commander.graph.deps import AgentDeps
from agentops_commander.graph.nodes.common import error, primary_service

MAX_HITS = 6
MAX_DEPENDENCY_QUERIES = 2


def retrieve_runbook(state: dict[str, Any], deps: AgentDeps) -> dict[str, Any]:
    """Searches through the ``retrieve_runbook`` tool, merged and de-duplicated:

    1. a *diagnosis* query built from the incident type, service kind and the anomalous evidence summaries;
    2. a *remediation* query, so the section that lists the allowed action is retrieved even when the evidence
       vocabulary does not mention it;
    3. one query per *anomalous dependency* (up to two) of a different kind, filtered by that dependency's kind.
       Without it, an alert that fires on the caller (an API) only retrieves API runbooks, even when the evidence
       shows the database is the one saturated — found by the evaluation (caller_alert cases).

    Filters for 1–2: incident type (unless unknown) and the primary service's kind.
    Merge: round-robin over the queries' ranked results, so every query contributes its best section before any
    query contributes a second one. BM25 scores from different queries are not comparable, so they are not mixed.
    """
    tenant = deps.tenant(state)
    ctx = deps.tool_context(state, "retrieve_runbook")
    itype = state.get("incident_type")
    primary = primary_service(state)
    kind = tenant.services[primary].kind if primary in tenant.services else None
    evidence = state.get("evidence", [])
    signals = [e["summary"] for e in evidence if e.get("signal")][:4]
    samples = [s for e in evidence if e["kind"] == "logs" for s in e["data"].get("samples", [])[:2]]
    diagnosis = " ".join([str(itype).replace("_", " "), kind or "", *signals, *samples])[:300]
    # Naming the remediation tools pulls the "Remediation: ..." sections up: they mention the tool they allow.
    actions = " ".join(t.replace("_", " ") for t in deps.policy_cfg.remediation_tools)
    remediation = f"remediation {str(itype).replace('_', ' ')} {kind or ''} {actions}"[:300]
    filters = {"incident_type": None if itype in (None, "unknown") else itype, "service_kind": kind}
    queries: list[tuple[str, int, dict[str, Any]]] = [(diagnosis, 3, filters), (remediation, 2, filters)]

    dependencies: list[str] = []
    for e in evidence:
        svc = e.get("service")
        if (
            e.get("signal")
            and svc
            and svc != primary
            and svc in tenant.services
            and svc not in dependencies
            and tenant.services[svc].kind != kind
        ):
            dependencies.append(svc)
    for svc in dependencies[:MAX_DEPENDENCY_QUERIES]:
        dep_kind = tenant.services[svc].kind
        dep_signals = [e["summary"] for e in evidence if e.get("signal") and e.get("service") == svc][:3]
        query = " ".join([dep_kind, svc, *dep_signals])[:300]
        queries.append((query, 2, {"incident_type": None, "service_kind": dep_kind}))

    ranked_lists: list[list[dict[str, Any]]] = []
    errors = []
    for query, k, flt in queries:
        outcome = deps.tools.call("retrieve_runbook", {"query": query or "incident", "k": k, **flt}, ctx)
        if not outcome.ok:
            errors.append(
                error(
                    deps,
                    "retrieve_runbook",
                    outcome.error_class or "failed",
                    outcome.record.get("error_message") or "",
                    tool="retrieve_runbook",
                )
            )
            continue
        ranked_lists.append((outcome.output or {}).get("hits", []))

    merged: dict[str, dict[str, Any]] = {}
    for position in range(max((len(r) for r in ranked_lists), default=0)):
        for ranked in ranked_lists:
            if position < len(ranked) and len(merged) < MAX_HITS:
                merged.setdefault(ranked[position]["chunk_id"], ranked[position])
    return {**ctx.state_update(), "runbook_hits": list(merged.values()), "errors": errors}
