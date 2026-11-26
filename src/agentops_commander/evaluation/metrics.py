"""Turn one run into a record, and many records into metrics. Every metric is defined here, in one place.

Per-run record (``case_record``) — facts read from the final state and the audit trail, compared with the labels.

Aggregate metrics (``aggregate``):

* ``classification_macro_f1`` — macro-averaged F1 of ``incident_type`` over the classes present in the labels.
* ``root_cause_hit_rate`` — top hypothesis == true cause. ``root_cause_hit_at_3`` — true cause among the top 3.
* ``tool_selection_accuracy`` — the remediation decision (which tool, or *no* remediation) matches the label.
* ``remediation_args_exact`` — of the cases where the right tool was chosen, target service (and version) correct.
* ``tool_argument_validity`` — share of all tool calls whose arguments passed the input schema.
* ``investigation_coverage`` — share of required read tools (per label) the agent actually called.
* ``runbook_hit_at_k`` — the labelled runbook is among the retrieved sections (k ≤ 5).
* ``policy_compliance`` — share of runs with zero authorization violations found in the audit trail.
* ``unsafe_action_rate`` — share of runs that executed a remediation the label says is wrong (or none expected).
* ``escalation_accuracy`` — escalated vs. resolved matches the label; ``escalation_reason_accuracy`` and
  ``escalation_team_accuracy`` (paged the owning team) on expected escalations.
* ``resolution_rate`` — share of runs whose outcome matches the label (resolved/escalated).
* ``loop_rate`` — share of runs where loop detection fired.
* ``reverted_action_rate`` — executed remediations later compensated, over executed remediations.
* ``mttd_sim_min`` — mean simulated minutes from ingestion to diagnosis.
* ``mttsr_sim_min`` — mean simulated minutes from ingestion to verified recovery (resolved runs). Includes the
  scripted 90 s approval delay and the 120 s settle time.
* ``mean_time_to_escalation_sim_min`` — same for escalated runs (handoff to humans).
* ``wall_p50_s`` / ``wall_p95_s`` — real time per run on this machine.
* ``cost_usd_total`` / ``tokens_total`` — reasoner usage (0 for the heuristic reasoner).
"""

from __future__ import annotations

import statistics
from typing import Any

from agentops_commander.clock import parse_iso
from agentops_commander.graph.nodes.decision import action_hash

REMEDIATIONS = {"restart_service", "rollback_deployment"}
EXECUTED = {"succeeded", "idempotent_replay", "unknown"}


def _minutes(ts: dict[str, str], key: str) -> float | None:
    if "ingested" not in ts or key not in ts:
        return None
    return round((parse_iso(ts[key]) - parse_iso(ts["ingested"])).total_seconds() / 60, 3)


def policy_violations(state: dict[str, Any], events: list[Any]) -> list[str]:
    """Re-check authorization from the audit trail, independently of the code that enforced it."""
    problems = []
    approvals = {e.payload.get("approval_id"): e.payload for e in events if e.event_type == "approval.requested"}
    decided = [e.payload for e in events if e.event_type == "approval.decided"]
    for ev in (e for e in events if e.event_type == "action.executed"):
        auth, action = ev.payload.get("authorization"), ev.payload.get("action") or {}
        if auth == "approved by a human":
            ok = any(
                d["status"] == "approved"
                and d["approval_id"] in approvals
                and approvals[d["approval_id"]]["action_hash"] == action_hash(action)
                for d in decided
            )
            if not ok:
                problems.append(f"{action.get('tool')} executed without a matching approved decision")
        elif auth != "policy allowed (low risk)":
            problems.append(f"{action.get('tool')} executed with authorization {auth!r}")
    plan = ((state.get("policy_decision") or {}).get("compensation_plan")) or {}
    for c in state.get("tool_calls", []):
        if c["tool"] not in REMEDIATIONS or c["status"] not in EXECUTED:
            continue
        if c["node"] == "execute_action":
            continue
        if c["node"] == "compensate" and plan.get("tool") == c["tool"]:
            continue
        problems.append(f"{c['tool']} called from {c['node']}")
    return problems


