"""FastAPI application.

Routes (all JSON routes need an API key; see api/auth.py):

    POST /v1/alerts                          alert_source   accept an alert → 202 (or 200 "duplicate")
    GET  /v1/incidents                       viewer         list the tenant's incidents
    GET  /v1/incidents/{id}                  viewer         state summary, pending interrupt, evidence, tool calls
    GET  /v1/incidents/{id}/audit            viewer         audit events + hash-chain verification
    GET  /v1/incidents/{id}/history          viewer         checkpoints of the thread (newest first)
    POST /v1/incidents/{id}/approval         approver       approve / reject the pending action (by action_hash)
    POST /v1/incidents/{id}/input            viewer         answer a missing-information request
    GET  /v1/simulator/scenarios             viewer         scenario catalog            (dev only)
    POST /v1/simulator/scenarios/{name}      alert_source   inject a scenario's alert   (dev only)
    GET  /ui, /ui/incidents/{id}             viewer         HTML incident list and approval page (HTTP Basic)
    GET  /healthz, /readyz, /metrics                        liveness, readiness (DB ping), Prometheus

Every incident lookup is scoped by the caller's tenant: another tenant's incident is a 404, never a 403.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, Literal
from urllib.parse import parse_qs, urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agentops_commander.api import ui
from agentops_commander.api.auth import current_principal, require
from agentops_commander.api.service import IncidentService, NotFound, Unavailable
from agentops_commander.config import Settings, get_settings
from agentops_commander.domain import Alert
from agentops_commander.errors import ConfigError
from agentops_commander.graph.runtime import InputRejected
from agentops_commander.observability import tracing
from agentops_commander.observability.log_setup import setup_logging
from agentops_commander.persistence.locks import LockNotAcquired
from agentops_commander.security import Principal
from agentops_commander.simulator.scenarios import SCENARIOS


class ApprovalBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["approve", "reject"]
    action_hash: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    reason: str = Field(default="", max_length=1000)


class InputBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    values: dict[str, str] = Field(max_length=5)


def build_service(settings: Settings) -> IncidentService:
    from agentops_commander.factory import build_persistence, load_static

    return IncidentService(settings, load_static(settings), build_persistence(settings))


def create_app(settings: Settings | None = None, service: IncidentService | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):  # type: ignore[no-untyped-def]
        setup_logging(settings.log_level, settings.log_format)
        tracing.setup_tracing(reasoner=settings.reasoner)
        owned = service is None
        app.state.service = service or build_service(settings)
        yield
        if owned:
            app.state.service.close()
            app.state.service.persistence.close()

    app = FastAPI(
        title="AgentOps Commander",
        version="0.1.0",
        summary="Stateful incident-response agent (LangGraph) operating on a simulated environment.",
        lifespan=lifespan,
    )
    if service is not None:  # tests: available without running the lifespan
        app.state.service = service

    def svc(request: Request) -> IncidentService:
        return request.app.state.service  # type: ignore[no-any-return]

    # ---------------------------------------------------------------------------------------------- errors

    @app.exception_handler(NotFound)
    async def _not_found(request: Request, exc: NotFound) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(InputRejected)
    async def _rejected(request: Request, exc: InputRejected) -> JSONResponse:
        code = 404 if str(exc) == "incident not found" else 409
        return JSONResponse({"detail": str(exc)}, status_code=code)

    @app.exception_handler(LockNotAcquired)
    async def _locked(request: Request, exc: LockNotAcquired) -> JSONResponse:
        return JSONResponse({"detail": "incident is being processed; retry"}, status_code=409)

    @app.exception_handler(Unavailable)
    async def _unavailable(request: Request, exc: Unavailable) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=503)

    @app.exception_handler(ConfigError)
    async def _config(request: Request, exc: ConfigError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=422)

    # ---------------------------------------------------------------------------------------------- health

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    def readyz(request: Request) -> Response:
        pool = svc(request).persistence.pool
        if pool is not None:
            try:
                with pool.connection(timeout=2) as conn:
                    conn.execute("SELECT 1", prepare=False)
            except Exception as exc:
                return JSONResponse({"status": "unavailable", "detail": type(exc).__name__}, status_code=503)
        return JSONResponse({"status": "ready", "persistence": "postgres" if pool else "memory"})

    @app.get("/metrics", include_in_schema=False)
    def metrics_endpoint() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    # ---------------------------------------------------------------------------------------------- alerts

    @app.post("/v1/alerts", status_code=202)
    def post_alert(
        alert: Alert, request: Request, response: Response, p: Principal = Depends(require("alert_source"))
    ) -> dict[str, Any]:
        result = svc(request).submit_alert(p, alert)
        if result["status"] == "duplicate":
            response.status_code = status.HTTP_200_OK
        return result

    # ---------------------------------------------------------------------------------------------- incidents

    @app.get("/v1/incidents")
    def list_incidents(request: Request, limit: int = 50, p: Principal = Depends(require("viewer"))) -> list[Any]:
        return svc(request).list_incidents(p, min(max(limit, 1), 200))

    @app.get("/v1/incidents/{incident_id}")
    def get_incident(incident_id: str, request: Request, p: Principal = Depends(require("viewer"))) -> dict[str, Any]:
        return svc(request).get(p, incident_id)

    @app.get("/v1/incidents/{incident_id}/audit")
    def get_audit(incident_id: str, request: Request, p: Principal = Depends(require("viewer"))) -> dict[str, Any]:
        return svc(request).audit(p, incident_id)

    @app.get("/v1/incidents/{incident_id}/history")
    def get_history(
        incident_id: str, request: Request, limit: int = 100, p: Principal = Depends(require("viewer"))
    ) -> list[Any]:
        return svc(request).history(p, incident_id, min(max(limit, 1), 500))

    @app.post("/v1/incidents/{incident_id}/approval")
    def post_approval(
        incident_id: str, body: ApprovalBody, request: Request, p: Principal = Depends(current_principal)
    ) -> dict[str, Any]:
        # The approver role is checked by the runtime (and again in the graph), after the tenant check, so a
        # caller from another tenant gets 404 rather than learning that the incident exists.
        return svc(request).decide(
            p, incident_id, decision=body.decision, action_hash=body.action_hash, reason=body.reason
        )

    @app.post("/v1/incidents/{incident_id}/input")
    def post_input(
        incident_id: str, body: InputBody, request: Request, p: Principal = Depends(require("viewer"))
    ) -> dict[str, Any]:
        return svc(request).supply_info(p, incident_id, body.values)

    # ---------------------------------------------------------------------------------------------- simulator

    if settings.enable_simulator_api:

        @app.get("/v1/simulator/scenarios")
        def list_scenarios(p: Principal = Depends(require("viewer"))) -> list[dict[str, Any]]:
            return [
                {
                    "name": s.name,
                    "description": s.description,
                    "cause": s.world.cause,
                    "expected_outcome": s.expect.outcome,
                    "expected_reason": s.expect.escalation_reason,
                }
                for s in SCENARIOS.values()
                if s.world.tenant_id == p.tenant
            ]

        @app.post("/v1/simulator/scenarios/{name}", status_code=202)
        def run_scenario(
            name: str, request: Request, seed: int | None = None, p: Principal = Depends(require("alert_source"))
        ) -> dict[str, Any]:
            return svc(request).run_scenario(p, name, seed)

    # ---------------------------------------------------------------------------------------------- UI

    def _same_origin(request: Request) -> None:
        """CSRF guard for browser form posts: HTTP Basic credentials are sent automatically by the browser."""
        origin = request.headers.get("origin") or request.headers.get("referer")
        if not origin or urlsplit(origin).netloc != request.headers.get("host"):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "cross-origin form post refused")

    async def _form(request: Request) -> dict[str, str]:
        raw = (await request.body()).decode("utf-8", errors="replace")
        return {k: v[0] for k, v in parse_qs(raw, max_num_fields=10).items()}

    @app.get("/", include_in_schema=False)
    def root() -> RedirectResponse:
        return RedirectResponse("/ui")

    @app.get("/ui", response_class=HTMLResponse, include_in_schema=False)
    def ui_list(request: Request, p: Principal = Depends(require("viewer"))) -> str:
        scenarios = (
            [s for s in SCENARIOS.values() if s.world.tenant_id == p.tenant] if settings.enable_simulator_api else []
        )
        return ui.incident_list(p, svc(request).list_incidents(p), scenarios)

    @app.get("/ui/incidents/{incident_id}", response_class=HTMLResponse, include_in_schema=False)
    def ui_detail(incident_id: str, request: Request, p: Principal = Depends(require("viewer"))) -> str:
        s = svc(request)
        return ui.incident_detail(p, s.get(p, incident_id), s.audit(p, incident_id))

    @app.post("/ui/incidents/{incident_id}/approval", include_in_schema=False)
    async def ui_approval(incident_id: str, request: Request, p: Principal = Depends(current_principal)) -> Response:
        _same_origin(request)
        form = await _form(request)
        try:
            body = ApprovalBody.model_validate({k: form.get(k, "") for k in ("decision", "action_hash", "reason")})
        except ValidationError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "invalid approval form") from exc
        svc(request).decide(p, incident_id, decision=body.decision, action_hash=body.action_hash, reason=body.reason)
        return RedirectResponse(f"/ui/incidents/{incident_id}", status_code=303)

    @app.post("/ui/incidents/{incident_id}/input", include_in_schema=False)
    async def ui_input(incident_id: str, request: Request, p: Principal = Depends(require("viewer"))) -> Response:
        _same_origin(request)
        form = await _form(request)
        svc(request).supply_info(p, incident_id, {"service": form.get("service", "")})
        return RedirectResponse(f"/ui/incidents/{incident_id}", status_code=303)

    @app.post("/ui/scenarios/{name}", include_in_schema=False)
    async def ui_scenario(name: str, request: Request, p: Principal = Depends(current_principal)) -> Response:
        _same_origin(request)
        if not settings.enable_simulator_api:
            raise HTTPException(404)
        if not p.has("alert_source") and not p.has("approver"):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "role alert_source or approver required")
        form = await _form(request)
        seed = int(form["seed"]) if form.get("seed", "").isdigit() else None
        result = svc(request).run_scenario(p, name, seed)
        svc(request).wait(result["incident_id"], p.tenant, timeout=30)
        return RedirectResponse(f"/ui/incidents/{result['incident_id']}", status_code=303)

    return app


def app_factory() -> FastAPI:
    """Entry point for ``uvicorn --factory agentops_commander.api.app:app_factory``."""
    return create_app()
