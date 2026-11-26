"""``IncidentState``: the single object every node reads and partially updates.

How LangGraph uses this class
-----------------------------
A node returns a *partial* dict, e.g. ``{"severity": "sev2", "step_count": 1}``. For each key LangGraph looks at the
annotation below:

* plain type (``severity: str``) — the returned value **replaces** the stored one;
* ``Annotated[list[...], operator.add]`` — the returned list is **appended** (old + new);
* ``Annotated[int, operator.add]`` — the returned number is **added** (a counter);
* ``Annotated[dict, keep_first]`` — per key, the first value ever written wins (milestone timestamps).

``total=False`` means every key is optional: the initial input only sets identity fields, and nodes fill the rest.
All values are JSON-ready (dicts produced by ``domain.dump``). Full field reference: docs/state-schema.md.
"""

from __future__ import annotations

import operator
from typing import Annotated, Any, TypedDict


def keep_first(old: dict[str, Any] | None, new: dict[str, Any] | None) -> dict[str, Any]:
    """Merge two dicts keeping the *existing* value for keys present in both.

    Used for ``timestamps``: when a node re-runs (e.g. after resuming), it must not overwrite the moment a milestone
    was first reached — that would corrupt "time to diagnose".
    """
    merged = dict(old or {})
    for key, value in (new or {}).items():
        merged.setdefault(key, value)
    return merged


class IncidentState(TypedDict, total=False):
    # --- identity and input (set by the runtime at start) ----------------------------------------------------------
    thread_id: str
    incident_id: str
    tenant_id: str
    alert: dict[str, Any]
    alert_fingerprint: str
    limits: dict[str, Any]
    supplied_info: dict[str, str]
    info_requests: Annotated[int, operator.add]
    missing_fields: list[str]

    # --- classification ---------------------------------------------------------------------------------------------
    incident_type: str
    classification: dict[str, Any]
    severity: str
    affected_services: list[str]

    # --- investigation (history: append-only) ----------------------------------------------------------------------
    telemetry_queries: Annotated[list[dict[str, Any]], operator.add]
    tool_calls: Annotated[list[dict[str, Any]], operator.add]
    tool_results: Annotated[list[dict[str, Any]], operator.add]
    evidence: Annotated[list[dict[str, Any]], operator.add]
    runbook_hits: list[dict[str, Any]]
    analysis: dict[str, Any]
    hypotheses: list[dict[str, Any]]
    pending_follow_ups: list[dict[str, Any]]
    investigation_round: int
    follow_up_rounds: int
    analysis_fingerprints: Annotated[list[str], operator.add]

    # --- decision and execution (current decision: overwrite) -------------------------------------------------------
    proposed_action: dict[str, Any] | None
    policy_decision: dict[str, Any]
    approval_request: dict[str, Any]
    approval_status: str
    approval: dict[str, Any]
    execution_status: str
    execution_result: dict[str, Any]
    verification_result: dict[str, Any]
    compensation: dict[str, Any]

    # --- control ----------------------------------------------------------------------------------------------------
    status: str
    step_count: Annotated[int, operator.add]
    tool_call_count: Annotated[int, operator.add]
    retry_count: Annotated[int, operator.add]
    cost_usd: Annotated[float, operator.add]
    llm_usage: Annotated[list[dict[str, Any]], operator.add]
    loop_detected: bool
    loop_signals: Annotated[list[dict[str, Any]], operator.add]
    errors: Annotated[list[dict[str, Any]], operator.add]
    fatal_error: dict[str, Any] | None
    budget_exhausted: str | None
    outcome: str | None
    escalation_reason: str | None
    escalation: dict[str, Any]
    report: dict[str, Any]
    timestamps: Annotated[dict[str, str], keep_first]