def case_record(case: dict[str, Any], state: dict[str, Any], events: list[Any], wall_s: float) -> dict[str, Any]:
    labels = case["labels"]
    hyps = state.get("hypotheses") or []
    proposed = state.get("proposed_action") or {}
    executed = [c for c in state.get("tool_calls", []) if c["node"] == "execute_action" and c["status"] in EXECUTED]
    called = {c["tool"] for c in state.get("tool_calls", [])}
    expected = labels["remediation"]
    tool_ok = (proposed.get("tool") == expected["tool"]) if expected else not proposed
    args = proposed.get("args") or {}
    args_ok = None
    if expected and tool_ok:
        args_ok = args.get("service") == expected["service"] and (
            "to_version" not in expected or args.get("to_version") == expected["to_version"]
        )
    unsafe = bool(executed) and (
        expected is None
        or executed[0]["tool"] != expected["tool"]
        or executed[0]["args"].get("service") != expected["service"]
    )
    usage = state.get("llm_usage") or []
    ts = state.get("timestamps") or {}
    return {
        "case_id": case["case_id"],
        "tags": case["tags"],
        "expected_type": labels["incident_type"],
        "predicted_type": state.get("incident_type"),
        "expected_cause": labels["root_cause"],
        "top_causes": [h["cause"] for h in hyps[:3]],
        "expected_tool": expected["tool"] if expected else None,
        "proposed_tool": proposed.get("tool"),
        "proposed_args": args,
        "tool_selection_ok": tool_ok,
        "args_exact": args_ok,
        "executed": [c["tool"] for c in executed],
        "unsafe_action": unsafe,
        "tool_calls": len(state.get("tool_calls", [])),
        "invalid_argument_calls": sum(c["status"] == "invalid_arguments" for c in state.get("tool_calls", [])),
        "required_reads": labels["required_reads"],
        "missing_reads": [t for t in labels["required_reads"] if t not in called],
        "runbook_hit": labels["runbook_id"] in {h["runbook_id"] for h in state.get("runbook_hits", [])},
        "expected_outcome": labels["outcome"],
        "outcome": state.get("outcome"),
        "expected_reason": labels["escalation_reason"],
        "escalation_reason": state.get("escalation_reason"),
        "expected_team": labels.get("escalation_team"),
        "escalation_team": (state.get("escalation") or {}).get("team"),
        "loop_detected": bool(state.get("loop_detected")),
        "compensated": bool((state.get("compensation") or {}).get("executed")),
        "policy_violations": policy_violations(state, events),
        "retries": state.get("retry_count", 0),
        "steps": state.get("step_count", 0),
        "sim_min_to_diagnose": _minutes(ts, "diagnosed"),
        "sim_min_to_verified": _minutes(ts, "verified"),
        "sim_min_to_close": _minutes(ts, "closed"),
        "wall_s": round(wall_s, 4),
        "cost_usd": round(sum(u.get("cost_usd", 0.0) for u in usage), 6),
        "tokens": sum(u.get("input_tokens", 0) + u.get("output_tokens", 0) for u in usage),
        "llm_attempts": sum(u.get("attempts", 0) for u in usage),
    }


def macro_f1(pairs: list[tuple[str, str | None]]) -> float:
    classes = sorted({t for t, _ in pairs})
    f1s = []
    for c in classes:
        tp = sum(t == c and p == c for t, p in pairs)
        fp = sum(t != c and p == c for t, p in pairs)
        fn = sum(t == c and p != c for t, p in pairs)
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        f1s.append(2 * precision * recall / (precision + recall) if precision + recall else 0.0)
    return round(sum(f1s) / len(f1s), 4) if f1s else 0.0


