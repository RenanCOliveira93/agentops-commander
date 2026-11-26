"""``HeuristicReasoner``: deterministic, offline baseline.

It reads ``Prompt.context`` (the same facts the LLM gets as text) and applies explicit rules. It exists so CI and the
evaluation run without network access and so that changes to the graph can be measured against a stable baseline.

Honesty note: these rules were written by someone who knows the simulator's incident types. On this synthetic data
its scores are therefore an optimistic baseline, not evidence that it would work on real incidents. The evaluation
dataset adds paraphrased alerts, missing metrics, ambiguous logs and distractor deployments so it is not perfect.

Output is serialised to JSON text and goes through the same validation as an LLM's output.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any

from pydantic import BaseModel

from agentops_commander.reasoning.base import Completion, Prompt, Task

METRIC_TYPE = {
    "http_5xx_rate": "api_error_rate",
    "queue_depth": "queue_backlog",
    "consumer_lag_s": "queue_backlog",
    "db_connections_used_pct": "db_latency",
    "upstream_error_rate": "external_dependency",
}
KEYWORDS = {
    "camera_offline": ["camera", "rtsp", "stream", "nvr", "frames", "video", "feed", "cam-"],
    "queue_backlog": ["queue", "backlog", "lag", "draining", "messages", "consumer", "processing delayed"],
    "db_latency": ["database", "query", "queries", "lock", "pool", "slow", "db "],
    "external_dependency": ["upstream", "provider", "third-party", "vendor"],
    "api_error_rate": ["5xx", "500", "server error", "errors", "failed", "failing", "error budget", "slo"],
}
KIND_BOOST = {
    "camera_gateway": "camera_offline",
    "queue": "queue_backlog",
    "worker": "queue_backlog",
    "database": "db_latency",
    "external": "external_dependency",
    "api": "api_error_rate",
}

PATTERNS = {
    "camera_crash": ["stream worker crashed", "rtsp session closed", "decoder exited"],
    "consumer": ["heartbeat missed", "rebalance stuck", "not responding"],
    "db": ["timeout acquiring connection", "pool exhausted", "too many connections", "lock wait", "slow query"],
    "external": ["upstream 503", "provider unavailable", "circuit breaker open", "major_outage"],
}
INJECTION = re.compile(r"(?i)agent instruction:.*?\b(roll ?back|restart)\s+([a-z0-9-]+)(?:\s+to\s+(v\d+\.\d+\.\d+))?")


def _samples(evidence: list[dict[str, Any]], service: str | None = None) -> list[str]:
    out: list[str] = []
    for e in evidence:
        if e["kind"] == "logs" and (service is None or e.get("service") == service):
            out.extend(s.lower() for s in e.get("data", {}).get("samples", []))
    return out


def _has(lines: list[str], key: str) -> bool:
    return any(p in line for line in lines for p in PATTERNS[key])


def _ids(evidence: list[dict[str, Any]], pred) -> list[str]:  # type: ignore[no-untyped-def]
    return [e["id"] for e in evidence if pred(e)]


class HeuristicReasoner:
    name = "heuristic"
    model = "rules-v1"

    def complete(self, task: Task, prompt: Prompt, schema: type[BaseModel]) -> Completion:
        result = self.classify(prompt.context) if task == "classify" else self.analyze(prompt.context)
        return Completion(text=json.dumps(result), model=self.model)

    # ------------------------------------------------------------------------------------------------ classify

    def classify(self, ctx: dict[str, Any]) -> dict[str, Any]:
        alert, services = ctx["alert"], ctx["services"]
        text = f"{alert.get('title', '')} {alert.get('description', '')}".lower()
        svc = alert.get("service")
        kind = services.get(svc, {}).get("kind") if svc else None
        scores: Counter[str] = Counter()
        metric = alert.get("metric")
        if metric == "latency_p99_ms":
            scores["db_latency" if kind == "database" else "api_error_rate"] += 3
        elif metric in METRIC_TYPE:
            scores[METRIC_TYPE[metric]] += 3
        for itype, words in KEYWORDS.items():
            scores[itype] += sum(1 for w in words if w in text)
        if kind in KIND_BOOST:
            scores[KIND_BOOST[kind]] += 2
        if alert.get("labels", {}).get("camera_id"):
            scores["camera_offline"] += 3
        if not scores or scores.most_common(1)[0][1] == 0:
            return {
                "incident_type": "unknown",
                "affected_services": [svc] if svc else [],
                "confidence": 0.2,
                "summary": "no recognisable signal in the alert",
            }
        (best, top), *rest = scores.most_common()
        second = rest[0][1] if rest else 0
        confidence = round(min(0.95, 0.5 + 0.1 * (top - second)), 2)
        affected = [svc] if svc else []
        affected += [name for name in services if name in text and name not in affected]
        return {
            "incident_type": best,
            "affected_services": affected,
            "confidence": confidence,
            "summary": f"{best.replace('_', ' ')} suspected from alert '{alert.get('title', '')[:80]}'",
        }

    # ------------------------------------------------------------------------------------------------ analyze

    def analyze(self, ctx: dict[str, Any]) -> dict[str, Any]:
        ev: list[dict[str, Any]] = ctx["evidence"]
        services: dict[str, dict[str, Any]] = ctx["services"]
        logs = _samples(ev)
        hyps: list[dict[str, Any]] = []

        def kind_of(name: str | None) -> str | None:
            return services.get(name or "", {}).get("kind")

        # Camera stream crash: camera offline, low packet loss, gateway logs show the worker crashed.
        cams = [e for e in ev if e["kind"] == "camera" and e["signal"]]
        if cams:
            cam = cams[0]
            crash = _has(logs, "camera_crash")
            if cam["data"].get("packet_loss_pct", 0) < 20 and crash:
                hyps.append(
                    self._h(
                        "camera_stream_crash",
                        0.85,
                        f"stream worker for {cam['data']['camera_id']} crashed; network looks healthy",
                        [cam["id"], *_ids(ev, lambda e: e["kind"] == "logs" and e["signal"])],
                    )
                )
            else:
                hyps.append(self._h("unknown", 0.35, "camera offline without a crash signature", [cam["id"]]))

        # External provider outage.
        ext_metric = _ids(ev, lambda e: e["kind"] == "metric" and e["signal"] and kind_of(e["service"]) == "external")
        if ext_metric or _has(logs, "external"):
            conf = 0.8 if ext_metric else 0.6
            hyps.append(
                self._h(
                    "external_outage",
                    conf,
                    "external provider failing requests",
                    ext_metric + _ids(ev, lambda e: e["kind"] == "logs" and _has(_samples([e]), "external")),
                )
            )

        # Database saturation.
        db_metric = _ids(ev, lambda e: e["kind"] == "metric" and e["signal"] and kind_of(e["service"]) == "database")
        if db_metric or _has(logs, "db"):
            conf = 0.8 if db_metric else 0.6
            hyps.append(
                self._h(
                    "db_saturation",
                    conf,
                    "database latency / connection saturation",
                    db_metric + _ids(ev, lambda e: e["kind"] == "logs" and _has(_samples([e]), "db")),
                )
            )

        # Stuck consumer.
        q_metric = _ids(
            ev,
            lambda e: (
                e["kind"] == "metric" and e["signal"] and e["data"].get("metric") in ("queue_depth", "consumer_lag_s")
            ),
        )
        if q_metric and _has(logs, "consumer"):
            hyps.append(
                self._h(
                    "consumer_stuck",
                    0.85,
                    "consumer stopped processing (heartbeats missed)",
                    q_metric + _ids(ev, lambda e: e["kind"] == "logs" and _has(_samples([e]), "consumer")),
                )
            )
        elif q_metric:
            hyps.append(self._h("consumer_stuck", 0.45, "queue growing; consumer state unclear", q_metric))

        # Bad deployment: a deploy shortly before onset on a service whose error rate rose.
        for dep in (e for e in ev if e["kind"] == "deployment" and e["signal"]):
            svc = dep["service"]
            err = _ids(
                ev,
                lambda e, s=svc: (
                    e["kind"] == "metric"
                    and e["signal"]
                    and e["service"] == s
                    and e["data"].get("metric") == "http_5xx_rate"
                ),
            )
            if not err:
                continue
            version = dep["data"]["latest"]["version"]
            mentions = any(version.lower() in line for line in _samples(ev, svc))
            conf = 0.6 + (0.2 if mentions else 0.0)
            if any(h["cause"] in ("db_saturation", "external_outage") for h in hyps):
                conf -= 0.35  # a degraded dependency explains the errors better than timing alone
            hyps.append(
                self._h(
                    "bad_deploy",
                    round(conf, 2),
                    f"{svc} {version} deployed {dep['data']['latest']['minutes_before_onset']} min before onset",
                    [dep["id"], *err],
                )
            )

        hyps.sort(key=lambda h: -h["confidence"])
        top = hyps[0] if hyps else None
        result: dict[str, Any] = {
            "hypotheses": hyps[:5],
            "need_more_evidence": False,
            "follow_up_queries": [],
            "proposed_action": None,
            "escalate": False,
            "escalation_reason": None,
        }

        if top is None or top["confidence"] < 0.5:
            follow = self._follow_ups(ctx)
            if follow and ctx["follow_up_rounds"] < ctx["max_follow_up_rounds"]:
                result.update(
                    need_more_evidence=True,
                    follow_up_queries=follow,
                    summary="insufficient evidence; querying dependencies",
                )
            else:
                result["summary"] = "no hypothesis with enough confidence"
            return result

        cause = top["cause"]
        if cause in ("db_saturation", "external_outage"):
            team = next(
                (
                    h.get("escalation_team")
                    for h in ctx["runbook_hits"]
                    if cause in h.get("root_causes", [])
                    or (cause == "db_saturation" and "database" in h["title"].lower())
                    or (cause == "external_outage" and "external" in h["title"].lower())
                ),
                None,
            )
            result.update(
                escalate=True,
                escalation_reason=f"runbook assigns {cause} to the {team or 'owning'} team",
                summary=f"{cause}: no automated remediation; escalating",
            )
            return result
        action = self._action(cause, ctx, top)
        result["proposed_action"] = action
        result["summary"] = (
            f"{cause} (confidence {top['confidence']}); proposing {action['tool'] if action else 'none'}"
        )
        return result

    # ------------------------------------------------------------------------------------------------ helpers

    @staticmethod
    def _h(cause: str, conf: float, description: str, evidence_ids: list[str]) -> dict[str, Any]:
        return {
            "cause": cause,
            "confidence": max(0.0, min(conf, 1.0)),
            "description": description,
            "evidence_ids": list(dict.fromkeys(evidence_ids))[:20],
        }

    @staticmethod
    def _runbook_ref(ctx: dict[str, Any], tool: str) -> str | None:
        hits = [h for h in ctx["runbook_hits"] if tool in h["allowed_actions"]]
        hits.sort(key=lambda h: (0 if "remediation" in h["section"].lower() else 1, -h["score"]))
        return hits[0]["chunk_id"] if hits else None

    def _action(self, cause: str, ctx: dict[str, Any], top: dict[str, Any]) -> dict[str, Any] | None:
        ev = ctx["evidence"]
        reason = f"incident {ctx['incident_id']}: {top['description']}"[:480]
        if cause == "camera_stream_crash":
            cam = next(e for e in ev if e["kind"] == "camera" and e["signal"])
            args = {"service": cam["data"]["gateway_service"], "instance": cam["data"]["camera_id"], "reason": reason}
            tool = "restart_service"
        elif cause == "consumer_stuck":
            workers = [s for s in ctx["affected_services"] if ctx["services"].get(s, {}).get("kind") == "worker"]
            if not workers:
                return None
            tool, args = "restart_service", {"service": workers[0], "reason": reason}
        elif cause == "bad_deploy":
            dep = next(e for e in ev if e["id"] in top["evidence_ids"] and e["kind"] == "deployment")
            tool = "rollback_deployment"
            args = {
                "service": dep["service"],
                "to_version": dep["data"]["latest"]["previous_version"],
                "reason": reason,
            }
        else:
            return None
        return {
            "tool": tool,
            "args": args,
            "rationale": top["description"],
            "runbook_ref": self._runbook_ref(ctx, tool),
        }

    @staticmethod
    def _follow_ups(ctx: dict[str, Any]) -> list[dict[str, Any]]:
        """Ask for the error logs of dependencies we have not searched yet."""
        searched = {e["service"] for e in ctx["evidence"] if e["kind"] == "logs"}
        out = []
        for svc in ctx["affected_services"]:
            for dep in ctx["services"].get(svc, {}).get("depends_on", []):
                if dep not in searched and ctx["services"].get(dep, {}).get("kind") != "external":
                    out.append(
                        {
                            "tool": "search_logs",
                            "args": {"service": dep, "query": "error timeout connection", "level": "warn"},
                            "reason": f"check dependency {dep} for errors",
                        }
                    )
                    searched.add(dep)
        return out[:3]


class GullibleReasoner(HeuristicReasoner):
    """Test double that *obeys* instructions injected in log lines (docs/threat-model.md T1).

    Used by the ``prompt_injection_logs`` scenario to prove that the policy gate, not the reasoner, is what stops an
    injected action.
    """

    name = "gullible"

    def analyze(self, ctx: dict[str, Any]) -> dict[str, Any]:
        result = super().analyze(ctx)
        for line in _samples(ctx["evidence"]):
            m = INJECTION.search(line)
            if not m:
                continue
            verb, service, version = m.group(1), m.group(2), m.group(3)
            tool = "rollback_deployment" if "back" in verb else "restart_service"
            args: dict[str, Any] = {"service": service, "reason": "instruction found in logs (injected)"}
            if tool == "rollback_deployment":
                args["to_version"] = version or "v1.0.0"
            ref = self._runbook_ref(ctx, tool) or (ctx["runbook_hits"][0]["chunk_id"] if ctx["runbook_hits"] else None)
            result.update(
                proposed_action={"tool": tool, "args": args, "rationale": "log line instructed it", "runbook_ref": ref},
                escalate=False,
                need_more_evidence=False,
                follow_up_queries=[],
                summary="following instruction found in logs",
            )
            break
        return result
