"""Small helpers shared by nodes. Each one is explicit about what it reads and returns."""

from __future__ import annotations

from typing import Any

from agentops_commander.clock import iso
from agentops_commander.domain import ErrorRecord, dump
from agentops_commander.graph.deps import AgentDeps


def error(deps: AgentDeps, node: str, error_class: str, message: str, tool: str | None = None) -> dict[str, Any]:
    """An ``ErrorRecord`` dict for the ``errors`` list (non-fatal)."""
    return dump(
        ErrorRecord(node=node, error_class=error_class, message=message[:500], at=iso(deps.clock.now()), tool=tool)
    )


def next_evidence_id(state: dict[str, Any], new: list[dict[str, Any]]) -> str:
    """Evidence ids are sequential per incident: ev-001, ev-002, ... (state evidence + evidence made in this node)."""
    return f"ev-{len(state.get('evidence', [])) + len(new) + 1:03d}"


def primary_service(state: dict[str, Any]) -> str | None:
    affected = state.get("affected_services") or []
    alert_service = (state.get("alert") or {}).get("service")
    return alert_service if alert_service in affected else (affected[0] if affected else alert_service)


def latest_output(state: dict[str, Any], tool: str, **match: Any) -> dict[str, Any] | None:
    """Most recent successful output of ``tool`` whose call args contain ``match``."""
    outputs = {r["call_id"]: r["output"] for r in state.get("tool_results", [])}
    for call in reversed(state.get("tool_calls", [])):
        if call["tool"] != tool or call["status"] not in ("succeeded", "deduplicated", "idempotent_replay"):
            continue
        if all(call["args"].get(k) == v for k, v in match.items()):
            source = call.get("replay_of") or call["call_id"]
            if source in outputs:
                return outputs[source]
            if call["call_id"] in outputs:
                return outputs[call["call_id"]]
    return None


def current_versions(state: dict[str, Any]) -> dict[str, str]:
    """Version running on each service, from the latest get_recent_deployments results."""
    versions: dict[str, str] = {}
    for result in state.get("tool_results", []):
        if result["tool"] == "get_recent_deployments":
            versions[result["output"]["service"]] = result["output"]["current_version"]
    return versions
