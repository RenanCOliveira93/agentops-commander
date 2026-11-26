# Node catalog

Each node is a plain Python function `node(state, deps) -> dict` registered in
[`graph/builder.py`](../src/agentops_commander/graph/builder.py). It reads `IncidentState`, does one job, and returns a
partial update. Every node:

- adds `step_count: 1` (the budget guard counts node executions);
- is wrapped by `node_guard` (see [Unexpected errors](#unexpected-errors)), which turns an unexpected exception into
  `fatal_error` instead of crashing the run;
- never calls a tool implementation directly — only `deps.tools.call(...)` (the `ToolExecutor`);
- builds its prompt (if any) from state, inside the node.

Legend: **D** = deterministic, **P** = probabilistic (reasoner call), **T** = calls tools, **I** = may interrupt.

| # | Node | Kind | Reads | Writes | Next |
|---|---|---|---|---|---|
| 1 | `ingest_alert` | D | `alert`, `supplied_info` | `alert` (normalized), `missing_fields`, `status`, `timestamps.ingested` | `request_info` if fields missing, else `classify` |
| 2 | `request_info` | D, I | `missing_fields` | `supplied_info`, `status` | `ingest_alert` |
| 3 | `classify` | P + D | `alert` | `classification`, `incident_type`, `severity`, `affected_services`, `llm_usage`, `cost_usd` | `collect_metrics` (guarded) |
| 4 | `collect_metrics` | D, T | `incident_type`, `affected_services` | `telemetry_queries`, `tool_calls`, `tool_results`, `evidence`, severity refinement | `search_logs` (guarded) |
| 5 | `search_logs` | D, T | same | same | `investigate_dependencies` (guarded) |
| 6 | `investigate_dependencies` | D, T | `affected_services`, service catalog | deploys, dependency health, camera health evidence | `retrieve_runbook` (guarded) |
| 7 | `retrieve_runbook` | D | `incident_type`, services, evidence | `runbook_hits` | `analyze` (guarded) |
| 8 | `analyze` | P + D | evidence, runbook hits, hypotheses so far | `analysis`, `hypotheses`, `proposed_action`, `pending_follow_ups`, `investigation_round`, `analysis_fingerprints`, `timestamps.diagnosed` | `follow_up`, `policy_gate` or `escalate` |
| 9 | `follow_up` | D, T | `pending_follow_ups` | evidence (+ calls), clears `pending_follow_ups` | `analyze` (guarded) |
| 10 | `policy_gate` | D | `proposed_action`, catalog, runbook hits, permissions | `policy_decision`, `approval_status` | `execute_action`, `request_approval` or `escalate` |
| 11 | `request_approval` | D, T | `policy_decision`, evidence | `approval_request`, `approval_status=pending`, `status=awaiting_approval` | `await_approval` |
| 12 | `await_approval` | D, I | `approval_request` | `approval`, `approval_status` | `execute_action` or `escalate` |
| 13 | `execute_action` | D, T | `proposed_action`, `approval_status` | `execution_status`, `execution_result` | `verify` or `escalate` |
| 14 | `verify` | D, T | `proposed_action`, thresholds | `verification_result` | `report`, `compensate` or `escalate` |
| 15 | `compensate` | D, T | `policy_decision.compensation_plan` | `compensation` | `escalate` |
| 16 | `escalate` | D, T | everything | `escalation`, `escalation_reason` | `report` |
| 17 | `report` | D | everything | `report`, `outcome`, `status=closed`, `timestamps.closed` | END |

## 1. ingest_alert

Normalizes the alert (trims strings, lowercases service names, maps labels such as `labels.service` or
`labels.camera_id` to fields) and merges anything a human supplied in `supplied_info`. Required fields:
`title` and `service` (the service may be derived from labels or from a camera id via the service catalog). If a
required field is still missing, it writes `missing_fields` and the router sends the run to `request_info`.

The tenant comes from the authenticated principal (the runtime puts it in state), **not** from the alert body: an
alert cannot claim to belong to another tenant.

## 2. request_info

Calls `interrupt({"kind": "missing_info", "fields": [...]})`. The run pauses; the API exposes the question at
`GET /v1/incidents/{id}`. When a user posts the answer (`POST /v1/incidents/{id}/input`) the graph resumes, the
node validates the answer (only the requested fields, non-empty strings, service must exist in the tenant catalog)
and returns `supplied_info`. The edge goes back to `ingest_alert`, which re-normalizes with the new data.

## 3. classify

Two parts, deliberately separated:

- **Probabilistic**: the reasoner reads the alert text and returns `ClassificationOutput` — `incident_type`, the
  services it believes are affected, a confidence and a one-line summary. Output goes through `structured.py`
  (parse → validate → bounded re-generation).
- **Deterministic**: `severity` is computed by `policy.severity.compute_severity()` from the alert's numeric value
  vs the threshold table and the service tier in the catalog. Affected services are intersected with the tenant's
  service catalog: the reasoner cannot introduce a service that does not exist.

If the structured output is still invalid after the allowed re-generations, the node records an error and sets
`fatal_error` with class `structured_output_invalid`; the guard routes to `escalate`.

## 4–6. collect_metrics, search_logs, investigate_dependencies

The investigation plan is **deterministic**: a table in `graph/nodes/telemetry.py` maps each incident type to the
queries to run (`query_metrics` for error rate / latency / queue depth, `search_logs` with type-specific terms,
`get_recent_deployments` for every affected service and its direct dependencies, `query_camera_health` for camera
incidents). Each query is recorded in `telemetry_queries` with a reason, executed through the `ToolExecutor`, and
turned into compact `Evidence` (`ev-001`, `ev-002`, ...). A failed read becomes an `errors` entry and a
"`<tool> unavailable`" evidence item — the investigation continues with less evidence rather than stopping.

`collect_metrics` also refines severity: if the observed metric is much worse than what the alert reported, the
deterministic severity function is applied again with the observed value (it can only raise severity, never lower it).

## 7. retrieve_runbook

Builds a query from the incident type, the service kind and the top evidence terms, retrieves the top-k runbook
chunks (BM25 with metadata filters, `rag/retriever.py`) and stores them as `runbook_hits`, each with its runbook's
`allowed_actions` and escalation team. No LLM is involved.

## 8. analyze

The reasoner receives a prompt built from: alert summary, evidence list (ids + summaries), runbook chunks, previous
hypotheses and the list of read-only tools it may request. It returns `AnalysisOutput`:

- `hypotheses`: ranked causes, each citing `evidence_ids`;
- `need_more_evidence` + `follow_up_queries` (read-only tools only);
- `proposed_action` (tool, args, rationale, `runbook_ref`) or `null`;
- `escalate` + `escalation_reason` when the runbook says a human must handle it.

Deterministic checks on the output: cited evidence ids must exist (unknown ids are dropped and recorded as an error;
a hypothesis left with no evidence gets its confidence capped at 0.3); follow-ups must be read-only tools.
The node then computes `analysis_fingerprint` = hash(sorted hypotheses, evidence count). If the same fingerprint
already appears in `analysis_fingerprints` and the reasoner still wants more evidence, that is **no progress** — a
loop signal is recorded and `loop_detected` is set.

Router (`route_after_analyze`):

1. guard (fatal error, loop, budgets) → `escalate`;
2. `escalate=true` → `escalate` (reason `needs_human`);
3. `need_more_evidence` and `investigation_round < max_investigation_rounds` and follow-ups present → `follow_up`;
4. `proposed_action` present → `policy_gate`;
5. otherwise → `escalate` (reason `low_confidence`).

## 9. follow_up

Executes `pending_follow_ups` through the executor. The executor's duplicate detection applies: an identical
read call (same tool + canonical args) inside the same incident is **not executed again** — the cached result is
returned with status `deduplicated` and a loop signal. When the same fingerprint is requested
`loop_repeat_threshold` times, the executor raises `LoopDetected`, the node sets `loop_detected`, and the guard ends
the investigation.

## 10. policy_gate

Calls `PolicyEngine.evaluate()` (fully deterministic, [risk-matrix.md](risk-matrix.md)). Checks, in order:
tool is a known remediation tool → target service belongs to the tenant → target is in scope (affected service or a
direct dependency) → action is grounded in a retrieved runbook's `allowed_actions` → the agent's service account has
the permission → arguments validate → risk from the matrix → approval requirement → compensation plan.
Output: `allow`, `require_approval` or `deny` with reasons and rule ids. A denial is audited as
`policy.denied`.

## 11. request_approval

Builds the **approval card** (evidence that supports the top hypothesis, the action, impact: service tier and number
of dependents, risk level and reasons, compensation plan, expiry), computes `action_hash = sha256(canonical action)`,
upserts the approval record (`approvals` table, id derived from thread + action hash, so re-running the node does not
create a second request), audits `approval.requested` and notifies the on-call approver through `notify_on_call`
(idempotent). Sets `approval_status=pending`.

## 12. await_approval

Only `interrupt(approval_card)` and validation. On resume the node receives
`{"decision": "approve" | "reject", "approver": ..., "action_hash": ..., "reason": ...}` — the API has already
authenticated the approver; the node re-checks what the graph can check by itself:

- `action_hash` equals the hash of the current `proposed_action` (the approver approved *this* action);
- the approval has not expired (`now <= expires_at`), using the injected clock;
- the approver has the `approver` role for this tenant (recorded by the API in the resume payload, re-verified
  against the principal registry).

Result: `approved`, `rejected`, `expired` or `invalid`. Audited as `approval.decided`.

## 13. execute_action

Defensive re-check: executes only if `policy_decision.decision == "allow"`, or `require_approval` **and**
`approval_status == "approved"`. Otherwise it records a policy violation error and refuses (this is a second line of
defence against a mis-wired graph). The call goes through the executor with the deterministic idempotency key
`sha256(tenant | incident | tool | canonical args)`. Outcomes:

- success → `execution_status=succeeded`;
- timeout or transient error after retries → `unknown` (the side effect may have happened) → still goes to `verify`,
  which observes the real state;
- permission denied, invalid arguments, not found → `failed` → `escalate`.

## 14. verify

Waits the configured settle time (virtual clock), re-queries the metric that triggered the incident (and camera
health for cameras) and compares it with the recovery threshold from `config/policy.yaml`. Writes
`verification_result` with each check. Router: healthy → `report` (resolved); unhealthy and the action has a
compensation plan that has not run yet → `compensate`; otherwise → `escalate` (`verification_failed`).

## 15. compensate

Executes the compensation plan computed by the policy gate when the action was approved — for
`rollback_deployment(service, to_version=X)` the compensation is `rollback_deployment(service, to_version=<version
that was running before>)`. Compensation is pre-approved as part of the original approval card (the approver saw
it), uses its own idempotency key, and is audited as `compensation.executed`. Always continues to `escalate`
(`verification_failed`, with the compensation recorded).

## 16. escalate

Creates a ticket (`create_ticket`) and pages on-call (`notify_on_call`), both idempotent, with the reason, top
hypothesis, evidence ids and what was attempted. Escalation reasons:

| Reason | Set when |
|---|---|
| `needs_human` | the runbook says this cause is handled by a human team (DBA, vendor) |
| `low_confidence` | no action proposed and no further investigation possible |
| `policy_denied` | the policy gate denied the action |
| `approval_rejected` / `approval_expired` / `approval_invalid` | approval outcome |
| `permission_denied` | the target system refused the call (HTTP 403) |
| `execution_failed` | definite failure executing the action |
| `verification_failed` | the action ran but the service did not recover (compensation may have run) |
| `loop_detected` | duplicate-call or no-progress loop |
| `budget_exhausted` | steps, tool calls, deadline, retries or cost exceeded |
| `structured_output_invalid` | reasoner output invalid after the allowed re-generations |
| `unknown_error` | unexpected exception caught by `node_guard` |

If the ticket or the page cannot be delivered, the failure is recorded in `escalation.delivery_errors` and the run
still finishes; the report flags it so a human sees the gap.

## 17. report

Builds `IncidentReport` deterministically from state: outcome, severity, type, root cause (top hypothesis),
timeline (timestamps), actions and their results, approval, verification, compensation, escalation, counters
(steps, tool calls, retries, cost) and the audit chain head. Updates the `incidents` table and sets `status=closed`.

## Unexpected errors

`node_guard(name, fn)` in `graph/guards.py` wraps every node. It:

- lets LangGraph control-flow exceptions (`GraphInterrupt` / `GraphBubbleUp`) pass — they are how `interrupt()`
  works;
- lets `BaseException`s that are not `Exception` pass (e.g. `KeyboardInterrupt`, and the simulator's
  `SimulatedCrash`, which models the process dying) — so the checkpoint/resume path is real;
- converts any other exception into `fatal_error` (class, node, message — no stack locals) plus an `errors` entry.

Routers check `fatal_error` first and go to `escalate`. If the failing node *is* `escalate`, the guard's fallback
goes straight to `report`.
