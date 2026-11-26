"""Node 7: retrieve_runbook — deterministic retrieval of runbook sections (no LLM)."""

from __future__ import annotations

from typing import Any

from agentops_commander.graph.deps import AgentDeps
from agentops_commander.graph.nodes.common import error, primary_service

MAX_HITS = 5


def retrieve_runbook(state: dict[str, Any], deps: AgentDeps) -> dict[str, Any]:
    """Two searches through the ``retrieve_runbook`` tool, merged and de-duplicated:

    1. a *diagnosis* query built from the incident type, service kind and the anomalous evidence summaries;
    2. a *remediation* query, so the section that lists the allowed action is retrieved even when the evidence
       vocabulary does not mention it.

    Filters: incident type (unless unknown) and the primary service's kind.
    """
    tenant = deps.tenant(state)
    ctx = deps.tool_context(state, "retrieve_runbook")
    itype = state.get("incident_type")
    primary = primary_service(state)
    kind = tenant.services[primary].kind if primary in tenant.services else None
    signals = [e["summary"] for e in state.get("evidence", []) if e.get("signal")][:4]
    samples = [s for e in state.get("evidence", []) if e["kind"] == "logs" for s in e["data"].get("samples", [])[:2]]
    diagnosis = " ".join([str(itype).replace("_", " "), kind or "", *signals, *samples])[:300]
    remediation = f"remediation procedure {str(itype).replace('_', ' ')} {kind or ''}"[:300]
    filters = {"incident_type": None if itype in (None, "unknown") else itype, "service_kind": kind}

    hits: dict[str, dict[str, Any]] = {}
    errors = []
    for query, k in ((diagnosis, 3), (remediation, 2)):
        outcome = deps.tools.call("retrieve_runbook", {"query": query or "incident", "k": k, **filters}, ctx)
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
        for hit in (outcome.output or {}).get("hits", []):
            hits.setdefault(hit["chunk_id"], hit)
    ranked = sorted(hits.values(), key=lambda h: -h["score"])[:MAX_HITS]
    return {**ctx.state_update(), "runbook_hits": ranked, "errors": errors}
