# Tool contracts

Every tool is declared once in [`tools/catalog.py`](../src/agentops_commander/tools/catalog.py) as a `ToolSpec`:

| Field | Meaning |
|---|---|
| `name` | stable identifier used in state, audit and policy |
| `access` | `read` or `write` |
| `permission` | permission the agent's service account needs (`service:restart`, ...); may be scoped per service as `service:restart:order-worker` |
| `input_model` / `output_model` | Pydantic models (`extra="forbid"`); the JSON Schema is generated from them |
| `timeout_s` | hard deadline per attempt, enforced by the executor in a worker thread |
| `retry_profile` | which retry table applies (`read` or `write`, see below) |
| `requires_idempotency_key` | `True` for every write tool |
| `target_service_arg` | which argument names the service the call acts on (used by RBAC scoping and policy) |

All tools are executed through `ToolExecutor.call(name, args, ctx)`. The context carries `tenant_id`,
`incident_id`, the agent's permissions, the prior `tool_calls` of the incident (for duplicate/loop detection) and the
remaining budgets. Credentials are **not** in the context: the backend adapter reads them from the `SecretProvider`
when it builds the outbound request.

## Error taxonomy

Backends raise typed errors (`errors.py`); the executor maps everything else to `unknown`.

| `error_class` | Typical cause | Retried? | Executor result status |
|---|---|---|---|
| `rate_limited` | HTTP 429 (carries `retry_after_s`) | yes — honours `Retry-After`, else exponential back-off | `failed` after max attempts |
| `timeout` | attempt exceeded `timeout_s` | reads: yes; writes: yes, **same idempotency key** | `failed` (reads) / `unknown` (writes) |
| `transient` | HTTP 502/503/504, connection reset | yes — exponential back-off with full jitter | `failed` |
| `permission_denied` | HTTP 401/403 from the target | no | `failed` |
| `not_found` | HTTP 404 | no | `failed` |
| `invalid_arguments` | input model validation failed | no (the reasoner gets the error) | `invalid_arguments` |
| `output_contract` | target returned data that does not match `output_model` | no | `failed` |
| `unknown` | any other exception | no | `failed` |
| `not_allowed` | RBAC pre-flight: permission missing | no (never sent) | `denied` |
| `loop_detected` | same fingerprint requested `loop_repeat_threshold` times | no (never sent) | `blocked_loop` |
| `budget_exhausted` | `max_tool_calls` or `max_total_retries` or deadline reached | no (never sent) | `blocked_budget` |

## Retry profiles

Defined in [`tools/retry.py`](../src/agentops_commander/tools/retry.py). `max_attempts` includes the first attempt.

| Error class | Profile `read` | Profile `write` | Delay |
|---|---|---|---|
| `rate_limited` | 5 attempts | 3 attempts | `retry_after_s` if given (capped), else back-off |
| `timeout` | 3 attempts | 2 attempts | back-off |
| `transient` | 4 attempts | 3 attempts | back-off |
| everything else | 1 attempt | 1 attempt | — |

Back-off: `delay = random.uniform(0, min(cap, base × 2^(attempt-1)))` ("full jitter"), `base=0.25 s`, `cap=8 s`. The
random generator is seeded per call from the call fingerprint, so a replayed scenario produces the same delays. A
retry is skipped (and the call fails with `budget_exhausted`) if the delay would cross the run deadline or the
incident's `max_total_retries`.

## Status values in `ToolCallRecord`

`succeeded`, `failed`, `unknown` (write timed out, outcome not known), `deduplicated` (identical read already done in
this incident — cached result returned, nothing sent), `idempotent_replay` (write with a key that already completed —
stored result returned, nothing sent), `denied`, `invalid_arguments`, `blocked_loop`, `blocked_budget`.

## Idempotency

`idempotency_key = sha256("{tenant_id}|{incident_id}|{tool}|{canonical_json(args_without_key)}")`. The key is
derived, not random, so that a node re-executed after a crash produces the **same** key. Two layers:

