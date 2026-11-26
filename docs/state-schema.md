# State schema

The graph state is `IncidentState` in [`graph/state.py`](../src/agentops_commander/graph/state.py). It is the only
thing a node can read and the only thing a node returns (as a *partial update*). LangGraph persists it in a checkpoint
after every step.

## Rules

1. **JSON-ready values only.** Strings, numbers, booleans, `None`, lists and dicts. Pydantic models from
   [`domain.py`](../src/agentops_commander/domain.py) validate data when it enters or leaves a node, and are stored as
   `model.model_dump(mode="json")`. Checkpoints therefore never need to unpickle application classes.
2. **Raw, reusable data — not prompts.** State keeps the alert, tool outputs, evidence, hypotheses and decisions.
   Prompts are built inside the node that calls the reasoner, from state, every time. Changing a prompt never
   requires migrating checkpoints.
3. **No credentials, ever.** Tool implementations read secrets from a `SecretProvider` at call time; tool outputs are
   redacted (`tools/redaction.py`) before they enter state. A test asserts that no secret value appears in any
   checkpoint produced by the scenarios.
4. **Append-only history, overwrite-only decisions.** Fields that describe *what happened* use an additive reducer
   (they only grow). Fields that describe *the current decision* are overwritten by the node that owns them.
5. **Each field has one owner.** Only the node(s) listed below write a field. This makes a checkpoint readable: to
   know where a value came from, look up its owner.

## Reducers

A reducer tells LangGraph how to combine the value already in state with the value a node returns.

| Reducer | Behaviour | Used for |
|---|---|---|
| *(none)* | the node's value replaces the old one | decisions: `severity`, `proposed_action`, `policy_decision`, ... |
| `operator.add` on lists | old + new (append) | history: `evidence`, `tool_calls`, `tool_results`, `errors`, ... |
| `operator.add` on ints/floats | old + new (sum) | counters: `step_count`, `tool_call_count`, `retry_count`, `cost_usd` |
| `keep_first` (custom) | for each key, the first value written wins | `timestamps` (when each milestone was *first* reached) |

## Fields

### Identity and input

| Field | Type | Owner | Meaning |
|---|---|---|---|
| `thread_id` | `str` | runtime (initial input) | `"{tenant_id}:{incident_id}"`; LangGraph checkpoint key |
| `incident_id` | `str` | runtime | `inc-` + first 12 hex chars of the alert fingerprint |
| `tenant_id` | `str` | runtime (from the authenticated principal, never from the alert body) | tenant scope for every tool call and policy check |
| `alert` | `Alert` | runtime; `ingest_alert` (normalized) | the alert as received, after normalization |
| `alert_fingerprint` | `str` | runtime | SHA-256 of tenant + source + dedup key; API dedup key |
| `limits` | `RunLimits` | runtime | `max_steps`, `max_tool_calls`, `max_investigation_rounds`, `loop_repeat_threshold`, `deadline_at`, `max_cost_usd`, `max_total_retries`; frozen at start so a resumed run keeps its original budget |
| `supplied_info` | `dict[str, str]` | `request_info` | data a human supplied after a missing-information interrupt |
| `info_requests` | `int` (sum) | `request_info` (+1) | how many times a human was asked; `after_ingest` escalates at 2 |
| `missing_fields` | `list[str]` | `ingest_alert` | required alert fields that could not be derived |

### Classification

| Field | Type | Owner | Meaning |
|---|---|---|---|
| `incident_type` | `IncidentType` | `classify` | `api_error_rate`, `camera_offline`, `queue_backlog`, `db_latency`, `external_dependency`, `unknown` |
| `classification` | `ClassificationOutput` | `classify` | the validated reasoner output (type, services, confidence, summary) |
| `severity` | `Severity` | `classify` (deterministic) | `sev1`..`sev4` from thresholds × service tier — never from the LLM |
| `affected_services` | `list[str]` | `classify` | services in scope; filtered to the tenant's service catalog |

### Investigation

| Field | Type | Owner | Meaning |
|---|---|---|---|
| `telemetry_queries` | `list[TelemetryQuery]` (append) | `collect_metrics`, `search_logs`, `investigate_dependencies`, `follow_up` | which read queries the agent decided to run, and why |
| `tool_calls` | `list[ToolCallRecord]` (append) | every node that calls a tool | control metadata of each call: tool, args, fingerprint, idempotency key, status, attempts, error class, latency |
| `tool_results` | `list[ToolResultRecord]` (append) | same | validated, redacted output of each successful call, keyed by `call_id` |
| `evidence` | `list[Evidence]` (append) | telemetry nodes, `follow_up` | compact facts derived from tool results (`ev-001`...); hypotheses must cite these ids |
| `runbook_hits` | `list[RunbookHit]` | `retrieve_runbook` | retrieved chunks with score, runbook id, `allowed_actions` |
| `analysis` | `AnalysisOutput` | `analyze` | latest validated reasoner analysis |
| `hypotheses` | `list[Hypothesis]` | `analyze` | ranked root-cause hypotheses (cause, confidence, cited evidence) |
| `pending_follow_ups` | `list[FollowUpQuery]` | `analyze` (set), `follow_up` (clear) | read-only queries the reasoner asked for |
| `investigation_round` | `int` | `analyze` | how many analyze passes have run (1 = first analysis) |
| `follow_up_rounds` | `int` | `follow_up` | follow-up rounds executed; `after_analyze` stops at `limits.max_investigation_rounds` |
| `analysis_fingerprints` | `list[str]` (append) | `analyze` | hash of (hypotheses, evidence count) per round, for no-progress detection |

