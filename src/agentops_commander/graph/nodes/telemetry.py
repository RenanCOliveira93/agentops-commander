"""Nodes 4–6 and 9: collect_metrics, search_logs, investigate_dependencies, follow_up.

The investigation plan is **deterministic** and lives in the tables below: which metrics and which log terms to
query depend on the *kind* of each affected service. The reasoner only influences the optional follow-up round.

Every tool result is turned into compact :class:`Evidence` by an ``*_evidence`` function. Evidence is what prompts
and hypotheses refer to (by id), so the reasoner never has to read raw tool payloads.
"""

from __future__ import annotations

from typing import Any

from agentops_commander.clock import parse_iso
from agentops_commander.domain import Evidence, TelemetryQuery, dump
from agentops_commander.graph.deps import AgentDeps
from agentops_commander.graph.nodes.common import error, next_evidence_id
from agentops_commander.policy.severity import compute_severity, max_severity
from agentops_commander.tools.executor import ToolContext, ToolOutcome

# Metrics to read per service kind.
METRICS_BY_KIND: dict[str, list[str]] = {
    "api": ["http_5xx_rate", "latency_p99_ms"],
    "queue": ["queue_depth"],
    "worker": ["consumer_lag_s"],
    "database": ["latency_p99_ms", "db_connections_used_pct"],
    "external": ["upstream_error_rate"],
    "camera_gateway": [],
}
# Log search per service kind: (terms, level). Queues and external providers have no logs we can read.
LOGS_BY_KIND: dict[str, tuple[str, str]] = {
    "api": ("error exception timeout 500 503 upstream connection release", "warn"),
    "worker": ("heartbeat rebalance stuck processed error", "any"),
    "database": ("lock slow connections error", "warn"),
    "camera_gateway": ("rtsp stream crashed reconnect", "warn"),
}
DEPLOYABLE = {"api", "worker", "camera_gateway"}
DEPLOY_CORRELATION_MIN = 30  # a deploy up to 30 min before onset is "correlated"
MAX_SAMPLES = 8


# ------------------------------------------------------------------------------------------------ evidence builders


def metric_evidence(eid: str, outcome: ToolOutcome, svc: str) -> dict[str, Any]:
    out = outcome.output or {}
    onset = None
    # Onset = start of the final contiguous run above warn (ignores a recovered blip earlier in the window).
    for p in out["points"]:
        if p["value"] < out["warn_threshold"]:
            onset = None
        elif onset is None:
            onset = p["ts"]
    signal = out["current"] >= out["warn_threshold"]
    unit = out["unit"] if out["unit"] == "%" else f" {out['unit']}"
    return dump(
        Evidence(
            id=eid,
            source="query_metrics",
            call_id=outcome.record["call_id"],
            service=svc,
            kind="metric",
            signal=signal,
            summary=f"{out['metric']} on {svc}: current {out['current']}{unit} (baseline {out['baseline']}, "
            f"warn {out['warn_threshold']}){' — ABOVE WARN' if signal else ''}",
            data={
                "metric": out["metric"],
                "current": out["current"],
                "baseline": out["baseline"],
                "warn": out["warn_threshold"],
                "critical": out["critical_threshold"],
                "onset_at": onset if signal else None,
            },
        )
    )


def logs_evidence(eid: str, outcome: ToolOutcome, svc: str, query: str) -> dict[str, Any]:
    out = outcome.output or {}
    lines = out["lines"]
    important = [ln for ln in lines if ln["level"] in ("warn", "error")]
    samples = list(dict.fromkeys(ln["message"] for ln in important + lines))[:MAX_SAMPLES]
    return dump(
        Evidence(
            id=eid,
            source="search_logs",
            call_id=outcome.record["call_id"],
            service=svc,
            kind="logs",
            signal=bool(important),
            summary=f"{len(important)} warn/error lines in {svc} logs for '{query}' ({out['total']} matches)",
            data={"query": query, "total": out["total"], "error_lines": len(important), "samples": samples},
        )
    )