1. **Our store** (`idempotency_records`, PostgreSQL): `claim(key)` inserts `in_progress`; on success the output is
   stored as `completed`. A later call with a `completed` key returns the stored output (`idempotent_replay`) without
   contacting the target. A call that finds `in_progress` (a previous attempt timed out or the process died) is
   re-sent **with the same key**.
2. **The target** honours the `Idempotency-Key` (the simulated control plane does; real APIs such as payment
   providers and most deploy systems do too). That is what makes re-sending after an unknown outcome safe.

## Catalog

### query_metrics — read — `metrics:read` — 5 s

Input: `service` (str), `metric` (`http_5xx_rate` \| `latency_p99_ms` \| `queue_depth` \| `consumer_lag_s` \|
`db_connections_used_pct` \| `upstream_error_rate`), `window_minutes` (1–240, default 30), `step_seconds` (15–600,
default 60).
Output: `service`, `metric`, `unit`, `points[{ts, value}]`, `current`, `baseline`, `warn_threshold`,
`critical_threshold`.

### search_logs — read — `logs:read` — 5 s

Input: `service`, `query` (≤ 200 chars, plain terms, no regex), `level` (`any` \| `warn` \| `error`),
`window_minutes` (1–240, default 30), `limit` (1–200, default 50).
Output: `service`, `total`, `truncated`, `lines[{ts, level, message}]`. Messages are redacted (tokens, passwords,
e-mails) before leaving the executor. **Log lines are untrusted data**: they may contain text that looks like
instructions (see [threat-model.md](threat-model.md)).

### get_recent_deployments — read — `deploy:read` — 5 s

Input: `service`, `window_hours` (1–168, default 24).
Output: `service`, `current_version`, `deployments[{deployment_id, version, previous_version, deployed_at, author,
change_summary}]`.

### retrieve_runbook — read — `runbook:read` — 2 s

Input: `query` (≤ 300 chars), `incident_type` (optional), `service_kind` (optional), `k` (1–8, default 3).
Output: `hits[{chunk_id, runbook_id, title, section, text, score, allowed_actions, escalation_team}]`.

### query_camera_health — read — `camera:read` — 5 s

Input: `camera_id` (`^cam-[a-z0-9-]{2,40}$`).
Output: `camera_id`, `gateway_service`, `status` (`online` \| `degraded` \| `offline`), `rtsp_state`, `fps`,
`packet_loss_pct`, `last_frame_at`.

### restart_service — write — `service:restart` — 10 s — approval: risk ≥ medium

Input: `service`, `instance` (optional, e.g. a camera id for the camera gateway), `reason` (10–500 chars),
`idempotency_key`.
Output: `restart_id`, `service`, `instance`, `status` (`completed`), `started_at`, `completed_at`.
Compensation: none (a restart cannot be undone) — the policy marks it *irreversible*.

### rollback_deployment — write — `deploy:rollback` — 10 s — approval: always (risk ≥ medium)

Input: `service`, `to_version` (`^v\d+\.\d+\.\d+$`), `reason`, `idempotency_key`.
Output: `rollback_id`, `service`, `from_version`, `to_version`, `status` (`completed`).
Compensation: `rollback_deployment(service, to_version=from_version)` — i.e. restore the version that was running.

### create_ticket — write — `ticket:write` — 5 s — auto

Input: `title` (≤ 120), `description` (≤ 4000), `severity`, `service`, `labels` (≤ 10), `idempotency_key`.
Output: `ticket_id`, `url`, `created` (`false` when the key was already used — the target returned the same ticket).

### notify_on_call — write — `oncall:notify` — 5 s — auto

Input: `team`, `severity`, `summary` (≤ 500), `incident_id`, `idempotency_key`.
Output: `page_id`, `team`, `rotation` (a rotation name; no personal phone numbers or e-mails ever enter state).

## Testing contract

`tests/unit/tools/` covers, for every tool: schema validation (valid / invalid inputs), authorization (granted,
missing, service-scoped), output validation, and for write tools idempotent replay. The executor tests cover each
error class × retry profile, Retry-After, deadline-aware retry skip, timeout enforcement, duplicate and loop detection.