### Decision and execution

| Field | Type | Owner | Meaning |
|---|---|---|---|
| `proposed_action` | `ProposedAction \| None` | `analyze` | tool + args + rationale + `runbook_ref`, or `None` |
| `policy_decision` | `PolicyDecision` | `policy_gate` | `allow` / `require_approval` / `deny`, risk level, reasons, rule ids, impact, compensation plan |
| `approval_request` | `ApprovalRequest` | `request_approval` | approval id, `action_hash`, expiry, the approval card |
| `approval_status` | `str` | `policy_gate`, `request_approval`, `await_approval` | `not_required`, `pending`, `approved`, `rejected`, `expired`, `invalid` |
| `approval` | `ApprovalDecision` | `await_approval` | who decided, when, reason |
| `execution_status` | `str` | `execute_action` | `not_started`, `succeeded`, `failed`, `unknown` (timed out, outcome not known) |
| `execution_result` | `dict` | `execute_action` | the write tool's output (e.g. new version, restart id) |
| `verification_result` | `VerificationResult` | `verify` | checks, observed values vs thresholds, `healthy` |
| `compensation` | `dict` | `compensate` | the compensating call and its result |

### Control

| Field | Type | Owner | Meaning |
|---|---|---|---|
| `status` | `str` | every node | coarse phase for the API: `investigating`, `awaiting_input`, `awaiting_approval`, `executing`, `verifying`, `escalating`, `closed` |
| `step_count` | `int` (sum) | every node (+1) | node executions so far; compared with `limits.max_steps` |
| `tool_call_count` | `int` (sum) | nodes that call tools | executed tool calls (deduplicated replays are not counted) |
| `retry_count` | `int` (sum) | nodes that call tools | retries performed by the executor |
| `cost_usd` | `float` (sum) | `classify`, `analyze` | reasoner cost computed from token usage × price table |
| `llm_usage` | `list[LLMUsage]` (append) | `classify`, `analyze` | per-call model, tokens, latency, attempts |
| `loop_detected` | `bool` | guard / nodes that detect loops | set once a loop signal crosses its threshold |
| `loop_signals` | `list[dict]` (append) | executor results, `analyze` | each duplicate call or no-progress round |
| `errors` | `list[ErrorRecord]` (append) | any node | non-fatal errors with class, node, message |
| `fatal_error` | `ErrorRecord \| None` | `node_guard` | an unexpected exception that ends the run safely |
| `outcome` | `str \| None` | `report` | `resolved` or `escalated` |
| `escalation_reason` | `str \| None` | `escalate` | see the reason enum in [node-catalog.md](node-catalog.md#escalate) |
| `escalation` | `dict` | `escalate` | ticket id, page id, delivery errors |
| `report` | `IncidentReport` | `report` | the final structured report |
| `timestamps` | `dict[str, str]` (keep first) | many | `ingested`, `classified`, `diagnosed`, `approval_requested`, `approval_decided`, `executed`, `verified`, `closed` (ISO 8601, from the injected clock) |

## Example (abridged checkpoint, after approval)

```json
{
  "thread_id": "acme:inc-3f9a1c2b7d4e",
  "tenant_id": "acme",
  "incident_type": "api_error_rate",
  "severity": "sev1",
  "affected_services": ["checkout-api"],
  "evidence": [
    {"id": "ev-001", "source": "query_metrics", "service": "checkout-api", "summary": "http_5xx_rate 18.4% (threshold 2%)"},
    {"id": "ev-004", "source": "get_recent_deployments", "service": "checkout-api", "summary": "v2.14.0 deployed 6 min before onset (previous v2.13.2)"}
  ],
  "hypotheses": [{"cause": "bad_deploy", "confidence": 0.86, "evidence_ids": ["ev-001", "ev-003", "ev-004"]}],
  "proposed_action": {"tool": "rollback_deployment", "args": {"service": "checkout-api", "to_version": "v2.13.2"}, "runbook_ref": "rb-api-5xx-after-deploy#remediation-rollback"},
  "policy_decision": {"decision": "require_approval", "risk_level": "high", "rule_ids": ["R-KNOWN-TOOL", "R-TENANT-SCOPE", "R-TARGET-SCOPE", "R-GROUNDING", "R-ONE-REMEDIATION", "R-FREEZE", "R-RBAC", "R-ARGS", "R-RISK-MATRIX", "R-APPROVAL", "R-COMPENSATION"]},
  "approval_status": "approved",
  "step_count": 12, "tool_call_count": 7, "retry_count": 1, "cost_usd": 0.0
}
```
