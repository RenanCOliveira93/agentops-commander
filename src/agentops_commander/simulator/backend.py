"""``SimulatedBackend``: the simulated control plane behind the tools (implements ``ToolBackend``).

It behaves like a real API in the ways that matter for the agent:

* **authentication** — every call needs the control-plane token, which the backend reads from the SecretProvider;
  the token never travels in tool arguments or state;
* **tenant scope** — a call for another tenant is refused (403);
* **latency** — each call advances the clock (virtual in simulations);
* **Idempotency-Key** — a write with a key it has already seen returns the original result without a second effect;
* **faults** — injected per tool/attempt from a ``FaultPlan``.
"""

from __future__ import annotations

import hmac
import threading
from typing import Any, Protocol

from agentops_commander.errors import (
    NotFound,
    PermissionDenied,
    RateLimited,
    SimulatedCrash,
    ToolTimeout,
    TransientError,
)
from agentops_commander.simulator.faults import FaultPlan, FaultRule
from agentops_commander.simulator.world import SimulatedWorld, _seeded

TOKEN_SECRET = "sim_control_plane_token"
HANG_LIMIT_S = 5.0  # a hanging call gives up after this long even if nobody cancels it


class SecretProvider(Protocol):
    def get(self, name: str) -> str: ...


class StaticSecretProvider:
    """Secrets held in memory (simulator). Production would read files / a vault at call time."""

    def __init__(self, values: dict[str, str]) -> None:
        self._values = dict(values)

    def get(self, name: str) -> str:
        return self._values[name]

    def values(self) -> list[str]:
        return list(self._values.values())


class SimulatedBackend:
    def __init__(self, world: SimulatedWorld, secrets: SecretProvider, faults: FaultPlan | None = None) -> None:
        self.world = world
        self.secrets = secrets
        self.faults = faults or FaultPlan()
        self.invocations: list[dict[str, Any]] = []
        self._lock = threading.Lock()  # the world is not thread-safe; timed-out stragglers may overlap

    def invoke(self, tool, tenant_id, args, *, idempotency_key, cancel):  # type: ignore[no-untyped-def]
        self.invocations.append({"tool": tool, "args": dict(args)})
        if not hmac.compare_digest(self.secrets.get(TOKEN_SECRET), self.world.api_token):
            raise PermissionDenied("invalid control-plane credentials")
        if tenant_id != self.world.spec.tenant_id:
            raise PermissionDenied("credentials not valid for this tenant")
        rule = self.faults.take(tool, args)
        if rule is not None and rule.kind not in ("hang_after_effect", "crash_after_effect"):
            self._raise_fault(rule, cancel)
        self._latency(tool, args)
        with self._lock:
            if idempotency_key is not None and idempotency_key in self.world.remote_idempotency:
                return dict(self.world.remote_idempotency[idempotency_key])  # same key → same result, no effect
            result = self._dispatch(tool, args, idempotency_key)
            if idempotency_key is not None:
                self.world.remote_idempotency[idempotency_key] = dict(result)
        if rule is not None and rule.kind == "hang_after_effect":
            cancel.wait(HANG_LIMIT_S)  # the effect happened; the caller just never hears back
            raise ToolTimeout("connection stalled after request was accepted")
        if rule is not None and rule.kind == "crash_after_effect":
            raise SimulatedCrash(f"process died after {tool} was applied")
        if rule is not None and rule.kind == "bad_output":
            return {"unexpected": "payload"}
        return result

    # --------------------------------------------------------------------------------------------------------

    def _raise_fault(self, rule: FaultRule, cancel) -> None:  # type: ignore[no-untyped-def]
        if rule.kind == "rate_limit":
            raise RateLimited("429 too many requests", retry_after_s=rule.retry_after_s)
        if rule.kind == "timeout":
            cancel.wait(HANG_LIMIT_S)
            raise ToolTimeout("no response")
        if rule.kind == "transient":
            raise TransientError("503 service unavailable")
        if rule.kind == "permission_denied":
            raise PermissionDenied("403 forbidden: target IAM policy denies this operation")
        if rule.kind == "unknown_error":
            raise RuntimeError("unexpected payload from upstream: KeyError 'items'")
        if rule.kind == "bad_output":
            return

    def _latency(self, tool: str, args: dict[str, Any]) -> None:
        rng = _seeded(self.world.spec.seed, "latency", tool, sorted(args.items()))
        seconds = (
            rng.uniform(0.15, 0.9) if tool not in ("restart_service", "rollback_deployment") else rng.uniform(1, 3)
        )
        self.world.clock.advance(seconds)

    def _service(self, name: str) -> None:
        if name not in self.world.tenant.services:
            raise NotFound(f"service {name!r} not found")

    def _dispatch(self, tool: str, args: dict[str, Any], key: str | None) -> dict[str, Any]:
        w = self.world
        if tool == "query_metrics":
            self._service(args["service"])
            return w.metric_series(args["service"], args["metric"], args["window_minutes"], args["step_seconds"])
        if tool == "search_logs":
            self._service(args["service"])
            return w.search_logs(args["service"], args["query"], args["level"], args["window_minutes"], args["limit"])
        if tool == "get_recent_deployments":
            self._service(args["service"])
            return w.recent_deployments(args["service"], args["window_hours"])
        if tool == "query_camera_health":
            health = w.camera_health(args["camera_id"])
            if health is None:
                raise NotFound(f"camera {args['camera_id']!r} not found")
            return health
        if tool == "restart_service":
            self._service(args["service"])
            return w.restart(args["service"], args.get("instance"), key or "")
        if tool == "rollback_deployment":
            self._service(args["service"])
            if args["to_version"] not in w.known_versions(args["service"]):
                raise NotFound(f"version {args['to_version']} was never deployed to {args['service']}")
            return w.rollback(args["service"], args["to_version"], key or "")
        if tool == "create_ticket":
            return w.ticket({k: v for k, v in args.items() if k != "idempotency_key"}, key or "")
        if tool == "notify_on_call":
            return w.page({k: v for k, v in args.items() if k != "idempotency_key"}, key or "")
        raise NotFound(f"tool {tool!r} not served by the simulator")


class RunbookBackend:
    """Serves ``retrieve_runbook`` from the local BM25 index."""

    def __init__(self, retriever) -> None:  # type: ignore[no-untyped-def]
        self.retriever = retriever

    def invoke(self, tool, tenant_id, args, *, idempotency_key, cancel):  # type: ignore[no-untyped-def]
        return {
            "hits": self.retriever.search(
                args["query"],
                incident_type=args.get("incident_type"),
                service_kind=args.get("service_kind"),
                k=args["k"],
            )
        }


class CompositeBackend:
    """Routes each tool to the backend that implements it."""

    def __init__(self, default, routes: dict[str, Any]) -> None:  # type: ignore[no-untyped-def]
        self.default = default
        self.routes = routes

    def invoke(self, tool, tenant_id, args, *, idempotency_key, cancel):  # type: ignore[no-untyped-def]
        backend = self.routes.get(tool, self.default)
        return backend.invoke(tool, tenant_id, args, idempotency_key=idempotency_key, cancel=cancel)