def deployment_evidence(eid: str, outcome: ToolOutcome, svc: str, onset_iso: str | None) -> dict[str, Any]:
    out = outcome.output or {}
    deps = out["deployments"]
    if not deps:
        return dump(
            Evidence(
                id=eid,
                source="get_recent_deployments",
                call_id=outcome.record["call_id"],
                service=svc,
                kind="deployment",
                signal=False,
                summary=f"no deployments of {svc} in the window (running {out['current_version']})",
                data={"current_version": out["current_version"], "latest": None},
            )
        )
    latest = dict(deps[0])
    minutes = None
    if onset_iso:
        minutes = round((parse_iso(onset_iso) - parse_iso(latest["deployed_at"])).total_seconds() / 60, 1)
    latest["minutes_before_onset"] = minutes
    correlated = minutes is not None and 0 <= minutes <= DEPLOY_CORRELATION_MIN
    return dump(
        Evidence(
            id=eid,
            source="get_recent_deployments",
            call_id=outcome.record["call_id"],
            service=svc,
            kind="deployment",
            signal=correlated,
            summary=f"{svc}: {latest['version']} deployed (previous {latest['previous_version']})"
            + (f", {minutes} min before onset" if minutes is not None else "")
            + (" — CORRELATED WITH ONSET" if correlated else ""),
            data={"current_version": out["current_version"], "latest": latest},
        )
    )


def camera_evidence(eid: str, outcome: ToolOutcome) -> dict[str, Any]:
    out = outcome.output or {}
    return dump(
        Evidence(
            id=eid,
            source="query_camera_health",
            call_id=outcome.record["call_id"],
            service=out["gateway_service"],
            kind="camera",
            signal=out["status"] != "online",
            summary=f"{out['camera_id']}: {out['status']} (rtsp {out['rtsp_state']}, fps {out['fps']}, "
            f"packet loss {out['packet_loss_pct']}%)",
            data=dict(out),
        )
    )


def unavailable_evidence(eid: str, outcome: ToolOutcome, tool: str, svc: str | None) -> dict[str, Any]:
    return dump(
        Evidence(
            id=eid,
            source=tool,
            call_id=outcome.record["call_id"],
            service=svc,
            kind="unavailable",
            signal=False,
            summary=f"{tool} for {svc or 'n/a'} unavailable ({outcome.status}: {outcome.error_class})",
            data={"status": outcome.status, "error_class": outcome.error_class},
        )
    )


# ------------------------------------------------------------------------------------------------ shared runner


class _Investigation:
    """Runs a list of read queries for one node and collects evidence, queries and errors."""

    def __init__(self, state: dict[str, Any], deps: AgentDeps, node: str) -> None:
        self.state, self.deps, self.node = state, deps, node
        self.ctx: ToolContext = deps.tool_context(state, node)
        self.evidence: list[dict[str, Any]] = []
        self.queries: list[dict[str, Any]] = []
        self.errors: list[dict[str, Any]] = []

    def run(self, tool: str, args: dict[str, Any], reason: str) -> ToolOutcome:
        self.queries.append(dump(TelemetryQuery(node=self.node, tool=tool, args=args, reason=reason)))
        outcome = self.deps.tools.call(tool, args, self.ctx)
        if not outcome.ok:
            self.errors.append(
                error(
                    self.deps,
                    self.node,
                    outcome.error_class or outcome.status,
                    outcome.record.get("error_message") or outcome.status,
                    tool=tool,
                )
            )
        return outcome

    def eid(self) -> str:
        return next_evidence_id(self.state, self.evidence)

    def add(self, outcome: ToolOutcome, build) -> None:  # type: ignore[no-untyped-def]
        """Append evidence: ``build(eid)`` for a fresh result, an "unavailable" item for a failure.

        A *deduplicated* result adds no evidence (it is the same fact we already have).
        """
        if outcome.status == "deduplicated":
            return
        if outcome.ok:
            self.evidence.append(build(self.eid()))
        else:
            self.evidence.append(
                unavailable_evidence(self.eid(), outcome, outcome.record["tool"], outcome.record["args"].get("service"))
            )

    def update(self, **extra: Any) -> dict[str, Any]:
        return {
            **self.ctx.state_update(),
            "evidence": self.evidence,
            "telemetry_queries": self.queries,
            "errors": self.errors,
            **extra,
        }


def _onset(state: dict[str, Any], new_evidence: list[dict[str, Any]]) -> str | None:
    """Earliest metric onset seen so far; falls back to the alert's fired_at."""
    onsets = [
        e["data"]["onset_at"]
        for e in [*state.get("evidence", []), *new_evidence]
        if e["kind"] == "metric" and e["data"].get("onset_at")
    ]
    return min(onsets, key=parse_iso) if onsets else (state.get("alert") or {}).get("fired_at")


# ------------------------------------------------------------------------------------------------ nodes


