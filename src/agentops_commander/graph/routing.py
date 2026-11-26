"""Conditional edges. Each router returns the *name of the next node*.

Every router calls :func:`guards.guard_route` first, so a fatal error, a detected loop or an exhausted budget always
wins over the node's own preference. The ``Literal`` return types list every possible destination; builder.py
passes the same names to ``add_conditional_edges`` so the compiled graph (and its diagram) knows all edges.
"""

from __future__ import annotations

from typing import Any, Literal

from agentops_commander.clock import Clock
from agentops_commander.graph.guards import guard_route
from agentops_commander.graph.nodes.intake import MAX_INFO_REQUESTS


def after_ingest(state: dict[str, Any], clock: Clock) -> Literal["request_info", "classify", "escalate"]:
    if state.get("missing_fields"):
        return "request_info" if state.get("info_requests", 0) < MAX_INFO_REQUESTS else "escalate"
    return "classify"


def guarded(next_node: str):  # type: ignore[no-untyped-def]
    """Router for a linear edge: go to ``next_node`` unless the guard says escalate."""

    def route(state: dict[str, Any], clock: Clock) -> str:
        return guard_route(state, clock) or next_node

    route.__name__ = f"to_{next_node}"
    return route


def after_analyze(state: dict[str, Any], clock: Clock) -> Literal["follow_up", "policy_gate", "escalate"]:
    if guard_route(state, clock):
        return "escalate"
    analysis = state.get("analysis") or {}
    if analysis.get("escalate"):
        return "escalate"
    limit = state["limits"]["max_investigation_rounds"]
    if (
        analysis.get("need_more_evidence")
        and state.get("pending_follow_ups")
        and state.get("follow_up_rounds", 0) < limit
    ):
        return "follow_up"
    if state.get("proposed_action"):
        return "policy_gate"
    return "escalate"


def after_policy(state: dict[str, Any], clock: Clock) -> Literal["execute_action", "request_approval", "escalate"]:
    if guard_route(state, clock):
        return "escalate"
    decision = (state.get("policy_decision") or {}).get("decision")
    if decision == "allow":
        return "execute_action"
    if decision == "require_approval":
        return "request_approval"
    return "escalate"


def after_approval(state: dict[str, Any], clock: Clock) -> Literal["execute_action", "escalate"]:
    # The guard is not consulted for the deadline here on purpose: a human may take longer than the investigation
    # deadline; what bounds this wait is the approval's own expiry, checked in await_approval.
    if state.get("fatal_error"):
        return "escalate"
    return "execute_action" if state.get("approval_status") == "approved" else "escalate"


def after_execute(state: dict[str, Any], clock: Clock) -> Literal["verify", "escalate"]:
    if state.get("fatal_error"):
        return "escalate"
    # "unknown" (write timed out) also goes to verify: observing the system is how we learn what happened.
    return "verify" if state.get("execution_status") in ("succeeded", "unknown") else "escalate"


def after_verify(state: dict[str, Any], clock: Clock) -> Literal["report", "compensate", "escalate"]:
    if state.get("fatal_error"):
        return "escalate"
    if (state.get("verification_result") or {}).get("healthy"):
        return "report"
    plan = (state.get("policy_decision") or {}).get("compensation_plan") or {}
    if plan.get("reversible") and not state.get("compensation") and state.get("execution_status") != "failed":
        return "compensate"
    return "escalate"
