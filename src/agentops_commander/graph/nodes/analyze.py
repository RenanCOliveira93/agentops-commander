"""Node 8: analyze — the reasoner proposes hypotheses and a next step; deterministic checks clean the output."""

from __future__ import annotations

from typing import Any

from agentops_commander.domain import AnalysisOutput, dump
from agentops_commander.graph.deps import AgentDeps
from agentops_commander.graph.nodes.common import current_versions, error
from agentops_commander.observability import metrics
from agentops_commander.reasoning.prompts import analyze_prompt
from agentops_commander.reasoning.structured import generate_structured
from agentops_commander.tools.base import canonical_json, sha256_hex

UNSUPPORTED_CONFIDENCE_CAP = 0.3


def build_context(state: dict[str, Any], deps: AgentDeps) -> dict[str, Any]:
    """Inputs for the analysis prompt, from state. Only services in scope (affected + direct dependencies)."""
    tenant = deps.tenant(state)
    versions = current_versions(state)
    scope: list[str] = []
    for name in state.get("affected_services", []):
        scope += [name, *tenant.services[name].depends_on]
    services = {
        n: {
            "kind": tenant.services[n].kind,
            "tier": tenant.services[n].tier,
            "depends_on": tenant.services[n].depends_on,
            "current_version": versions.get(n),
        }
        for n in dict.fromkeys(scope)
        if n in tenant.services
    }
    return {
        "incident_id": state["incident_id"],
        "incident_type": state.get("incident_type"),
        "severity": state.get("severity"),
        "affected_services": state.get("affected_services", []),
        "services": services,
        "evidence": state.get("evidence", []),
        "runbook_hits": state.get("runbook_hits", []),
        "previous_hypotheses": state.get("hypotheses", []),
        "round": state.get("investigation_round", 0) + 1,
        "follow_up_rounds": state.get("follow_up_rounds", 0),
        "max_follow_up_rounds": state["limits"]["max_investigation_rounds"],
    }


def analysis_fingerprint(output: AnalysisOutput, evidence_count: int) -> str:
    """Hash of (hypotheses, amount of evidence). Same value twice = the analysis made no progress."""
    hyps = sorted((h.cause.value, round(h.confidence, 2)) for h in output.hypotheses)
    return sha256_hex(canonical_json({"h": hyps, "n": evidence_count}))[:16]


def analyze(state: dict[str, Any], deps: AgentDeps) -> dict[str, Any]:
    context = build_context(state, deps)
    output, usage = generate_structured(
        deps.reasoner,
        "analyze",
        analyze_prompt(context),
        AnalysisOutput,
        node="analyze",
        max_retries=deps.max_structured_retries,
    )
    errors = []

    # 1. Grounding of hypotheses: cited evidence ids must exist. Unknown ids are dropped; a hypothesis left with no
    #    evidence cannot be confident.
    known = {e["id"] for e in state.get("evidence", [])}
    for h in output.hypotheses:
        unknown = [i for i in h.evidence_ids if i not in known]
        if unknown:
            errors.append(error(deps, "analyze", "ungrounded_citation", f"dropped unknown evidence ids {unknown}"))
            h.evidence_ids = [i for i in h.evidence_ids if i in known]
        if not h.evidence_ids and h.confidence > UNSUPPORTED_CONFIDENCE_CAP:
            h.confidence = UNSUPPORTED_CONFIDENCE_CAP
    output.hypotheses.sort(key=lambda h: -h.confidence)

    # 2. No-progress loop detection (docs/adr/0009).
    fingerprint = analysis_fingerprint(output, len(known))
    update: dict[str, Any] = {}
    if output.need_more_evidence and fingerprint in state.get("analysis_fingerprints", []):
        signal = {"kind": "no_progress", "node": "analyze", "fingerprint": fingerprint, "round": context["round"]}
        update.update(loop_detected=True, loop_signals=[signal])
        metrics.LOOPS.labels("no_progress").inc()
        deps.audit_event(state, f"no-progress-{context['round']}", "loop.detected", signal)

    concluded = not output.need_more_evidence or output.escalate or output.proposed_action is not None
    deps.audit_event(
        state,
        f"round-{context['round']}",
        "analysis.completed",
        {
            "round": context["round"],
            "top": output.hypotheses[0].model_dump(mode="json") if output.hypotheses else None,
            "proposed_action": output.proposed_action.model_dump(mode="json") if output.proposed_action else None,
            "escalate": output.escalate,
            "need_more_evidence": output.need_more_evidence,
        },
    )
    return {
        **update,
        "analysis": dump(output),
        "hypotheses": [dump(h) for h in output.hypotheses],
        "proposed_action": dump(output.proposed_action) if output.proposed_action else None,
        "pending_follow_ups": [dump(q) for q in output.follow_up_queries] if output.need_more_evidence else [],
        "investigation_round": context["round"],
        "analysis_fingerprints": [fingerprint],
        "llm_usage": [dump(usage)],
        "cost_usd": usage.cost_usd,
        "errors": errors,
        "timestamps": {"diagnosed": deps.now_iso()} if concluded else {},
    }
