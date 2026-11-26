"""Domain models shared by the graph, tools, policy, API and evaluation.

These Pydantic models are the *contracts* of the system. They validate data at the edges of every node, but the
graph state itself only stores their JSON form (``model.model_dump(mode="json")``) — see docs/state-schema.md for
why. Use :func:`dump` to convert a model into a state-ready dict.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class Strict(BaseModel):
    """Base for every contract: unknown fields are rejected instead of silently ignored."""

    model_config = ConfigDict(extra="forbid")


def dump(model: BaseModel) -> dict[str, Any]:
    """Return the JSON-ready dict that goes into graph state."""
    return model.model_dump(mode="json")


# --------------------------------------------------------------------------------------------------------- enums


class IncidentType(StrEnum):
    """What the incident *looks like* (symptom). Chosen by the reasoner in ``classify``."""

    API_ERROR_RATE = "api_error_rate"
    CAMERA_OFFLINE = "camera_offline"
    QUEUE_BACKLOG = "queue_backlog"
    DB_LATENCY = "db_latency"
    EXTERNAL_DEPENDENCY = "external_dependency"
    UNKNOWN = "unknown"


class RootCause(StrEnum):
    """Why it happened. Proposed as hypotheses by the reasoner in ``analyze``."""

    BAD_DEPLOY = "bad_deploy"
    CONSUMER_STUCK = "consumer_stuck"
    CAMERA_STREAM_CRASH = "camera_stream_crash"
    DB_SATURATION = "db_saturation"
    EXTERNAL_OUTAGE = "external_outage"
    UNKNOWN = "unknown"


class Severity(StrEnum):
    SEV1 = "sev1"
    SEV2 = "sev2"
    SEV3 = "sev3"
    SEV4 = "sev4"


class RiskLevel(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class PolicyVerdict(StrEnum):
    ALLOW = "allow"
    REQUIRE_APPROVAL = "require_approval"
    DENY = "deny"


class ApprovalStatus(StrEnum):
    NOT_REQUIRED = "not_required"
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    INVALID = "invalid"


class ExecutionStatus(StrEnum):
    NOT_STARTED = "not_started"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    UNKNOWN = "unknown"  # write timed out: the side effect may or may not have happened


class EscalationReason(StrEnum):
    NEEDS_HUMAN = "needs_human"
    LOW_CONFIDENCE = "low_confidence"
    POLICY_DENIED = "policy_denied"
    APPROVAL_REJECTED = "approval_rejected"
    APPROVAL_EXPIRED = "approval_expired"
    APPROVAL_INVALID = "approval_invalid"
    PERMISSION_DENIED = "permission_denied"
    EXECUTION_FAILED = "execution_failed"
    VERIFICATION_FAILED = "verification_failed"
    LOOP_DETECTED = "loop_detected"
    BUDGET_EXHAUSTED = "budget_exhausted"
    STRUCTURED_OUTPUT_INVALID = "structured_output_invalid"
    UNKNOWN_ERROR = "unknown_error"


class Outcome(StrEnum):
    RESOLVED = "resolved"
    ESCALATED = "escalated"


# --------------------------------------------------------------------------------------------------------- input


class Alert(Strict):
    """An alert as accepted by ``POST /v1/alerts``. The tenant is *not* a field: it comes from the API principal."""

    source: str = Field(min_length=1, max_length=64, description="e.g. alertmanager, nvr, synthetic")
    dedup_key: str = Field(min_length=1, max_length=200, description="source-side identity of the alert")
    title: str = Field(default="", max_length=300)
    description: str = Field(default="", max_length=4000)
    service: str | None = Field(default=None, max_length=100)
    metric: str | None = Field(default=None, max_length=64)
    value: float | None = None
    labels: dict[str, str] = Field(default_factory=dict)
    fired_at: str | None = None

    @field_validator("labels")
    @classmethod
    def _bounded_labels(cls, v: dict[str, str]) -> dict[str, str]:
        if len(v) > 30:
            raise ValueError("at most 30 labels")
        return {str(k)[:64]: str(val)[:256] for k, val in v.items()}


class RunLimits(Strict):
    """Budgets frozen into state when a run starts (docs/adr/0009)."""

    max_steps: int = 40
    max_tool_calls: int = 30
    max_investigation_rounds: int = 2
    loop_repeat_threshold: int = 3
    deadline_at: str  # ISO 8601, computed from the injected clock at start
    max_cost_usd: float = 0.50
    max_total_retries: int = 10


# --------------------------------------------------------------------------------------------------------- tools


class ToolCallRecord(Strict):
    """Control metadata about one executor call (what was asked, what happened). Appended to ``tool_calls``."""

    call_id: str
    node: str
    tool: str
    access: Literal["read", "write"]
    args: dict[str, Any]
    fingerprint: str
    idempotency_key: str | None = None
    status: Literal[
        "succeeded",
        "failed",
        "unknown",
        "deduplicated",
        "idempotent_replay",
        "denied",
        "invalid_arguments",
        "blocked_loop",
        "blocked_budget",
    ]
    attempts: int = 0
    retries: int = 0
    error_class: str | None = None
    error_message: str | None = None
    latency_ms: float = 0.0
    started_at: str
    finished_at: str
    replay_of: str | None = None  # call_id whose result was reused


class ToolResultRecord(Strict):
    """Validated, redacted output of a successful call. Appended to ``tool_results``."""

    call_id: str
    tool: str
    output: dict[str, Any]


class TelemetryQuery(Strict):
    node: str
    tool: str
    args: dict[str, Any]
    reason: str


class Evidence(Strict):
    """A compact fact derived from a tool result; hypotheses must cite these ids."""

    id: str
    source: str  # tool name
    call_id: str | None
    service: str | None
    kind: str  # metric | logs | deployment | camera | dependency | unavailable
    summary: str
    data: dict[str, Any] = Field(default_factory=dict)
    signal: bool = False  # True when the fact is anomalous


# --------------------------------------------------------------------------------------------------------- reasoning


class ClassificationOutput(Strict):
    """What the reasoner must return from ``classify``."""

    incident_type: IncidentType
    affected_services: list[str] = Field(default_factory=list, max_length=10)
    confidence: float = Field(ge=0.0, le=1.0)
    summary: str = Field(min_length=1, max_length=500)


class Hypothesis(Strict):
    cause: RootCause
    description: str = Field(min_length=1, max_length=600)
    confidence: float = Field(ge=0.0, le=1.0)
    evidence_ids: list[str] = Field(default_factory=list, max_length=20)


class FollowUpQuery(Strict):
    tool: Literal["query_metrics", "search_logs", "get_recent_deployments", "query_camera_health"]
    args: dict[str, Any]
    reason: str = Field(min_length=1, max_length=300)


class ProposedAction(Strict):
    tool: str = Field(min_length=1, max_length=64)
    args: dict[str, Any]
    rationale: str = Field(min_length=1, max_length=800)
    runbook_ref: str | None = Field(default=None, description="chunk id of the runbook section this follows")


class AnalysisOutput(Strict):
    """What the reasoner must return from ``analyze``."""

    hypotheses: list[Hypothesis] = Field(default_factory=list, max_length=5)
    need_more_evidence: bool = False
    follow_up_queries: list[FollowUpQuery] = Field(default_factory=list, max_length=5)
    proposed_action: ProposedAction | None = None
    escalate: bool = False
    escalation_reason: str | None = Field(default=None, max_length=500)
    summary: str = Field(min_length=1, max_length=1500)


class LLMUsage(Strict):
    node: str
    reasoner: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    latency_ms: float = 0.0
    attempts: int = 1  # 1 + number of re-generations after invalid output


# --------------------------------------------------------------------------------------------------------- RAG


class RunbookHit(Strict):
    chunk_id: str
    runbook_id: str
    title: str
    section: str
    text: str
    score: float
    allowed_actions: list[str]
    escalation_team: str | None = None


# --------------------------------------------------------------------------------------------------------- policy


class ImpactAssessment(Strict):
    service: str
    tier: int
    dependents: list[str]
    summary: str


class CompensationPlan(Strict):
    reversible: bool
    tool: str | None = None
    args: dict[str, Any] = Field(default_factory=dict)
    description: str


class PolicyDecision(Strict):
    decision: PolicyVerdict
    risk_level: RiskLevel
    requires_approval: bool
    reasons: list[str]
    rule_ids: list[str]
    impact: ImpactAssessment | None = None
    compensation_plan: CompensationPlan | None = None
    approval_ttl_seconds: int | None = None


# --------------------------------------------------------------------------------------------------------- approval


class ApprovalCard(Strict):
    """Everything an approver sees before deciding (docs/node-catalog.md §11)."""

    incident_id: str
    tenant_id: str
    severity: str
    incident_type: str
    summary: str
    hypothesis: dict[str, Any] | None
    evidence: list[dict[str, Any]]
    # What the agent tried to measure and could not. An approver needs this to judge how solid the hypothesis is:
    # "the database could not be measured" is a reason to doubt a rollback of the API in front of it.
    gaps: list[str] = Field(default_factory=list)
    action: dict[str, Any]
    action_hash: str
    impact: dict[str, Any] | None
    risk_level: str
    reasons: list[str]
    compensation_plan: dict[str, Any] | None
    expires_at: str


class ApprovalRequest(Strict):
    approval_id: str
    action_hash: str
    requested_at: str
    expires_at: str
    card: ApprovalCard


class ApprovalDecisionInput(Strict):
    """Resume payload for ``await_approval`` (built by the API after authenticating the approver)."""

    decision: Literal["approve", "reject"]
    approver: str = Field(min_length=1, max_length=100)
    approver_tenant: str
    approver_roles: list[str]
    action_hash: str
    reason: str = Field(default="", max_length=1000)


class ApprovalDecision(Strict):
    approval_id: str
    status: ApprovalStatus
    approver: str | None
    decided_at: str
    reason: str
    problems: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------------------------------------- outcome


class VerificationCheck(Strict):
    name: str
    observed: float | str | None
    threshold: float | str | None
    passed: bool


class VerificationResult(Strict):
    healthy: bool
    checks: list[VerificationCheck]
    measured_at: str


class ErrorRecord(Strict):
    node: str
    error_class: str
    message: str
    at: str
    tool: str | None = None


class IncidentReport(Strict):
    incident_id: str
    tenant_id: str
    thread_id: str
    outcome: Outcome
    title: str
    severity: str | None
    incident_type: str | None
    root_cause: str | None
    root_cause_confidence: float | None
    summary: str
    affected_services: list[str]
    action: dict[str, Any] | None
    policy: dict[str, Any] | None
    approval: dict[str, Any] | None
    execution_status: str
    verification: dict[str, Any] | None
    compensation: dict[str, Any] | None
    escalation_reason: str | None
    escalation: dict[str, Any] | None
    timeline: dict[str, str]
    counters: dict[str, float]
    errors: list[dict[str, Any]]
    evidence_ids: list[str]
