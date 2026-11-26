"""Nodes 13–15: execute_action, verify, compensate."""

from __future__ import annotations

from typing import Any

from agentops_commander.domain import ExecutionStatus, VerificationCheck, VerificationResult, dump
from agentops_commander.graph.deps import AgentDeps
from agentops_commander.graph.nodes.common import error
from agentops_commander.graph.nodes.decision import action_hash

AMBIGUOUS = {"unknown"}


def may_execute(state: dict[str, Any]) -> tuple[bool, str]:
    """Second line of defence: re-derive from state whether execution is authorized.

    The router should never send an unauthorized action here; if it does (bug, tampered checkpoint), refuse.
    """
    decision = (state.get("policy_decision") or {}).get("decision")
    if decision == "allow":
        return True, "policy allowed (low risk)"
    if decision == "require_approval" and state.get("approval_status") == "approved":
        approved_hash = (state.get("approval_request") or {}).get("action_hash")
        if approved_hash and approved_hash == action_hash(state["proposed_action"]):
            return True, "approved by a human"
        return False, "approved hash does not match the action"
    return False, f"not authorized (policy={decision}, approval={state.get('approval_status')})"


def execute_action(state: dict[str, Any], deps: AgentDeps) -> dict[str, Any]:
    action = state["proposed_action"]
    ok, why = may_execute(state)
    if not ok:
        deps.audit_event(state, "refused", "action.refused", {"action": action, "reason": why}, actor="policy")
        return {
            "execution_status": ExecutionStatus.FAILED.value,
            "errors": [error(deps, "execute_action", "policy_violation", why)],
        }
    ctx = deps.tool_context(state, "execute_action")
    outcome = deps.tools.call(action["tool"], action["args"], ctx)
    if outcome.ok:
        status = ExecutionStatus.SUCCEEDED
    elif outcome.status in AMBIGUOUS:
        status = ExecutionStatus.UNKNOWN  # verify will observe whether it happened
    else:
        status = ExecutionStatus.FAILED
    deps.audit_event(
        state,
        outcome.record["call_id"],
        "action.executed",
        {
            "action": action,
            "status": status.value,
            "tool_status": outcome.status,
            "error_class": outcome.error_class,
            "authorization": why,
            "result": outcome.output,
        },
    )
    errors = (
        []
        if outcome.ok
        else [
            error(
                deps,
                "execute_action",
                outcome.error_class or outcome.status,
                outcome.record.get("error_message") or "",
                tool=action["tool"],
            )
        ]
    )
    return {
        **ctx.state_update(),
        "execution_status": status.value,
        "execution_result": outcome.output or {},
        "status": "verifying",
        "errors": errors,
        "timestamps": {"executed": deps.now_iso()},
    }


def _verification_targets(state: dict[str, Any]) -> list[tuple[str, str]]:
    """Which (service, metric) prove recovery: the alert's own metric if known, else the strongest signal."""
    alert = state.get("alert") or {}
    if alert.get("service") and alert.get("metric"):
        return [(alert["service"], alert["metric"])]
    signals = [e for e in state.get("evidence", []) if e["kind"] == "metric" and e.get("signal")]
    signals.sort(key=lambda e: -(e["data"]["current"] / (e["data"]["warn"] or 1)))
    return [(signals[0]["service"], signals[0]["data"]["metric"])] if signals else []


def verify(state: dict[str, Any], deps: AgentDeps) -> dict[str, Any]:
    """Wait the settle time, re-measure, compare with recovery thresholds. Failure to measure = not healthy."""
    cfg = deps.policy_cfg.verification
    deps.clock.sleep(cfg.settle_seconds)
    ctx = deps.tool_context(state, "verify")
    checks: list[VerificationCheck] = []
    for svc, metric in _verification_targets(state):
        outcome = deps.tools.call(
            "query_metrics",
            {"service": svc, "metric": metric, "window_minutes": cfg.window_minutes, "step_seconds": 30},
            ctx,
            fresh=True,
        )
        if outcome.ok and outcome.output:
            warn = outcome.output["warn_threshold"]
            current = outcome.output["current"]
            checks.append(
                VerificationCheck(
                    name=f"{metric}@{svc} < warn", observed=current, threshold=warn, passed=current < warn
                )
            )
        else:
            checks.append(
                VerificationCheck(
                    name=f"{metric}@{svc} measurable", observed=outcome.status, threshold="succeeded", passed=False
                )
            )
    camera = (state.get("alert") or {}).get("labels", {}).get("camera_id")
    if camera:
        outcome = deps.tools.call("query_camera_health", {"camera_id": camera}, ctx, fresh=True)
        out = outcome.output or {}
        checks.append(
            VerificationCheck(
                name=f"{camera} online",
                observed=out.get("status", outcome.status),
                threshold="online",
                passed=out.get("status") == "online" and out.get("fps", 0) > 10,
            )
        )
    if not checks:
        checks.append(VerificationCheck(name="has verification target", observed=None, threshold=None, passed=False))
    result = VerificationResult(healthy=all(c.passed for c in checks), checks=checks, measured_at=deps.now_iso())
    deps.audit_event(state, "action", "verification.result", dump(result))
    update: dict[str, Any] = {**ctx.state_update(), "verification_result": dump(result)}
    if result.healthy:
        update["timestamps"] = {"verified": deps.now_iso()}
    return update


def compensate(state: dict[str, Any], deps: AgentDeps) -> dict[str, Any]:
    """Run the pre-approved compensation plan once (docs/adr/0007). Always followed by escalate."""
    plan = (state.get("policy_decision") or {}).get("compensation_plan") or {}
    if not plan.get("reversible") or not plan.get("tool"):
        return {"compensation": {"executed": False, "reason": plan.get("description", "no compensation plan")}}
    ctx = deps.tool_context(state, "compensate")
    outcome = deps.tools.call(plan["tool"], plan["args"], ctx)
    record = {
        "executed": outcome.ok,
        "tool": plan["tool"],
        "args": plan["args"],
        "status": outcome.status,
        "result": outcome.output,
        "description": plan["description"],
    }
    deps.audit_event(state, outcome.record["call_id"], "compensation.executed", record)
    errors = (
        []
        if outcome.ok
        else [
            error(deps, "compensate", outcome.error_class or outcome.status, "compensation failed", tool=plan["tool"])
        ]
    )
    return {**ctx.state_update(), "compensation": record, "errors": errors, "status": "escalating"}
