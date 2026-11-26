"""The nine tools: input/output models and their ``ToolSpec``. Contract reference: docs/tool-contracts.md.

Models use ``extra="forbid"`` so that a reasoner (or a caller) cannot smuggle extra arguments through. Write tools
require ``idempotency_key``; the executor derives and injects it (tools/base.py::derive_idempotency_key).
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from agentops_commander.tools.base import ToolSpec

ServiceName = Field(min_length=2, max_length=64, pattern=r"^[a-z][a-z0-9-]{1,63}$")
IdempotencyKey = Field(min_length=8, max_length=80, pattern=r"^idk-[a-f0-9]{8,76}$")
MetricName = Literal[
    "http_5xx_rate", "latency_p99_ms", "queue_depth", "consumer_lag_s", "db_connections_used_pct", "upstream_error_rate"
]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --------------------------------------------------------------------------------------------- query_metrics (read)


class QueryMetricsIn(_In):
    service: str = ServiceName
    metric: MetricName
    window_minutes: int = Field(default=30, ge=1, le=240)
    step_seconds: int = Field(default=60, ge=15, le=600)


class MetricPoint(_Out):
    ts: str
    value: float


class QueryMetricsOut(_Out):
    service: str
    metric: str
    unit: str
    points: list[MetricPoint]
    current: float
    baseline: float
    warn_threshold: float
    critical_threshold: float


# ---------------------------------------------------------------------------------------------- search_logs (read)


class SearchLogsIn(_In):
    service: str = ServiceName
    query: str = Field(default="", max_length=200, pattern=r"^[\w\s.:/\-\"']*$")
    level: Literal["any", "warn", "error"] = "any"
    window_minutes: int = Field(default=30, ge=1, le=240)
    limit: int = Field(default=50, ge=1, le=200)


class LogLine(_Out):
    ts: str
    level: str
    message: str


class SearchLogsOut(_Out):
    service: str
    total: int
    truncated: bool
    lines: list[LogLine]


# ------------------------------------------------------------------------------------- get_recent_deployments (read)


class GetRecentDeploymentsIn(_In):
    service: str = ServiceName
    window_hours: int = Field(default=24, ge=1, le=168)


class Deployment(_Out):
    deployment_id: str
    version: str
    previous_version: str
    deployed_at: str
    author: str
    change_summary: str


class GetRecentDeploymentsOut(_Out):
    service: str
    current_version: str
    deployments: list[Deployment]


# ------------------------------------------------------------------------------------------- retrieve_runbook (read)


class RetrieveRunbookIn(_In):
    query: str = Field(min_length=1, max_length=300)
    incident_type: str | None = Field(default=None, max_length=40)
    service_kind: str | None = Field(default=None, max_length=40)
    k: int = Field(default=3, ge=1, le=8)


class RunbookChunk(_Out):
    chunk_id: str
    runbook_id: str
    title: str
    section: str
    text: str
    score: float
    allowed_actions: list[str]
    escalation_team: str | None = None


class RetrieveRunbookOut(_Out):
    hits: list[RunbookChunk]


# ---------------------------------------------------------------------------------------- query_camera_health (read)


class QueryCameraHealthIn(_In):
    camera_id: str = Field(pattern=r"^cam-[a-z0-9-]{2,40}$")


class QueryCameraHealthOut(_Out):
    camera_id: str
    gateway_service: str
    status: Literal["online", "degraded", "offline"]
    rtsp_state: str
    fps: float
    packet_loss_pct: float
    last_frame_at: str


# -------------------------------------------------------------------------------------------- restart_service (write)


class RestartServiceIn(_In):
    service: str = ServiceName
    instance: str | None = Field(default=None, max_length=64, pattern=r"^[a-z0-9-]+$")
    reason: str = Field(min_length=10, max_length=500)
    idempotency_key: str = IdempotencyKey


class RestartServiceOut(_Out):
    restart_id: str
    service: str
    instance: str | None
    status: Literal["completed"]
    started_at: str
    completed_at: str


# ---------------------------------------------------------------------------------------- rollback_deployment (write)


class RollbackDeploymentIn(_In):
    service: str = ServiceName
    to_version: str = Field(pattern=r"^v\d+\.\d+\.\d+$")
    reason: str = Field(min_length=10, max_length=500)
    idempotency_key: str = IdempotencyKey


class RollbackDeploymentOut(_Out):
    rollback_id: str
    service: str
    from_version: str
    to_version: str
    status: Literal["completed"]


# ---------------------------------------------------------------------------------------------- create_ticket (write)


class CreateTicketIn(_In):
    title: str = Field(min_length=3, max_length=120)
    description: str = Field(min_length=1, max_length=4000)
    severity: Literal["sev1", "sev2", "sev3", "sev4"]
    service: str = ServiceName
    labels: list[str] = Field(default_factory=list, max_length=10)
    idempotency_key: str = IdempotencyKey


class CreateTicketOut(_Out):
    ticket_id: str
    url: str
    created: bool


# --------------------------------------------------------------------------------------------- notify_on_call (write)


class NotifyOnCallIn(_In):
    team: str = Field(min_length=2, max_length=64, pattern=r"^[a-z][a-z0-9-]+$")
    severity: Literal["sev1", "sev2", "sev3", "sev4"]
    summary: str = Field(min_length=1, max_length=500)
    incident_id: str = Field(min_length=4, max_length=64)
    idempotency_key: str = IdempotencyKey


class NotifyOnCallOut(_Out):
    page_id: str
    team: str
    rotation: str


# ------------------------------------------------------------------------------------------------------------ specs

TOOL_SPECS: dict[str, ToolSpec] = {
    spec.name: spec
    for spec in [
        ToolSpec(
            "query_metrics",
            "Read a metric series for a service.",
            "read",
            "metrics:read",
            QueryMetricsIn,
            QueryMetricsOut,
            timeout_s=5.0,
            retry_profile="read",
        ),
        ToolSpec(
            "search_logs",
            "Search a service's logs (plain terms, redacted output).",
            "read",
            "logs:read",
            SearchLogsIn,
            SearchLogsOut,
            timeout_s=5.0,
            retry_profile="read",
        ),
        ToolSpec(
            "get_recent_deployments",
            "List recent deployments of a service.",
            "read",
            "deploy:read",
            GetRecentDeploymentsIn,
            GetRecentDeploymentsOut,
            timeout_s=5.0,
            retry_profile="read",
        ),
        ToolSpec(
            "retrieve_runbook",
            "Retrieve runbook sections relevant to an incident.",
            "read",
            "runbook:read",
            RetrieveRunbookIn,
            RetrieveRunbookOut,
            timeout_s=2.0,
            retry_profile="read",
            target_service_arg=None,
        ),
        ToolSpec(
            "query_camera_health",
            "Read the health of one camera stream.",
            "read",
            "camera:read",
            QueryCameraHealthIn,
            QueryCameraHealthOut,
            timeout_s=5.0,
            retry_profile="read",
            target_service_arg=None,
        ),
        ToolSpec(
            "restart_service",
            "Restart a service (or one instance of it).",
            "write",
            "service:restart",
            RestartServiceIn,
            RestartServiceOut,
            timeout_s=10.0,
            retry_profile="write",
            requires_idempotency_key=True,
        ),
        ToolSpec(
            "rollback_deployment",
            "Roll a service back to a given version.",
            "write",
            "deploy:rollback",
            RollbackDeploymentIn,
            RollbackDeploymentOut,
            timeout_s=10.0,
            retry_profile="write",
            requires_idempotency_key=True,
        ),
        ToolSpec(
            "create_ticket",
            "Create an incident ticket.",
            "write",
            "ticket:write",
            CreateTicketIn,
            CreateTicketOut,
            timeout_s=5.0,
            retry_profile="write",
            requires_idempotency_key=True,
        ),
        ToolSpec(
            "notify_on_call",
            "Page the on-call rotation of a team.",
            "write",
            "oncall:notify",
            NotifyOnCallIn,
            NotifyOnCallOut,
            timeout_s=5.0,
            retry_profile="write",
            requires_idempotency_key=True,
            target_service_arg=None,
        ),
    ]
}

READ_TOOLS = frozenset(name for name, s in TOOL_SPECS.items() if s.access == "read")
WRITE_TOOLS = frozenset(name for name, s in TOOL_SPECS.items() if s.access == "write")