def collect_metrics(state: dict[str, Any], deps: AgentDeps) -> dict[str, Any]:
    """Read the metrics of every affected service (METRICS_BY_KIND) and refine severity with observed values.

    Severity can only go *up* here: if the alert under-reported the problem, the observed value wins.
    """
    inv = _Investigation(state, deps, "collect_metrics")
    tenant = deps.tenant(state)
    severity = state.get("severity")
    for svc in state.get("affected_services", []):
        info = tenant.services[svc]
        for metric in METRICS_BY_KIND[info.kind]:
            outcome = inv.run(
                "query_metrics",
                {"service": svc, "metric": metric, "window_minutes": 30},
                f"{metric} is the primary health signal of a {info.kind}",
            )
            inv.add(outcome, lambda eid, o=outcome, s=svc: metric_evidence(eid, o, s))
            if outcome.ok and outcome.output:
                observed = compute_severity(deps.policy_cfg, metric, outcome.output["current"], info.tier)
                severity = max_severity(severity, observed)
    return inv.update(severity=severity)


def search_logs(state: dict[str, Any], deps: AgentDeps) -> dict[str, Any]:
    """Search the logs of every affected service with kind-specific terms (LOGS_BY_KIND)."""
    inv = _Investigation(state, deps, "search_logs")
    tenant = deps.tenant(state)
    camera = (state.get("alert") or {}).get("labels", {}).get("camera_id")
    for svc in state.get("affected_services", []):
        kind = tenant.services[svc].kind
        if kind not in LOGS_BY_KIND:
            continue
        terms, level = LOGS_BY_KIND[kind]
        if kind == "camera_gateway" and camera:
            terms = f"{camera} {terms}"
        outcome = inv.run(
            "search_logs",
            {"service": svc, "query": terms, "level": level, "window_minutes": 30},
            f"{kind} logs explain most {state.get('incident_type')} incidents",
        )
        inv.add(outcome, lambda eid, o=outcome, s=svc, q=terms: logs_evidence(eid, o, s, q))
    return inv.update()


def investigate_dependencies(state: dict[str, Any], deps: AgentDeps) -> dict[str, Any]:
    """Recent deployments of affected services, health of their direct dependencies, and camera health."""
    inv = _Investigation(state, deps, "investigate_dependencies")
    tenant = deps.tenant(state)
    affected = state.get("affected_services", [])
    for svc in affected:
        info = tenant.services[svc]
        if info.kind in DEPLOYABLE:
            outcome = inv.run(
                "get_recent_deployments",
                {"service": svc, "window_hours": 24},
                "a recent change is the most common cause of incidents",
            )
            inv.add(outcome, lambda eid, o=outcome, s=svc: deployment_evidence(eid, o, s, _onset(state, inv.evidence)))
        for dep in info.depends_on:
            if dep in affected:
                continue
            dep_info = tenant.services[dep]
            for metric in METRICS_BY_KIND[dep_info.kind]:
                outcome = inv.run(
                    "query_metrics",
                    {"service": dep, "metric": metric, "window_minutes": 30},
                    f"is dependency {dep} healthy?",
                )
                inv.add(outcome, lambda eid, o=outcome, s=dep: metric_evidence(eid, o, s))
    camera = (state.get("alert") or {}).get("labels", {}).get("camera_id")
    if camera:
        outcome = inv.run("query_camera_health", {"camera_id": camera}, "camera alert: read the stream state")
        inv.add(outcome, lambda eid, o=outcome: camera_evidence(eid, o))
    return inv.update()


def follow_up(state: dict[str, Any], deps: AgentDeps) -> dict[str, Any]:
    """Run the read-only queries the reasoner asked for (bounded by ``max_investigation_rounds``).

    Arguments come from the reasoner, so they are validated by the executor like any other call; identical queries
    are deduplicated and, at the threshold, blocked as a loop.
    """
    inv = _Investigation(state, deps, "follow_up")
    for q in state.get("pending_follow_ups", []):
        tool, args = q["tool"], dict(q["args"])
        outcome = inv.run(tool, args, q.get("reason", "requested by analysis"))
        svc = args.get("service")
        if tool == "query_metrics":
            inv.add(outcome, lambda eid, o=outcome, s=svc: metric_evidence(eid, o, s))
        elif tool == "search_logs":
            inv.add(outcome, lambda eid, o=outcome, s=svc, a=args: logs_evidence(eid, o, s, a.get("query", "")))
        elif tool == "get_recent_deployments":
            inv.add(outcome, lambda eid, o=outcome, s=svc: deployment_evidence(eid, o, s, _onset(state, inv.evidence)))
        elif tool == "query_camera_health":
            inv.add(outcome, lambda eid, o=outcome: camera_evidence(eid, o))
    return inv.update(pending_follow_ups=[], follow_up_rounds=state.get("follow_up_rounds", 0) + 1)