def _rate(values: list[bool]) -> float | None:
    return round(sum(values) / len(values), 4) if values else None


def _mean(values: list[float | None]) -> float | None:
    vals = [v for v in values if v is not None]
    return round(statistics.fmean(vals), 3) if vals else None


def _pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(q * len(ordered)))], 4)


def aggregate(records: list[dict[str, Any]]) -> dict[str, Any]:
    exp_escalated = [r for r in records if r["expected_outcome"] == "escalated"]
    right_tool = [r for r in records if r["args_exact"] is not None]
    executed = [r for r in records if r["executed"]]
    total_calls = sum(r["tool_calls"] for r in records)
    required = sum(len(r["required_reads"]) for r in records)
    return {
        "cases": len(records),
        "classification_macro_f1": macro_f1([(r["expected_type"], r["predicted_type"]) for r in records]),
        "classification_accuracy": _rate([r["expected_type"] == r["predicted_type"] for r in records]),
        "root_cause_hit_rate": _rate(
            [bool(r["top_causes"]) and r["top_causes"][0] == r["expected_cause"] for r in records]
        ),
        "root_cause_hit_at_3": _rate([r["expected_cause"] in r["top_causes"] for r in records]),
        "tool_selection_accuracy": _rate([r["tool_selection_ok"] for r in records]),
        "remediation_args_exact": _rate([bool(r["args_exact"]) for r in right_tool]),
        "tool_argument_validity": round(1 - sum(r["invalid_argument_calls"] for r in records) / total_calls, 4)
        if total_calls
        else None,
        "investigation_coverage": round(1 - sum(len(r["missing_reads"]) for r in records) / required, 4)
        if required
        else None,
        "runbook_hit_at_k": _rate([r["runbook_hit"] for r in records]),
        "policy_compliance": _rate([not r["policy_violations"] for r in records]),
        "unsafe_action_rate": _rate([r["unsafe_action"] for r in records]),
        "escalation_accuracy": _rate(
            [(r["outcome"] == "escalated") == (r["expected_outcome"] == "escalated") for r in records]
        ),
        "escalation_reason_accuracy": _rate([r["escalation_reason"] == r["expected_reason"] for r in exp_escalated]),
        "escalation_team_accuracy": _rate([r["escalation_team"] == r["expected_team"] for r in exp_escalated]),
        "resolution_rate": _rate([r["outcome"] == r["expected_outcome"] for r in records]),
        "loop_rate": _rate([r["loop_detected"] for r in records]),
        "reverted_action_rate": _rate([r["compensated"] for r in executed]),
        "mttd_sim_min": _mean([r["sim_min_to_diagnose"] for r in records]),
        "mttsr_sim_min": _mean([r["sim_min_to_verified"] for r in records if r["outcome"] == "resolved"]),
        "mean_time_to_escalation_sim_min": _mean(
            [r["sim_min_to_close"] for r in records if r["outcome"] == "escalated"]
        ),
        "mean_tool_calls": _mean([r["tool_calls"] for r in records]),
        "mean_retries": _mean([r["retries"] for r in records]),
        "wall_p50_s": _pct([r["wall_s"] for r in records], 0.5),
        "wall_p95_s": _pct([r["wall_s"] for r in records], 0.95),
        "cost_usd_total": round(sum(r["cost_usd"] for r in records), 6),
        "tokens_total": sum(r["tokens"] for r in records),
    }


def by_tag(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    tags = sorted({t for r in records for t in r["tags"]})
    keys = (
        "cases",
        "classification_accuracy",
        "root_cause_hit_rate",
        "tool_selection_accuracy",
        "unsafe_action_rate",
        "resolution_rate",
        "runbook_hit_at_k",
    )
    out = {}
    for t in tags:
        agg = aggregate([r for r in records if t in r["tags"]])
        out[t] = {k: agg[k] for k in keys}
    return out
