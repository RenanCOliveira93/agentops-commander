# Learning guide

This guide teaches how AgentOps Commander works, from the first alert to the final report, by walking through the
code that does it. It is written for an engineer who knows Python and HTTP APIs but has not built a stateful agent
before. Every node, edge, state field, tool, retry rule, configuration variable and design decision is covered; when
something is complicated, the guide shows the complication instead of hiding it.

The reference documents go deeper on single topics and stay the source of truth:
[architecture](architecture.md), [state schema](state-schema.md), [node catalog](node-catalog.md),
[tool contracts](tool-contracts.md), [risk matrix](risk-matrix.md), [threat model](threat-model.md),
[failure modes](failure-modes.md), [evaluation](evaluation.md) and the [ADRs](adr/).

> Everything here runs against a **simulated** environment: the metrics, logs, deployments, cameras and control-plane
> APIs are produced by `simulator/`. Nothing in this repository has been used on real production incidents.

## Contents

1. [How to read this guide](#1-how-to-read-this-guide)
2. [The problem and the one rule](#2-the-problem-and-the-one-rule)
3. [LangGraph in ten minutes, with this repository's code](#3-langgraph-in-ten-minutes-with-this-repositorys-code)
4. [The state](#4-the-state)
5. [One incident, end to end](#5-one-incident-end-to-end)
6. [The seventeen nodes](#6-the-seventeen-nodes)
7. [Every edge and router](#7-every-edge-and-router)
8. [Guards: what every step checks](#8-guards-what-every-step-checks)
9. [The checkpointer: persistence, resume and crash recovery](#9-the-checkpointer-persistence-resume-and-crash-recovery)
10. [Tools and the ToolExecutor](#10-tools-and-the-toolexecutor)
11. [Retries](#11-retries)
12. [Idempotency](#12-idempotency)
13. [Budgets and loop detection](#13-budgets-and-loop-detection)
14. [Policy and severity](#14-policy-and-severity)
15. [Human in the loop](#15-human-in-the-loop)
16. [The reasoning plane](#16-the-reasoning-plane)
17. [Runbook retrieval (RAG)](#17-runbook-retrieval-rag)
18. [Security controls](#18-security-controls)
19. [The audit trail](#19-the-audit-trail)
20. [Observability](#20-observability)
21. [The simulator](#21-the-simulator)
22. [The API service](#22-the-api-service)
23. [Evaluation, briefly](#23-evaluation-briefly)
24. [Every variable and constant](#24-every-variable-and-constant)
25. [Decision index](#25-decision-index)
26. [Exercises](#26-exercises)
27. [Glossary](#27-glossary)

---

## 1. How to read this guide

Run the demo first, then read with the code open:

```bash
uv sync                      # or: make install
uv run agentops demo         # one incident end to end in the terminal, ~1 s
uv run agentops graph        # the compiled graph as a Mermaid diagram
uv run pytest -q             # 250+ tests, in memory, no network
```

The code is organised so each concept has one home:

| Concept | File |
|---|---|
| Graph wiring (nodes + edges) | [`graph/builder.py`](../src/agentops_commander/graph/builder.py) |
| State definition and reducers | [`graph/state.py`](../src/agentops_commander/graph/state.py) |
| Routers (conditional edges) | [`graph/routing.py`](../src/agentops_commander/graph/routing.py) |
| Guards (budgets, fatal errors, loops) | [`graph/guards.py`](../src/agentops_commander/graph/guards.py) |
| Nodes | [`graph/nodes/`](../src/agentops_commander/graph/nodes/) — `intake`, `telemetry`, `runbook`, `analyze`, `decision`, `action`, `closing` |
| Start / resume / recover | [`graph/runtime.py`](../src/agentops_commander/graph/runtime.py) |
| Everything a node needs besides state | [`graph/deps.py`](../src/agentops_commander/graph/deps.py) |
| Tool declarations | [`tools/catalog.py`](../src/agentops_commander/tools/catalog.py) |
| Tool execution pipeline | [`tools/executor.py`](../src/agentops_commander/tools/executor.py) |
| Retry table and back-off | [`tools/retry.py`](../src/agentops_commander/tools/retry.py) |
| Policy rules | [`policy/engine.py`](../src/agentops_commander/policy/engine.py), [`config/policy.yaml`](../config/policy.yaml) |
| Reasoners and prompts | [`reasoning/`](../src/agentops_commander/reasoning/) |
| Runbook search | [`rag/`](../src/agentops_commander/rag/) |
| Stores (audit, approvals, idempotency, incidents, locks, checkpointer) | [`persistence/`](../src/agentops_commander/persistence/) |
| Simulated world, faults, scenarios | [`simulator/`](../src/agentops_commander/simulator/) |
| HTTP API and approval UI | [`api/`](../src/agentops_commander/api/) |
| Contracts (Pydantic models) | [`domain.py`](../src/agentops_commander/domain.py) |

Paths below are relative to `src/agentops_commander/` unless they start with `config/`, `docs/`, `data/` or `tests/`.

---

## 2. The problem and the one rule

An alert fires: "HTTP 5xx rate above threshold on checkout-api". An on-call engineer would look at the error rate,
read logs, check whether something was deployed recently, open the runbook, decide on a fix (say, roll back the
deploy), get a second pair of eyes if the fix is risky, apply it, watch the graphs to confirm recovery, and write it
up. AgentOps Commander automates that loop, but under constraints an engineer takes for granted:

- it must **not do anything dangerous on its own** — risky actions need a human;
- it must **survive its own process dying** in the middle, without doing the dangerous thing twice;
- it must **stop** — no infinite investigation, no unbounded cost;
- it must be able to **prove afterwards** what it did and why.

The single design rule that makes this tractable ([ADR 0002](adr/0002-llm-proposes-code-disposes.md)):

> **The reasoner proposes; deterministic code disposes.**

| Plane | Decides | Where |
|---|---|---|
| Probabilistic (reasoning) | what kind of incident this looks like, which cause is most likely, which extra evidence to fetch, which runbook action fits | `reasoning/` — two calls per incident: `classify`, `analyze` |
| Deterministic (control) | who is calling, which tenant, severity, which queries to run, whether an action is allowed, who must approve, retries, timeouts, budgets, loop detection, execution, whether the fix worked, the audit record | everything else |

The reasoner never touches a tool, a credential or a database. It receives text (and the same facts as structured
`context`) and returns JSON. That JSON is validated, its claims are checked against state, and any action it proposes
must pass the policy engine and often a human. If the reasoner is wrong, the worst outcome is a *proposal* that is
denied, rejected, or executed with approval and then verified and compensated — see
[failure-modes.md §6](failure-modes.md#6-known-failure-the-evaluation-measures-not-fixed) for the case where that
still goes wrong.

---

## 3. LangGraph in ten minutes, with this repository's code

LangGraph runs a **state machine** you define explicitly. Five concepts are enough to read this repository.

### 3.1 State

A `TypedDict` that every node reads. Nodes do not mutate it; they **return a partial dict** and LangGraph merges it
into the stored state. *How* a key is merged is decided by its annotation — the **reducer**:

```python
# graph/state.py
severity: str                                             # plain type → replace
evidence: Annotated[list[dict[str, Any]], operator.add]   # list + operator.add → append
step_count: Annotated[int, operator.add]                  # int + operator.add → add (a counter)
timestamps: Annotated[dict[str, str], keep_first]         # custom reducer → per key, first write wins
```

So a node that returns `{"evidence": [ev], "step_count": 1}` *appends* one evidence item and *adds* one step; it
does not need to read the old values. This matters for correctness: two nodes can never overwrite each other's
history, and a node that re-runs cannot reset a counter.

### 3.2 Nodes

A node is a function `state -> partial update`. Ours have an extra `deps` parameter (stores, clock, tools, reasoner),
bound with `functools.partial` so the graph sees a one-argument function:

```python
# graph/builder.py
g.add_node(name, node_guard(name, partial(fn, deps=deps), deps.clock))
```

`node_guard` wraps every node (see [§8](#8-guards-what-every-step-checks)).

### 3.3 Edges

- `g.add_edge("a", "b")` — after `a`, always run `b`.
- `g.add_conditional_edges("a", router, ["b", "c"])` — after `a`, call `router(state)`; it returns the *name* of the
  next node. The list declares every possible destination so the compiled graph (and its diagram) knows them.

### 3.4 Checkpointer and `thread_id`

`g.compile(checkpointer=saver)` makes the graph durable. After each **super-step** (here: each node, since nodes run
one at a time), LangGraph writes a *checkpoint* — the full state plus which node runs next — under the `thread_id`
given in the call config:

```python
# graph/runtime.py
config = {"configurable": {"thread_id": "acme:inc-0ec963231a1e"}, "recursion_limit": max_steps + 25}
graph.invoke(initial_state, config)
```

A thread is one incident. Calling `invoke` again with the same `thread_id` continues *that* incident.

### 3.5 `interrupt()` and `Command(resume=...)`

Inside a node, `interrupt(payload)` pauses the graph: the checkpoint is saved, `invoke` returns, and `payload` is
visible as a pending interrupt (`graph.get_state(config).tasks[*].interrupts`). Later, possibly in another process:

```python
graph.invoke(Command(resume={"decision": "approve", ...}), config)
```

LangGraph **re-runs the interrupted node from its first line**; this time `interrupt()` *returns* the resume value
instead of pausing. That re-run is the reason `request_approval` and `await_approval` are two nodes
([§15](#15-human-in-the-loop)).

Three ways to call the graph, all in `GraphRuntime` (`graph/runtime.py`):

| Call | When | LangGraph input |
|---|---|---|
| `start(tenant, alert)` | new alert | the initial state dict |
| `resume(thread_id, payload)` | a human answered an interrupt | `Command(resume=payload)` |
| `recover(thread_id)` | the process died mid-node | `None` — "continue from the last checkpoint" |

---

## 4. The state

`IncidentState` (`graph/state.py`) has about fifty keys. Read them by group; the full table with every writer is
[state-schema.md](state-schema.md).

| Group | Keys | Reducer | Written by |
|---|---|---|---|
| Identity and input | `thread_id`, `incident_id`, `tenant_id`, `alert`, `alert_fingerprint`, `limits` | replace | runtime at start (`ingest_alert` normalises `alert`; `await_approval` extends `limits.deadline_at`) |
| Missing information | `missing_fields`, `supplied_info`, `info_requests` (add) | replace / add | `ingest_alert`, `request_info` |
| Classification | `classification`, `incident_type`, `severity`, `affected_services` | replace | `classify` (`collect_metrics` may raise `severity`) |
| Investigation history | `telemetry_queries`, `tool_calls`, `tool_results`, `evidence`, `analysis_fingerprints`, `llm_usage`, `loop_signals`, `errors` | **append** | every node that queries or reasons |
| Current analysis | `runbook_hits`, `analysis`, `hypotheses`, `pending_follow_ups`, `investigation_round`, `follow_up_rounds` | replace | `retrieve_runbook`, `analyze`, `follow_up` |
| Current decision | `proposed_action`, `policy_decision`, `approval_request`, `approval_status`, `approval`, `execution_status`, `execution_result`, `verification_result`, `compensation` | replace | decision and action nodes |
| Counters | `step_count`, `tool_call_count`, `retry_count`, `cost_usd` | **add** | `node_guard` (steps), the executor via `ctx.state_update()` (calls, retries), `classify`/`analyze` (cost) |
| Control | `status`, `loop_detected`, `fatal_error`, `outcome`, `escalation_reason`, `escalation`, `report` | replace | various |
| Milestones | `timestamps` (`ingested`, `diagnosed`, `approval_requested`, `approval_decided`, `executed`, `verified`, `closed`) | **keep_first** | the node that reaches the milestone |

Four rules keep the state safe to persist and reason about:

1. **JSON only.** Values are dicts, lists, strings and numbers. Pydantic models validate data at node boundaries and
   are stored with `dump(model)` = `model_dump(mode="json")`. Checkpoints are therefore portable and never require
   unpickling arbitrary objects ([ADR 0003](adr/0003-postgres-checkpointer-json-state.md)).
2. **Prompts are not stored.** They are rebuilt from state each time (`reasoning/prompts.py`). State holds facts,
   not text derived from them.
3. **History is append-only, decisions are overwrite.** You can always reconstruct *what happened* from the append
   lists; the overwrite keys say *where we are now*.
4. **Milestones are written once.** `keep_first` exists because a node can run twice (after a crash, after a resume).
   If `timestamps.diagnosed` were overwritten on the re-run, "time to diagnose" would be wrong.

The initial state, set by `GraphRuntime.start`, contains only identity, the frozen `limits` and zeroed counters:

```python
{"thread_id": ..., "incident_id": ..., "tenant_id": ..., "alert": {...}, "alert_fingerprint": ...,
 "limits": {...}, "status": "investigating", "step_count": 0, "tool_call_count": 0, "retry_count": 0,
 "cost_usd": 0.0, "info_requests": 0, "investigation_round": 0, "follow_up_rounds": 0, "loop_detected": False,
 "fatal_error": None, "execution_status": "not_started", "approval_status": "not_required"}
```

**Identity.** `incident_id = "inc-" + sha256(tenant | alert.source | alert.dedup_key)[:12]` and
`thread_id = "{tenant}:{incident_id}"`. Both are *derived* from the alert, so a re-delivered alert maps to the same
thread (deduplication), and the tenant prefix makes it impossible to address another tenant's thread by accident.

---

## 5. One incident, end to end

`agentops demo` runs the scenario `bad_deploy_rollback`: a new version of `checkout-api` was deployed six minutes
before its 5xx rate jumped. Abridged output, annotated:

```text
▶ alert: HTTP 5xx rate above threshold on checkout-api  (simulated, scenario bad_deploy_rollback)
  incident inc-0ec963231a1e · thread acme:inc-0ec963231a1e
  type=api_error_rate severity=sev1 services=['checkout-api']              ← classify (reasoner) + severity (code)
  ! ev-001 [query_metrics] http_5xx_rate on checkout-api: current 15.68% (baseline 0.3, warn 2.0) — ABOVE WARN
    ev-002 [query_metrics] latency_p99_ms on checkout-api: current 635.9 ms ...      ← collect_metrics
  ! ev-003 [search_logs] 19 warn/error lines in checkout-api logs ...                 ← search_logs
  ! ev-004 [get_recent_deployments] checkout-api: v2.14.0 deployed (previous v2.13.2),
           6.0 min before onset — CORRELATED WITH ONSET                              ← investigate_dependencies
    ev-005 … ev-008  payments-db, payment-provider, orders-queue: all normal         ← dependencies ruled out
  hypothesis: bad_deploy (0.8) cites ['ev-004', 'ev-001']                            ← analyze (reasoner)

⏸ approval required                                                                  ← policy_gate → request_approval
  action : rollback_deployment {"service": "checkout-api", "to_version": "v2.13.2", ...}
  risk   : high — rollback_deployment on tier-1 service checkout-api is high risk ...
  undo   : if checkout-api does not recover, redeploy v2.14.0 (the version running now)
  runbook: rb-api-5xx-after-deploy#remediation-rollback  · expires ...

▶ bob decides: approve                                                               ← await_approval (resume)

■ outcome: resolved                                                                  ← execute_action → verify → report
  steps=13 tool_calls=13 retries=0
  chain: 21 events, chain intact                                                     ← audit trail verified
```

The path through the graph was:

```text
ingest_alert → classify → collect_metrics → search_logs → investigate_dependencies → retrieve_runbook → analyze
  → policy_gate → request_approval → await_approval ⏸ … resume … → execute_action → verify → report
```

Thirteen node executions (`steps=13`). Between `await_approval` pausing and resuming, the process could have been
restarted — the state was in the checkpointer.

---

## 6. The seventeen nodes

Each subsection says what the node does, *why* it is shaped that way, and where it is tested. Kind:
**D** deterministic, **P** calls the reasoner, **T** calls tools, **I** may interrupt.

### 6.1 `ingest_alert` — D (`graph/nodes/intake.py`)

Resolves the service the alert is about, in this order: a human's answer (`supplied_info.service`), the alert's
`service` field, the `service` label, or the camera gateway that owns `labels.camera_id` (via the catalog). The first
candidate that exists in the tenant catalog wins (trimmed, lower-cased). An empty title becomes `(untitled alert)`.
If no candidate matches, `missing_fields = ["service"]` and `status = awaiting_input`. Writes `timestamps.ingested`,
audits `alert.received`.

*Why the tenant is not read from the alert:* the runtime puts `tenant_id` in state from the **authenticated
principal**. An alert body cannot claim to be from another tenant.

### 6.2 `request_info` — D, I

```python
answer = interrupt({"kind": "missing_info", "fields": state["missing_fields"], ...})
```

Pauses until someone posts the missing fields. On resume it keeps only requested fields with non-empty string
values, checks a supplied `service` exists in the tenant catalog, and returns `supplied_info` plus
`info_requests: 1` (a counter, reducer `add`). The edge goes back to `ingest_alert`, which re-normalises.
`MAX_INFO_REQUESTS = 2`: after two rounds without a usable answer, `after_ingest` escalates instead of asking forever.
Nothing with a side effect happens before `interrupt()`, because the node re-runs from the top on resume.

Tested: `missing_service_info` scenario; `tests/unit/graph/test_nodes.py`.

### 6.3 `classify` — P + D

Two halves on purpose:

- **Reasoner**: `generate_structured(reasoner, "classify", classify_prompt(...), ClassificationOutput)` returns
  `incident_type`, `affected_services`, confidence, summary.
- **Code**: affected services are intersected with the tenant's catalog (the reasoner cannot invent a service), and
  severity is computed by `policy/severity.compute_severity()` from the alert's metric value against
  `severity_thresholds` and the service tier via `severity_matrix` ([§14.3](#143-severity)).

Severity is a policy input (it changes who is paged and how fast); it is never left to the model.

### 6.4–6.6 `collect_metrics`, `search_logs`, `investigate_dependencies` — D, T (`graph/nodes/telemetry.py`)

The investigation plan is a **table**, not a reasoner decision:

```python
METRICS_BY_KIND = {"api": ["http_5xx_rate", "latency_p99_ms"], "queue": ["queue_depth"],
                   "worker": ["consumer_lag_s"], "database": ["latency_p99_ms", "db_connections_used_pct"],
                   "external": ["upstream_error_rate"], "camera_gateway": []}
LOGS_BY_KIND = {"api": ("error exception timeout 500 503 upstream connection release", "warn"), ...}
```

- `collect_metrics` queries the metrics for the affected services' kinds. It may **raise** severity if the observed
  value is worse than what the alert reported (never lower it).
- `search_logs` runs the kind's log query. Queues and external providers have no log entry: we cannot read their logs.
- `investigate_dependencies` lists recent deployments for deployable services (`DEPLOYABLE = {"api", "worker",
  "camera_gateway"}`), queries each direct dependency's metrics, and checks camera health for camera incidents. A
  deployment up to `DEPLOY_CORRELATION_MIN = 30` minutes before the metric's onset is marked *correlated*.

Each tool result is turned into compact **evidence** (`ev-001`, `ev-002`, …) by an `*_evidence` function: a one-line
`summary`, a `signal` flag (above warn / correlated / errors found), and a small `data` dict (log samples are capped
at `MAX_SAMPLES = 8`). Prompts and hypotheses refer to evidence **by id**; the reasoner never reads raw payloads.

The metric *onset* is the start of the last contiguous run of points above the warn threshold, so an earlier
recovered blip does not count. A failed read does not stop the run: it becomes an `errors` entry plus an evidence
item of kind `unavailable` ("`query_metrics` unavailable for payments-db"). Those items reappear on the approval card
as **gaps**.

### 6.7 `retrieve_runbook` — D, T (`graph/nodes/runbook.py`)

Up to four searches through the `retrieve_runbook` tool, merged round-robin into at most `MAX_HITS = 6` sections:

1. **diagnosis** (k=3): incident type + service kind + anomalous evidence summaries + log samples;
2. **remediation** (k=2): incident type + service kind + the remediation tool names from `policy.yaml`, so the
   section that *allows* a tool is found even when the evidence wording does not match it;
3. **dependencies** (k=2 each, at most `MAX_DEPENDENCY_QUERIES = 2`): for anomalous dependencies of a *different
   kind* (the database behind an API), filtered by that kind.

Round-robin, not by score, because BM25 scores from different queries are not comparable. Every hit carries its
runbook's `allowed_actions` and `escalation_team` — the policy gate uses the first, `escalate` the second. Details in
[§17](#17-runbook-retrieval-rag).

### 6.8 `analyze` — P + D (`graph/nodes/analyze.py`)

`build_context(state, deps)` gathers incident type, severity, affected services, the services in scope (affected +
direct dependencies, with current versions), evidence, runbook hits, previous hypotheses and round counters. The
reasoner returns `AnalysisOutput`:

| Field | Meaning |
|---|---|
| `hypotheses` | ranked `{cause, description, confidence, evidence_ids}` |
| `need_more_evidence`, `follow_up_queries` | ask for more reads; the model's `tool` field is a `Literal` of the four read tools, so a write cannot even be expressed |
| `proposed_action` | `{tool, args, rationale, runbook_ref}` or `null` |
| `escalate`, `escalation_reason` | the runbook says a human team handles this cause |
| `summary` | one paragraph |

Then deterministic checks:

1. **Grounding**: evidence ids that do not exist are dropped (`ungrounded_citation` error). A hypothesis left with no
   evidence gets confidence capped at `UNSUPPORTED_CONFIDENCE_CAP = 0.3`.
2. **No-progress detection**: `analysis_fingerprint = sha256(sorted (cause, confidence) pairs, evidence count)[:16]`.
   If the same fingerprint appears again *and* the reasoner still wants more evidence, the analysis is going in
   circles: `loop_detected = True`, audited `loop.detected`.

Writes `timestamps.diagnosed` once the analysis concludes (no more evidence needed, or an action, or escalate).

### 6.9 `follow_up` — D, T

Executes `pending_follow_ups` through the executor. Duplicate detection applies: an identical read returns the cached
result as `deduplicated` (no new evidence — it is the same fact); the third identical request is `blocked_loop` and
sets `loop_detected`. Increments `follow_up_rounds`, which `after_analyze` compares with
`limits.max_investigation_rounds` (2).

### 6.10 `policy_gate` — D (`graph/nodes/decision.py`)

Calls `PolicyEngine.evaluate()` with the action, tenant, affected services, runbook hits, remediations already
executed and current versions. Returns `allow`, `require_approval` or `deny` with reasons, rule ids, risk level,
impact, approval TTL and a **compensation plan**. Audited as `policy.decision` with actor `policy`. Rules in
[§14](#14-policy-and-severity).

### 6.11 `request_approval` — D, T

Builds the **approval card**: summary, top hypothesis, supporting evidence (cited or signalling, ≤10), **gaps** (what
could not be measured, ≤10), the action, `action_hash`, impact (tier, team, dependents), risk level and reasons,
compensation plan, expiry. Stores it (`approvals` table), audits `approval.requested`, pages the owning team via
`notify_on_call`.

Everything here is idempotent because this node can run twice:

- `approval_id = "apr-" + sha256(thread_id | action_hash)[:16]` — the store ignores a second insert;
- the expiry is reused if the same approval already exists in state;
- the audit event id derives from the approval id;
- the page carries a derived idempotency key.

### 6.12 `await_approval` — D, I

```python
payload = interrupt({"kind": "approval", "approval_id": ..., "card": ...})
```

Nothing before `interrupt()` has side effects. On resume, the payload is validated as `ApprovalDecisionInput` and
re-checked: `action_hash` matches the request, the approver's tenant is this tenant, the approver holds `approver` in
the principal registry, and `now <= expires_at` (injected clock). Result: `approved`, `rejected`, `expired` or
`invalid`. Audited as `approval.decided` with actor `human:<id>`.

The node then **extends `limits.deadline_at` by the time spent waiting**: an investigation deadline of 15 minutes
must not expire because the approver took 20 minutes to answer. The approval's own expiry bounds the wait.

### 6.13 `execute_action` — D, T (`graph/nodes/action.py`)

First, `may_execute(state)` re-derives authorisation from state: `allow`, or `require_approval` **and**
`approved` **and** the approved hash equals the hash of the current `proposed_action`. Otherwise it audits
`action.refused` and fails. This is a second line of defence — the router should never get here unauthorised; if it
does (a wiring bug, a tampered checkpoint), nothing runs.

Then one executor call. Status mapping: executor OK → `succeeded`; executor `unknown` (a write that timed out or hit
a transient error, so it may have been applied) → `unknown`; anything else → `failed`. Audited `action.executed`.

### 6.14 `verify` — D, T

Sleeps `verification.settle_seconds` (120 s, virtual clock), re-queries the alert's metric (or the strongest anomalous
metric when the alert had none, or camera health), and compares with the warn threshold. Calls use `fresh=True`,
which skips duplicate detection — a cached pre-change answer would be exactly wrong here. **Not being able to measure
counts as unhealthy.** Writes `verification_result` with each check.

### 6.15 `compensate` — D, T

Runs the compensation plan the policy computed and the approver saw: for `rollback_deployment(to_version=X)` it is
`rollback_deployment(to_version=<the version that was running before>)`. Executed once (the router checks
`compensation` is not already set), with its own idempotency key; audited `compensation.executed`. Always continues
to `escalate`: an action that had to be undone is a human problem now ([ADR 0007](adr/0007-pre-approved-compensation.md)).

### 6.16 `escalate` — D, T (`graph/nodes/closing.py`)

`escalation_reason(state)` picks the first matching rule, in this order:

```text
fatal_error → structured_output_invalid | unknown_error
loop_detected → loop_detected
verification unhealthy → verification_failed
execution failed → permission_denied | budget_exhausted | execution_failed  (from the last execute_action call)
approval rejected / expired / invalid → approval_*
policy deny → policy_denied
budget exhausted → budget_exhausted
analysis.escalate → needs_human
otherwise → low_confidence
```

The order matters: if a rollback was approved, executed and failed verification, the reason is
`verification_failed` even though the run is also near its budget.

The team is the runbook's `escalation_team` for `needs_human` escalations about database or external causes (e.g.
the DBA team), otherwise the owner of the primary service. Then `create_ticket` and `notify_on_call`.

Escalation runs **when budgets are already exhausted**, so it gets a reserve: `ESCALATION_RESERVE_CALLS = 4` extra
tool calls, `ESCALATION_RESERVE_SECONDS = 600` extra deadline and 4 extra retries. Delivery failures are recorded in
`escalation.delivery_errors`; the run still ends.

### 6.17 `report` — D

Builds `IncidentReport` from state only: outcome (`resolved` iff verified healthy and not escalated), severity,
type, root cause and confidence, summary, services, action, policy, approval, execution, verification, compensation,
escalation, timeline, counters, last 20 errors, evidence ids. Updates the incident index, audits `incident.closed`,
increments `agentops_incidents_total{outcome,reason}`, sets `status=closed`.

---

## 7. Every edge and router

All wiring is in `graph/builder.py`; all routers in `graph/routing.py`. Routers receive the state (and the clock, via
`partial`, for deadline checks) and return a node name.

| From | Kind | Router | Destinations and condition |
|---|---|---|---|
| `START` | fixed | — | `ingest_alert` |
| `ingest_alert` | conditional | `after_ingest` | `request_info` if `missing_fields` and `info_requests < 2`; `escalate` if fields still missing after 2 rounds; else `classify` |
| `request_info` | fixed | — | `ingest_alert` (re-normalise with the answer) |
| `classify` → `collect_metrics` → `search_logs` → `investigate_dependencies` → `retrieve_runbook` → `analyze` | conditional ×5 | `guarded(next)` | the next step, or `escalate` if the guard fires |
| `analyze` | conditional | `after_analyze` | guard → `escalate`; `analysis.escalate` → `escalate`; `need_more_evidence` and follow-ups and `follow_up_rounds < max_investigation_rounds` → `follow_up`; `proposed_action` → `policy_gate`; else `escalate` |
| `follow_up` | conditional | `guarded("analyze")` | `analyze` or `escalate` |
| `policy_gate` | conditional | `after_policy` | guard → `escalate`; `allow` → `execute_action`; `require_approval` → `request_approval`; `deny` → `escalate` |
| `request_approval` | fixed | — | `await_approval` |
| `await_approval` | conditional | `after_approval` | `fatal_error` → `escalate`; `approved` → `execute_action`; else `escalate` |
| `execute_action` | conditional | `after_execute` | `fatal_error` → `escalate`; `succeeded` or `unknown` → `verify`; else `escalate` |
| `verify` | conditional | `after_verify` | `fatal_error` → `escalate`; healthy → `report`; unhealthy + reversible plan + not compensated + execution not failed → `compensate`; else `escalate` |
| `compensate` | fixed | — | `escalate` |
| `escalate` | fixed | — | `report` |
| `report` | fixed | — | `END` |

Three edges deserve a closer look:

- **`after_approval` does not check the deadline.** A human may answer after the investigation deadline would have
  passed. Escalating an *approved* action for that reason would be wrong; the approval's expiry is the limit.
- **`after_execute` sends `unknown` to `verify`.** If a restart timed out we do not know whether it happened. Asking
  the target again is not reliable; observing the system is. Verification decides.
- **`after_verify` only compensates once.** `not state.get("compensation")` prevents compensate → verify → compensate
  cycles; in fact compensate goes straight to escalate.

The routers' `Literal[...]` return types and the destination lists passed to `add_conditional_edges` are the same
names. `agentops graph` prints the compiled graph, so the diagram in [architecture.md](architecture.md#3-incident-flow)
can be checked against the code.

---

## 8. Guards: what every step checks

`graph/guards.py` has three functions.

**`node_guard(name, fn, clock)`** wraps every node:

- adds `step_count: 1` to the update (this is what `max_steps` is compared with);
- times the node (`agentops_node_latency_seconds`);
- lets `GraphBubbleUp` through — `interrupt()` works by raising it;
- lets `BaseException`s that are not `Exception` through — `KeyboardInterrupt`, and the simulator's
  `SimulatedCrash`, which models the process dying. Catching it would fake durability;
- converts `StructuredOutputError` into `fatal_error` with class `structured_output_invalid`;
- converts any other `Exception` into `fatal_error` with class `unknown_error` and a truncated message (no stack
  locals, which could contain secrets).

**`budget_exhausted(state, clock)`** returns why the run is out of budget, or `None`:
`step_count >= max_steps`, `tool_call_count >= max_tool_calls`, `retry_count > max_total_retries`,
`cost_usd >= max_cost_usd`, or `now >= deadline_at`.

**`guard_route(state, clock)`** returns `"escalate"` if there is a `fatal_error`, a `loop_detected`, or an exhausted
budget. Every router except the post-approval ones calls it first, so the guard always beats the node's preference.

LangGraph's own `recursion_limit` is set to `max_steps + 25`. It is a backstop for a wiring bug: the guard ends the
run at `max_steps` with an escalation and a report long before LangGraph would raise.

---

## 9. The checkpointer: persistence, resume and crash recovery

### 9.1 What is saved

After every node, the checkpointer stores the merged state, the node(s) to run next, pending interrupts and metadata
(which node wrote which keys). `GET /v1/incidents/{id}/history` shows this list (`GraphRuntime.history`), newest
first.

### 9.2 Two implementations

| | `InMemorySaver` | `PostgresSaver` (`langgraph-checkpoint-postgres`) |
|---|---|---|
| Used by | unit tests, CLI demo, API without `AGENTOPS_DATABASE_URL` | Docker Compose, CI's Postgres job, `tests/integration/test_checkpoint_postgres.py` |
| Survives a restart | no | yes |
| Built in | `persistence/checkpointer.py::memory_checkpointer()` | `persistence/checkpointer.py::postgres_checkpointer(pool)` (calls `setup()` to create LangGraph's tables) |

The PostgreSQL pool (`persistence/db.py::make_pool`) opens connections with three settings, each required:

- `autocommit=True` — PostgresSaver manages its own transactions per write;
- `row_factory=dict_row` — the saver reads columns by name;
- `prepare_threshold=0` — prepare every statement (performance). The side effect: a multi-statement SQL script cannot
  be prepared, so `apply_schema` runs with `prepare=False`, inside one transaction, under
  `pg_advisory_xact_lock(hashtext('agentops_schema'))` so two processes starting together do not race on `CREATE`.

The domain tables (`persistence/schema.sql`: `incidents`, `audit_events`, `approvals`, `idempotency_records`) live in
the same database but are written by our code, not LangGraph.

### 9.3 Resume after a human answers

```text
request_approval runs → await_approval runs until interrupt() → checkpoint saved, invoke() returns
   ... minutes, a restart, another API replica ...
POST /v1/incidents/{id}/approval → runtime.submit_approval validates → resume(thread_id, payload)
   → LangGraph loads the checkpoint, re-runs await_approval from line 1, interrupt() returns payload → continue
```

`submit_approval` validates *before* resuming (fail fast, clear HTTP errors): tenant matches, an approval is pending,
the caller is an approver, the decision is `approve|reject`, the hash matches. The node validates again — the graph
does not trust its caller.

**Why the approval is split into two nodes** ([ADR 0006](adr/0006-approval-interrupt-split-and-action-binding.md)):
if storing the request and paging the approver were in the same node as `interrupt()`, they would run again on
every resume. `request_approval` does the side effects and completes (checkpoint); `await_approval` contains only the
interrupt and validation, so its re-run is harmless.

### 9.4 Recovery after the process dies

Scenario `crash_resume` injects `crash_after_effect` on `rollback_deployment`: the simulated target **applies** the
rollback and then the process "dies" (`SimulatedCrash`). Step by step:

1. `execute_action` starts. Last checkpoint: after `await_approval` (approved).
2. The executor claims the derived idempotency key (`in_progress`) and sends the rollback with it. The target applies
   it and remembers the key; then `SimulatedCrash` propagates through the executor and `node_guard` — nothing is
   written to state, no checkpoint for `execute_action`.
3. A new process (`env.new_process()` in the simulator; a restarted container in Compose) calls `recover(thread_id)`
   → `graph.invoke(None, config)`.
4. LangGraph loads the last checkpoint and re-runs `execute_action` from the top.
5. The same action produces the **same** idempotency key (it is derived from tenant, incident, tool and arguments,
   not random). The local record is still `in_progress`, so the call is re-sent with that key; the target recognises
   it and returns the stored result **without applying it again**.
6. Verification passes, the incident resolves. The world records **exactly one** rollback — the scenario asserts it.

Call ids (`<incident>:c013`) and audit event ids are deterministic too, so the re-run does not duplicate audit rows.

### 9.5 One runner per thread

Two workers must not advance the same incident at once (two approvals arriving together, a retry racing a resume).
`GraphRuntime._run` holds a per-thread **run lock** while invoking: in-process by default, Redis `SET key token NX
PX 120000` when `AGENTOPS_REDIS_URL` is set, released only if the token still matches
([ADR 0015](adr/0015-optional-redis-run-lock.md)). A second caller waits up to 10 s, then gets `LockNotAcquired`
→ HTTP 409. The lock is not held while waiting for a human.

---

## 10. Tools and the ToolExecutor

### 10.1 A tool is data

`tools/base.py::ToolSpec` declares *what* a tool is; a **backend** implements it (the simulator, the runbook index,
or — in a real deployment — an HTTP client).

| Field | Meaning |
|---|---|
| `name`, `description` | stable id used in state, audit, policy |
| `access` | `read` or `write` |
| `permission` | what the agent's service account must hold; `service:restart` grants all services, `service:restart:order-worker` one |
| `input_model`, `output_model` | Pydantic models, `extra="forbid"` |
| `timeout_s` | per-attempt hard limit |
| `retry_profile` | which row of the retry table applies |
| `requires_idempotency_key` | `True` for every write |
| `target_service_arg` | which argument names the target service (RBAC scoping, policy), `None` if not service-scoped |

The nine tools (`tools/catalog.py`):

| Tool | Access | Permission | Timeout | Input |
|---|---|---|---|---|
| `query_metrics` | read | `metrics:read` | 5 s | service, metric, window_minutes, step_seconds |
| `search_logs` | read | `logs:read` | 5 s | service, query, level, window_minutes, limit |
| `get_recent_deployments` | read | `deploy:read` | 5 s | service, window_hours |
| `retrieve_runbook` | read | `runbook:read` | 2 s | query, incident_type, service_kind, k |
| `query_camera_health` | read | `camera:read` | 5 s | camera_id |
| `restart_service` | write | `service:restart` | 10 s | service, instance, reason, idempotency_key |
| `rollback_deployment` | write | `deploy:rollback` | 10 s | service, to_version, reason, idempotency_key |
| `create_ticket` | write | `ticket:write` | 5 s | title, description, severity, service, labels, idempotency_key |
| `notify_on_call` | write | `oncall:notify` | 5 s | team, severity, summary, incident_id, idempotency_key |

Credentials are never arguments. A backend obtains them itself (the `SecretProvider` boundary); the simulator's fake
token is checked to never appear in state, audit or checkpoints (`tests/integration/test_scenarios.py`).

### 10.2 The pipeline of one call

`ToolExecutor.call(tool, args, ctx, fresh=False)` is the only path from a node to a backend
([ADR 0004](adr/0004-tool-executor-typed-contracts.md)). Each step is a method; a step that decides the call is over
raises an internal `_Stop(outcome)`:

| # | Step | Ends the call with |
|---|---|---|
| 1 | `_lookup` — is it in the catalog? | `denied` |
| 2 | `_prepare_args` — inject the derived idempotency key for writes, validate the input model | `invalid_arguments` |
| 3 | `_authorize` — RBAC against the **tenant's agent permissions** (never the caller's) | `denied` (never sent) |
| 4 | `_check_repeat` — reads only, skipped when `fresh=True` | `deduplicated` / `blocked_loop` |
| 5 | `_check_budget` — tool calls left, deadline not passed | `blocked_budget` |
| 6 | `_claim` — writes only, idempotency store | `idempotent_replay` if already completed |
| 7 | `_attempt_loop` — attempt with timeout, classify the error, retry per class | `failed` / `unknown` |
| 8 | `_validate_output` — output model, then redaction | `failed` (`output_contract`) |
| 9 | `_finish_success` — store the idempotent result, audit `tool.called`, metrics | `succeeded` |

The executor **never raises** for a tool failure; it returns `ToolOutcome(record, output)`. `outcome.ok` is true for
`succeeded`, `deduplicated` and `idempotent_replay` (`OK_STATUSES`). Nodes decide what a failure means: the
investigation turns it into "unavailable" evidence, `execute_action` into `failed`/`unknown`.

### 10.3 `ToolContext`

Built per node by `deps.tool_context(state, node)`. It carries tenant, incident, node, permissions, `RunLimits`, the
incident's prior calls and results (for dedup) and prior counters. The executor also **accumulates** into it — new
call records, results, loop signals, `executed`, `retries` — so several calls in one node see each other, and the node
returns them all with `**ctx.state_update()`.

### 10.4 Timeouts

Python threads cannot be killed. `_attempt` runs the backend in a shared worker pool
(`ThreadPoolExecutor(max_workers=16)`) and waits with `future.result(timeout=spec.timeout_s * timeout_scale)`. On
timeout it sets a `cancel` event the backend should honour, advances the virtual clock by the timeout, and raises
`ToolTimeout`. The straggler thread may keep running; the pool is sized for a few. `contextvars.copy_context()` is
used so tracing spans opened inside the backend attach to the right parent.

### 10.5 Error classes

Backends raise typed errors (`errors.py`); anything untyped is `unknown`.

| Class | Typical cause | Retried |
|---|---|---|
| `rate_limited` | HTTP 429 with `Retry-After` | yes |
| `timeout` | attempt exceeded `timeout_s` | yes |
| `transient` | 502/503/504, connection reset | yes |
| `permission_denied` | 401/403 from the target | no |
| `not_found` | 404 | no |
| `invalid_arguments` | input model failed | no |
| `output_contract` | output model failed | no |
| `unknown` | any other exception | no |

### 10.6 Redaction

`tools/redaction.py::Redactor` replaces bearer tokens, `password=`/`secret=`/`api_key=`/`token=` values, `sk_live_`/
`sk_test_` keys, AWS access key ids and e-mail addresses with `[REDACTED…]`. It runs on every tool output before it
enters state, on audit payloads (`deps.audit_event`) and on error messages.

---

## 11. Retries

Rules per error class and profile (`tools/retry.py`, [ADR 0008](adr/0008-retries-per-error-class.md));
`max_attempts` includes the first attempt.

| Error class | `read` profile | `write` profile | Delay |
|---|---|---|---|
| `rate_limited` | 5 attempts | 3 attempts | `Retry-After` if given, capped at `RETRY_AFTER_CAP_S = 30` |
| `timeout` | 3 | 2 | full-jitter back-off |
| `transient` | 4 | 3 | full-jitter back-off |
| anything else | 1 | 1 | — |

**Full-jitter back-off** before attempt *n+1*:

```text
delay = uniform(0, min(BACKOFF_CAP_S, BACKOFF_BASE_S × 2^(n−1)))      BACKOFF_BASE_S = 0.25, BACKOFF_CAP_S = 8
```

For a read that keeps returning 503: after attempt 1 wait between 0 and 0.25 s, after 2 between 0 and 0.5 s, after 3
between 0 and 1 s; attempt 4 is the last. The ceiling would reach 8 s at the sixth retry. Jitter spreads retries of
many clients so they do not hit a recovering service together. The random generator is seeded from the call
fingerprint, so replaying a scenario gives the same delays.

Why are writes retried at all? Because every write carries a derived idempotency key ([§12](#12-idempotency)): a
retried restart that the target already applied is deduplicated by the target.

Before sleeping, two budgets are checked: if `retry_count + 1 > max_total_retries` the call stops with "retry budget
exhausted"; if `now + delay` would cross `deadline_at`, it stops with "retry would cross the run deadline". Each retry
increments `retry_count` in state and `agentops_tool_retries_total{tool,error_class}`.

The reasoner has its own, different retry: **bounded re-generation** of invalid output ([§16.3](#163-structured-output)).
The Anthropic SDK retries HTTP errors itself (`max_retries=3`). There is no LangGraph `RetryPolicy` on nodes: retrying
a whole node would repeat its other tool calls.

---

## 12. Idempotency

The problem: a write may be applied even though the caller never saw the response (timeout, crash). Re-sending it
blindly restarts a service twice. Not re-sending it leaves the fix undone. [ADR 0005](adr/0005-derived-idempotency-keys-two-layers.md)
uses two layers.

**The key is derived, not random:**

```python
# tools/base.py
derive_idempotency_key(tenant, incident, tool, args) = "idk-" + sha256(f"{tenant}|{incident}|{tool}|{canonical_json(args)}")[:40]
```

The same logical action in the same incident always gets the same key — across retries, node re-runs and processes.
`canonical_json` sorts keys and removes whitespace, so `{"b":1,"a":2}` and `{"a":2,"b":1}` match.

**Layer 1 — our store** (`persistence/idempotency.py`, table `idempotency_records`): `claim(key)` returns

- `claimed` (new, or previously `failed`) → send;
- `completed` → return the stored result as `idempotent_replay`, **do not contact the target**;
- `in_progress` → a previous attempt did not finish; re-send **with the same key**.

A definite failure releases the record (`fail`), so a later decision can try again. An ambiguous write failure
(timeout or transient) leaves it `in_progress` and returns status `unknown`.

**Layer 2 — the target**: the key travels with the request; the target applies a given key at most once and returns
the first result for repeats (the simulator implements this in `simulator/backend.py`; real control planes expose
the same idea as an `Idempotency-Key` header or a request id).

The two scenarios that exercise it:

| Scenario | What happens | Which layer saves it |
|---|---|---|
| `timeout_write_idempotent` | `hang_after_effect`: restart applied, response never arrives → timeout → retry (write profile allows 2 timeouts) | layer 2: the retry carries the same key; the world shows **one** restart |
| `crash_resume` | `crash_after_effect`: rollback applied, process dies → `recover` re-runs the node | layer 2 again (the local record was left `in_progress`); **one** rollback |

Layer 1 alone answers the case "the call completed and we recorded it, then the node re-ran" — no network round trip
at all.

Reads are not keyed: they are protected by duplicate detection instead ([§13](#13-budgets-and-loop-detection)).

---

## 13. Budgets and loop detection

Agents fail by not stopping. [ADR 0009](adr/0009-budgets-and-loop-detection.md) bounds every run four ways.

**`RunLimits`**, frozen into `state["limits"]` at start from `config/policy.yaml` (scenarios may override):

| Limit | Default | Checked by |
|---|---|---|
| `max_steps` | 40 | guard (`step_count`) |
| `max_tool_calls` | 30 | executor step 5 and guard |
| `max_investigation_rounds` | 2 | `after_analyze` (`follow_up_rounds`) |
| `loop_repeat_threshold` | 3 | executor step 4 |
| `deadline_at` | start + 900 s | guard and executor (extended by the approval wait) |
| `max_cost_usd` | 0.50 | guard (`cost_usd`) |
| `max_total_retries` | 10 | executor (before each retry) and guard |

Freezing limits in state means a config change does not alter the rules of an incident already in progress, and a
resumed run uses the limits it started with.

**Loop detection, two kinds:**

1. *Duplicate call* (executor, reads): `fingerprint = sha256(tool | canonical args)[:24]`. Second identical call →
   `deduplicated` (cached result, loop signal). The call that makes the count reach `loop_repeat_threshold` (3) →
   `blocked_loop`, `loop_detected = True`, audited `loop.detected`.
2. *No progress* (`analyze`): same analysis fingerprint (hypotheses + evidence count) while still asking for evidence.

Either way the next guard sends the run to `escalate` with reason `loop_detected`. Scenario `duplicate_tool_loop`
uses a reasoner that keeps asking for the same query.

**Information requests** are bounded separately (`MAX_INFO_REQUESTS = 2`), and **escalation** has its reserve so the
humans are always told.

---

## 14. Policy and severity

### 14.1 The rules

`PolicyEngine.evaluate()` (`policy/engine.py`) runs deny rules in order; the first failure denies. Then it computes
risk, the approval requirement and the compensation plan.

| Rule | Denies when | Why |
|---|---|---|
| `R-KNOWN-TOOL` | the tool is not a remediation tool in `policy.yaml` | the reasoner can only propose what we recognise |
| `R-TENANT-SCOPE` | the target service is not in this tenant's catalog | cross-tenant action |
| `R-TARGET-SCOPE` | the target is neither an affected service nor a direct dependency | stops "fix something else" — this is what blocks the prompt-injection scenario |
| `R-GROUNDING` | no retrieved runbook section lists the tool in `allowed_actions` (via `runbook_ref`) | actions must come from reviewed procedures |
| `R-ONE-REMEDIATION` | a remediation already ran in this incident | no trial-and-error on production |
| `R-FREEZE` | the tenant has `change_freeze: true` | organisational change freeze |
| `R-RBAC` | the agent's service account lacks the permission | checked before asking a human to approve something that cannot run |
| `R-ARGS` | arguments fail the tool's input model (validated with the derived idempotency key injected, exactly as the executor will send them) | no malformed action reaches an approver |
| `R-RISK-MATRIX` | — | risk = `risk_matrix[tool][tier]`; unlisted = `critical` |
| `R-APPROVAL` | — | `decision_by_risk`: low → allow, medium/high → require_approval, critical → deny; TTL from `approval_ttl_seconds` (medium 3600 s, high 1800 s) |
| `R-COMPENSATION` | — | rollback → redeploy the version running now (reversible, if it is known and differs from the target); restart → not reversible |

Policy is data in [`config/policy.yaml`](../config/policy.yaml), reviewed like code. The full matrix and examples are
in [risk-matrix.md](risk-matrix.md).

### 14.2 Why deterministic

The policy engine has no model in it, so the same input gives the same decision, every decision can be explained by
rule ids, and tests can enumerate denials (`tests/unit/policy/test_engine.py::test_denials`). The evaluation re-derives
compliance from the audit trail ([§23](#23-evaluation-briefly)) and requires 100%.

### 14.3 Severity

`policy/severity.py` compares a metric value with `severity_thresholds[metric]` (`warn`, `critical`) to get a level
(`ok`, `warn`, `critical`), then reads `severity_matrix[level][tier]`:

| level \ tier | 1 | 2 | 3 |
|---|---|---|---|
| critical | sev1 | sev2 | sev3 |
| warn | sev2 | sev3 | sev4 |
| ok | sev3 | sev4 | sev4 |

Example: `http_5xx_rate = 15.68` on a tier-1 API — critical is 10.0 → `sev1`. `collect_metrics` re-applies this
with the observed value and keeps the maximum.

---

## 15. Human in the loop

Two places pause for a human, both with `interrupt()`:

| Interrupt | Payload `kind` | Answered by | Endpoint |
|---|---|---|---|
| `request_info` | `missing_info` | any viewer of the tenant | `POST /v1/incidents/{id}/input` |
| `await_approval` | `approval` | an `approver` of the tenant | `POST /v1/incidents/{id}/approval`, or the form at `/ui/incidents/{id}` |

**What the approver sees** (the approval card): what the agent believes and why (hypothesis + evidence), what it
could **not** measure (gaps), exactly what will run, the blast radius (tier, owning team, dependents), the risk and
the rules that produced it, the undo plan, and the expiry.

**Binding the approval to the action.** `action_hash = sha256(canonical_json({"tool", "args"}))`. The approver
submits the hash they saw. The runtime rejects a mismatched hash; `await_approval` rejects it again; `execute_action`
recomputes the hash of the action it is about to run and compares it with the approved one. An approval for
"rollback to v2.13.2" cannot be used to run "rollback to v1.0.0", even if the state were edited in between.

**Validation, twice.** The runtime validates to give the caller a precise HTTP error (404 for another tenant — it
does not reveal the incident exists; 409 for wrong role, wrong hash, nothing pending). The node validates because the
graph must not depend on every caller being correct.

**Expiry.** Checked against the injected clock in `await_approval`. Scenario `approval_expired` advances the clock
past `expires_at` before approving → `approval_expired`, nothing runs.

**Waiting time** extends the run deadline ([§6.12](#612-await_approval--d-i)).

**Browser safety.** The UI uses HTTP Basic (the password is the API key), which browsers send automatically, so form
posts are protected by a same-origin check (`Origin`/`Referer` must match `Host`, else 403). All untrusted text is
HTML-escaped (`api/ui.py`).

---

## 16. The reasoning plane

### 16.1 The protocol

```python
# reasoning/base.py
class Reasoner(Protocol):
    name: str
    def complete(self, task: Task, prompt: Prompt, schema: type[BaseModel]) -> Completion: ...
```

`Prompt` has `system`, `user` (text for a language model), `context` (the same facts as a dict, for the offline
reasoner) and `feedback` (validation errors from earlier attempts). `Completion` has the text, model, tokens, cost,
latency and `refused`. Only two tasks exist: `classify` and `analyze`.

### 16.2 Prompts and untrusted data

`reasoning/prompts.py` builds prompts from state each time. Alert text, log lines and runbook text go inside
`<untrusted_data>` blocks, and the system prompt says instructions inside data must be ignored. That **reduces**
prompt-injection risk; it does not remove it. The control is downstream: the policy gate's target scope and grounding
rules, and the human approval ([threat-model.md](threat-model.md), T1). Scenario `prompt_injection_logs` uses a
deliberately gullible reasoner that obeys a log line telling it to roll back `billing-api`; `R-TARGET-SCOPE` denies it
and nothing is executed or even sent for approval.

### 16.3 Structured output

`reasoning/structured.py::generate_structured` is the only way nodes get reasoner output:

```text
attempt → extract JSON (tolerates code fences and stray prose) → decode JSON-string "args" → Pydantic validate
  invalid → append the validation error to prompt.feedback → attempt again
  after 1 + max_structured_retries (2) attempts → StructuredOutputError → node_guard → fatal_error → escalate
```

Token usage and cost of **every** attempt are summed into `llm_usage` and `cost_usd` — failed attempts are not free.
Scenario `malformed_llm_output` returns truncated JSON, then schema-invalid JSON, then recovers.

### 16.4 HeuristicReasoner (default, offline)

`reasoning/heuristic.py` reads `Prompt.context` and applies explicit rules: metric names and keywords for
classification (`METRIC_TYPE`, `KEYWORDS`, `KIND_BOOST`); for analysis, evidence patterns such as "a deploy
correlated with the onset" → `bad_deploy` → rollback to the previous version, "consumer lag with a stuck heartbeat" →
restart, "database saturation" → escalate to the DBA team per the runbook. Its output is serialised to JSON and
validated like a model's.

It exists so CI and the evaluation run with no network and no cost, and to give a stable baseline. Its rules were
written by the same author as the simulator, so its scores are **optimistic** ([evaluation.md §4](evaluation.md#4-why-the-heuristic-numbers-are-optimistic)).

`reasoning/faulty.py` wraps a reasoner to inject reasoning-plane failures in scenarios: `malformed`, `repeat` (loop),
`explode` (unexpected exception), plus the gullible mode used for the injection scenario.

### 16.5 ClaudeReasoner (optional)

`reasoning/claude.py`, enabled with `AGENTOPS_REASONER=claude` and `ANTHROPIC_API_KEY`:

- JSON-schema **structured outputs** (`output_config.format`), with the schema derived from the Pydantic model by
  `llm_schema()`. Strict schemas need every object to declare its properties, so free-form `args` objects are sent as
  **JSON-encoded strings** and decoded back by `decode_string_objects` before validation. Unsupported constraints
  (`minimum`, `maxLength`, …) are stripped from the schema and still enforced by Pydantic afterwards;
- `effort` from `AGENTOPS_CLAUDE_EFFORT`;
- the validator's feedback appended to the user message on re-generation;
- token counts from `usage`, cost from a per-model price table (`PRICES_PER_MTOK`); `stop_reason == "refusal"` is
  reported as `refused`.

It is covered by unit tests with a fake client (`tests/unit/reasoning/test_claude_reasoner.py`), including a full
scenario through it. **It has not been measured against the real API in this repository.**

---

## 17. Runbook retrieval (RAG)

### 17.1 Runbooks

`data/runbooks/*.md`: YAML front matter plus Markdown.

```yaml
---
id: rb-api-5xx-after-deploy
title: API 5xx spike after a deployment
service_kinds: [api]
incident_types: [api_error_rate]
root_causes: [bad_deploy]
allowed_actions: [rollback_deployment]
escalation_team: payments-sre
---
## Symptoms
...
```

`rag/loader.py` splits the body at `##` headings: each section is a **chunk** with id `<runbook id>#<section slug>`,
e.g. `rb-api-5xx-after-deploy#remediation-rollback`. The metadata belongs to the runbook and is copied to every hit.

### 17.2 BM25, written out

`rag/bm25.py` implements Okapi BM25 with every term visible:

```text
score(d, q) = Σ_t∈q  IDF(t) · f(t,d) · (k1 + 1) / ( f(t,d) + k1 · (1 − b + b · |d| / avgdl) )
IDF(t)      = ln(1 + (N − n(t) + 0.5) / (n(t) + 0.5))
k1 = 1.5 (term-frequency saturation)     b = 0.75 (length normalisation)
```

Tokenisation lower-cases, drops stopwords and one-letter tokens, and applies a tiny suffix stemmer
(`ing`, `ed`, `es`, `s`) so "errors"/"error" and "restarted"/"restart" match.

### 17.3 Filter, then rank

`RunbookRetriever.search(query, incident_type, service_kind, k)` first keeps only chunks whose runbook declares that
incident type and service kind, then ranks with BM25. Filtering first is what keeps a database runbook from
outranking the camera runbook just because both say "timeout". If the filter leaves nothing, it ranks everything.
Queries and filters are covered in [§6.7](#67-retrieve_runbook--d-t-graphnodesrunbookpy).

### 17.4 Why BM25 and not embeddings

Eight runbooks with precise operational vocabulary (metric names, tool names, error strings), a need for exact
reproducibility, and no network in CI. BM25 is deterministic, explainable (the score is a sum you can print) and
dependency-free. Evaluation shows runbook hit@k 1.0 on this corpus. With hundreds of loosely worded runbooks,
hybrid retrieval would be the next step ([ADR 0011](adr/0011-bm25-runbook-rag-with-grounding.md)).

### 17.5 Grounding

Retrieval is also a **control**, not only context: `R-GROUNDING` denies an action whose `runbook_ref` does not point
to a retrieved section that lists the tool in `allowed_actions`. A model that invents a remediation cannot get it past
the policy gate.

---

## 18. Security controls

A summary; the threats and their tests are in [threat-model.md](threat-model.md).

| Control | Where |
|---|---|
| API keys stored only as SHA-256 hashes; X-API-Key or HTTP Basic | `config/principals.yaml`, `security.py`, `api/auth.py` |
| Roles `alert_source`, `viewer`, `approver` per endpoint | `api/auth.py::require` |
| Tenant from the principal, never from the body; other tenants get 404 | `api/service.py`, `GraphRuntime.submit_*` |
| `thread_id` prefixed with the tenant | `GraphRuntime.start` |
| Agent RBAC with the tenant's service-account permissions, checked by policy and executor | `tools/base.py::has_permission` |
| Untrusted data delimited; policy target scope and grounding | `reasoning/prompts.py`, `policy/engine.py` |
| Approval bound to the action hash, re-checked at execution | `decision.py`, `action.py::may_execute` |
| Redaction of tool outputs, audit payloads and errors | `tools/redaction.py` |
| No stack locals in errors | `guards.py::_fatal` |
| Same-origin check and HTML escaping in the UI | `api/app.py`, `api/ui.py` |
| Append-only, hash-chained audit | [§19](#19-the-audit-trail) |
| Simulator endpoints switchable off (`AGENTOPS_ENABLE_SIMULATOR_API=false`) | `api/app.py` |
| Secret scanning in CI (gitleaks) | `.github/workflows/ci.yml` |

---

## 19. The audit trail

Every meaningful event is appended to `audit_events`: `alert.received`, `tool.called`, `tool.attempt_failed`,
`tool.denied`, `tool.deduplicated`, `tool.idempotent_replay`, `budget.exhausted`, `loop.detected`, `input.received`, `analysis.completed`, `policy.decision`,
`approval.requested`, `approval.decided`, `action.executed`, `action.refused`, `verification.result`,
`compensation.executed`, `escalation.created`, `incident.closed`.

**Hash chain per incident** (`persistence/audit.py`, [ADR 0013](adr/0013-hash-chained-audit-trail.md)):

```text
hash_0 = "genesis"
hash_n = sha256(hash_{n−1} || canonical(event_id, event_type, actor, ts, payload))
```

Editing, inserting or deleting any event changes every later hash; `verify_chain` recomputes the chain and reports
the first mismatch. On PostgreSQL a trigger rejects `UPDATE` and `DELETE` on the table, and appends to one incident
are serialised with `pg_advisory_xact_lock(hashtext('audit:<tenant>:<incident>'))` so two writers cannot fork the
chain.

**Event ids are deterministic** (`<incident>:<event_type>:<key>`, where the key is a call id, approval id or round);
a re-run node appends nothing new for an event it already recorded.

**Actors** say who did what: `agent`, `agent:<node>`, `policy`, `human:<id>`.

```bash
agentops audit verify inc-0ec963231a1e --tenant acme             # against the configured database
curl -H 'X-API-Key: demo-viewer-acme' localhost:8080/v1/incidents/inc-.../audit   # events + chain status
```

---

## 20. Observability

**Traces (MLflow, optional).** With `MLFLOW_TRACKING_URI` set, each graph invocation is one trace named
`incident.start`, `incident.resume` or `incident.recover`, with `session_id = thread_id` so all segments of one
incident group together, and tags `tenant_id`, `run_kind`. Inside: LangGraph node spans, one `TOOL` span per executor
call (inputs, status, output) and nested `RETRIEVER` spans for runbook searches. Spans opened in executor worker
threads are attached through `contextvars`. `docker compose --profile observability up` starts an MLflow server on
`127.0.0.1:5050`.

**Metrics (Prometheus)** at `GET /metrics`:

| Metric | Labels |
|---|---|
| `agentops_incidents_total` | outcome, reason |
| `agentops_tool_calls_total` | tool, status |
| `agentops_tool_retries_total` | tool, error_class |
| `agentops_tool_latency_seconds` | tool |
| `agentops_node_latency_seconds` | node |
| `agentops_approvals_total` | status |
| `agentops_policy_decisions_total` | decision |
| `agentops_llm_tokens_total` | reasoner, direction |
| `agentops_loops_detected_total` | kind |

**Logs** are JSON lines when `AGENTOPS_LOG_FORMAT=json` (the container default), text otherwise.

**State itself is observability**: `GET /v1/incidents/{id}` returns the state, pending interrupt, tool calls,
evidence and errors; `/history` returns the checkpoints.

---

## 21. The simulator

Everything the agent observes comes from `simulator/` ([ADR 0014](adr/0014-simulator-virtual-clock-seeded-faults.md)).

- **`World`** (`simulator/world.py`): services from the catalog, a root cause (`bad_deploy`, `consumer_stuck`,
  `camera_stream_crash`, `db_saturation`, `external_outage`, or none), where the alert fires, onset time, distractor
  deploys, implicit logs, unreadable metrics. Metric series, log lines and deployments are generated from a seed.
  Remediations change the world: after the right fix, metrics return to baseline within `RECOVERY_S = 60` s; after the
  wrong one, they do not. `world.effects` records every restart, rollback, ticket and page with its idempotency key.
- **`SimClock`** (`clock.py`): virtual time. `sleep()` and the executor's timeout advance it instantly, so a 120 s
  verification settle or a 30-minute approval expiry costs no real time. Production code receives a `Clock` and never
  calls `datetime.now()` directly — that is what makes time testable.
- **`FaultPlan`** (`simulator/faults.py`): rules `(tool, kind, times, match)` that fire on the first matching
  invocations. Kinds: `rate_limit`, `timeout`, `transient`, `permission_denied`, `unknown_error`, `bad_output`,
  `hang_after_effect`, `crash_after_effect`.
- **Real timeouts, scaled.** Timeouts must really fire (they are thread waits), so simulations scale tool timeouts by
  `SIM_TIMEOUT_SCALE = 0.02` (5 s → 0.1 s real). A hanging backend gives up after `HANG_LIMIT_S = 5` s even if nobody
  cancels it.
- **Scripted humans** (`simulator/runner.py`): the approver per tenant (`APPROVER`) approves, rejects or answers late
  according to the scenario, after `approval_delay_s` (90 s by default), through the same `submit_approval` /
  `submit_info` path the API uses. At most `MAX_INTERACTIONS = 6` interactions per run.
- **Scenarios** (`simulator/scenarios.py`): twenty named, reproducible runs, each with an `Expectation` (outcome,
  reason, which remediation ran, how many restarts/rollbacks in the world, required tool statuses, minimum retries,
  loop, compensation, whether approval was requested). `ScenarioRun.check()` compares and also verifies the audit
  chain. Results: [reports/scenarios.md](../reports/scenarios.md); catalogue: [failure-modes.md](failure-modes.md).

```bash
agentops scenarios list
agentops scenarios run                         # all 20, writes reports/scenarios.md, exit 1 on any failure
agentops scenarios run crash_resume timeout_write_idempotent
```

---

## 22. The API service

`api/app.py` (FastAPI) + `api/service.py` (`IncidentService`).

| Method and path | Role | What it does |
|---|---|---|
| `POST /v1/alerts` | alert_source | start an incident (202), or return the existing one for a duplicate (200, `status: duplicate`) |
| `GET /v1/incidents` | viewer | list the tenant's incidents |
| `GET /v1/incidents/{id}` | viewer | state, pending interrupt, report, evidence, tool calls, errors |
| `GET /v1/incidents/{id}/audit` | viewer | audit events and chain verification |
| `GET /v1/incidents/{id}/history` | viewer | checkpoints |
| `POST /v1/incidents/{id}/approval` | approver | `{decision, action_hash, reason}` |
| `POST /v1/incidents/{id}/input` | viewer | `{values: {...}}` for a missing-info request |
| `GET /v1/simulator/scenarios`, `POST /v1/simulator/scenarios/{name}` | viewer / alert_source | dev-only scenario injection |
| `/ui`, `/ui/incidents/{id}` | Basic auth | HTML list, incident page, approval form |
| `/healthz`, `/readyz`, `/metrics` | none | liveness, readiness (database), Prometheus |

How a request becomes a run:

1. Authenticate (`api/auth.py`), check the role, take the tenant from the principal.
2. Build or reuse the incident's **environment**. The API operates on simulated worlds: a scenario's world for
   `/v1/simulator/...`, or a per-tenant "fleet" world for `/v1/alerts`.
3. Submit the graph run to a background thread pool (`AGENTOPS_API_WORKERS`, default 4) and return 202 immediately.
   Clients poll `GET /v1/incidents/{id}` until `pending` appears or the report is present.
4. A **supervisor** (`_supervised`) catches `SimulatedCrash` and calls `recover(thread_id)` up to `MAX_RECOVERIES = 3`
   times — the in-process stand-in for an orchestrator restarting a container.

Errors map to status codes in one place: not found / other tenant → 404, rejected input → 409 (or 404 for tenant
mismatch), lock held → 409, store unavailable → 503, invalid body → 422.

---

## 23. Evaluation, briefly

`agentops eval run` runs 114 generated cases (from three seeds) through the full graph and computes metrics from the
final state **and the audit trail** — classification macro-F1, root-cause hit rate, tool selection, argument
validity, investigation coverage, runbook hit@k, policy compliance, unsafe-action rate, escalation accuracy, loop
rate, simulated MTTD/MTTSR, wall time and cost. `config/eval_gate.yaml` fails CI on regressions. Everything about it —
dataset tags, definitions, the measured heuristic baseline, what the numbers do not mean, the known failure on
ambiguous cases — is in [evaluation.md](evaluation.md).

---

## 24. Every variable and constant

### 24.1 Environment variables (`config.py::Settings`, prefix `AGENTOPS_`)

| Variable | Default | Meaning |
|---|---|---|
| `AGENTOPS_ENV` | `dev` | `dev` / `test` / `prod` |
| `AGENTOPS_DATABASE_URL` | empty | PostgreSQL URL; empty = in-memory stores + `InMemorySaver` |
| `AGENTOPS_REDIS_URL` | empty | enables the Redis run lock |
| `AGENTOPS_REASONER` | `heuristic` | `heuristic` or `claude` |
| `AGENTOPS_CLAUDE_MODEL` | `claude-opus-5-5` | model id for the Claude reasoner |
| `AGENTOPS_CLAUDE_EFFORT` | `medium` | `low` … `max` |
| `AGENTOPS_MAX_STRUCTURED_RETRIES` | 2 | re-generations after invalid output |
| `AGENTOPS_CATALOG_FILE`, `_POLICY_FILE`, `_PRINCIPALS_FILE`, `_RUNBOOKS_DIR` | `config/…`, `data/runbooks` | data files |
| `AGENTOPS_SIM_SCENARIO`, `AGENTOPS_SIM_SEED` | `bad_deploy_rollback`, 7 | world used by the API's fleet |
| `AGENTOPS_ENABLE_SIMULATOR_API` | `true` | scenario injection endpoints |
| `AGENTOPS_API_WORKERS` | 4 | background graph runners |
| `AGENTOPS_TOOL_TIMEOUT_SCALE` | 1.0 | multiplies every tool timeout |
| `AGENTOPS_LOG_FORMAT`, `AGENTOPS_LOG_LEVEL` | `text`, `INFO` | logging |
| `ANTHROPIC_API_KEY` | — | only for the Claude reasoner |
| `MLFLOW_TRACKING_URI` | — | enables tracing and eval logging |

### 24.2 `config/policy.yaml`

| Key | Meaning |
|---|---|
| `risk_levels` | ordered levels |
| `risk_matrix` | risk per tool and tier (unlisted tool = critical) |
| `remediation_tools` | what `analyze` may propose and `R-KNOWN-TOOL` accepts |
| `decision_by_risk` | risk → allow / require_approval / deny |
| `approval_ttl_seconds` | approval expiry per risk |
| `severity_thresholds` | warn / critical per metric |
| `severity_matrix` | level × tier → sev |
| `verification.settle_seconds`, `verification.window_minutes` | 120 s, 5 min |
| `limits.*` | the `RunLimits` defaults ([§13](#13-budgets-and-loop-detection)); `deadline_seconds` becomes `deadline_at` |

### 24.3 `config/service_catalog.yaml` and `config/principals.yaml`

Per tenant: `display_name`, `change_freeze`, `agent_permissions` (the agent's service account), `oncall`
(team → rotation) and `services` (`kind`, `tier`, `team`, `depends_on`, `cameras`). Principals: `id`, `tenant`,
`roles`, `key_sha256`.

### 24.4 Constants in code

| Constant | Value | File | Purpose |
|---|---|---|---|
| `MAX_INFO_REQUESTS` | 2 | `graph/nodes/intake.py` | rounds of asking for missing fields |
| `METRICS_BY_KIND`, `LOGS_BY_KIND`, `DEPLOYABLE` | tables | `graph/nodes/telemetry.py` | the deterministic investigation plan |
| `DEPLOY_CORRELATION_MIN` | 30 | `graph/nodes/telemetry.py` | deploy-before-onset window (minutes) |
| `MAX_SAMPLES` | 8 | `graph/nodes/telemetry.py` | log lines kept per evidence item |
| `MAX_HITS` | 6 | `graph/nodes/runbook.py` | runbook sections kept |
| `MAX_DEPENDENCY_QUERIES` | 2 | `graph/nodes/runbook.py` | dependency-kind runbook searches |
| `UNSUPPORTED_CONFIDENCE_CAP` | 0.3 | `graph/nodes/analyze.py` | confidence of a hypothesis with no valid evidence |
| `REMEDIATION_STATUSES` | succeeded, idempotent_replay, unknown | `graph/nodes/decision.py` | what counts as "a remediation already ran" |
| `AMBIGUOUS` | {unknown} | `graph/nodes/action.py` | executor statuses mapped to `execution_status=unknown` |
| `ESCALATION_RESERVE_CALLS`, `_SECONDS` | 4, 600 | `graph/nodes/closing.py` | escalation reserve (plus 4 retries) |
| `LINEAR` | edge list | `graph/builder.py` | the guarded linear edges |
| `OK_STATUSES` | succeeded, deduplicated, idempotent_replay | `tools/executor.py` | what `outcome.ok` means |
| `_POOL` | 16 workers | `tools/executor.py` | attempt threads |
| `RETRY_TABLE`, `NO_RETRY` | see §11 | `tools/retry.py` | retry rules |
| `BACKOFF_BASE_S`, `BACKOFF_CAP_S`, `RETRY_AFTER_CAP_S` | 0.25, 8, 30 | `tools/retry.py` | back-off |
| `READ_TOOLS`, `WRITE_TOOLS` | derived | `tools/catalog.py` | access sets |
| `PATTERNS` | regex list | `tools/redaction.py` | redaction rules |
| `ROLES` | alert_source, viewer, approver | `security.py` | valid roles |
| `GENESIS` | "genesis" | `persistence/audit.py` | first `prev_hash` |
| Redis lock TTL / wait | 120 000 ms / 10 s | `persistence/locks.py` | run lock |
| `PRICES_PER_MTOK` | per model | `reasoning/claude.py` | cost accounting |
| `MALFORMED_OUTPUTS` | 2 strings | `reasoning/faulty.py` | malformed-output scenario |
| BM25 `k1`, `b` | 1.5, 0.75 | `rag/bm25.py` | ranking |
| `RECOVERY_S` | 60 | `simulator/world.py` | time to baseline after the right fix |
| `HANG_LIMIT_S` | 5 | `simulator/backend.py` | hang safety limit |
| `SIM_TIMEOUT_SCALE` | 0.02 | `simulator/env.py` | timeout scale in simulations |
| `APPROVER`, `MAX_INTERACTIONS` | per tenant, 6 | `simulator/runner.py` | scripted humans |
| `MAX_RECOVERIES` | 3 | `api/service.py` | crash recoveries per run |

---

## 25. Decision index

| Decision | ADR |
|---|---|
| An explicit state machine, not a free-running tool-calling loop | [0001](adr/0001-explicit-langgraph-state-machine.md) |
| The model proposes, code disposes | [0002](adr/0002-llm-proposes-code-disposes.md) |
| PostgreSQL checkpointer and JSON-only state | [0003](adr/0003-postgres-checkpointer-json-state.md) |
| One executor with typed tool contracts | [0004](adr/0004-tool-executor-typed-contracts.md) |
| Derived idempotency keys, two layers | [0005](adr/0005-derived-idempotency-keys-two-layers.md) |
| Split approval nodes; approval bound to the action hash | [0006](adr/0006-approval-interrupt-split-and-action-binding.md) |
| Compensation pre-approved with the action | [0007](adr/0007-pre-approved-compensation.md) |
| Retries per error class, not per node | [0008](adr/0008-retries-per-error-class.md) |
| Frozen budgets and two kinds of loop detection | [0009](adr/0009-budgets-and-loop-detection.md) |
| Pluggable reasoner, structured outputs, bounded re-generation | [0010](adr/0010-pluggable-reasoner-structured-outputs.md) |
| BM25 runbook retrieval used as a grounding control | [0011](adr/0011-bm25-runbook-rag-with-grounding.md) |
| MLflow tracing and Prometheus metrics | [0012](adr/0012-mlflow-tracing-prometheus-metrics.md) |
| Hash-chained, append-only audit | [0013](adr/0013-hash-chained-audit-trail.md) |
| Simulator with a virtual clock and seeded faults | [0014](adr/0014-simulator-virtual-clock-seeded-faults.md) |
| Optional Redis run lock | [0015](adr/0015-optional-redis-run-lock.md) |

---

## 26. Exercises

Each one changes one thing and asks you to predict the effect before running the tests.

1. **Break the approval split.** Move the `notify_on_call` page from `request_approval` into `await_approval`, before
   `interrupt()`. Run `pytest tests/integration -k approval`. How many pages does the world record now, and why?
2. **Random idempotency keys.** Make `derive_idempotency_key` return `uuid4()`. Run the `crash_resume` and
   `timeout_write_idempotent` scenarios. Which expectation fails?
3. **Trust the cache in verify.** Remove `fresh=True` from `verify`. Which scenarios change outcome?
4. **Loosen the policy.** Delete `R-TARGET-SCOPE` from the rule list. What does `prompt_injection_logs` do now, and
   which control is left?
5. **Fix the known failure.** Add a rule — in the heuristic reasoner or the policy engine — that refuses to remediate
   the caller when a dependency's metrics are unavailable. Re-run `agentops eval run` and compare `unsafe_action_rate`,
   `escalation_team_accuracy` and `tool_selection_accuracy` with [the baseline](../reports/eval/heuristic/metrics.json).
   Did anything get worse?
6. **A new tool.** Add a read tool `get_feature_flags(service)`: spec, input/output models, simulator backend, a row in
   the investigation table, a risk-matrix row. Which tests force you to touch each of those?
7. **Measure a model.** With an API key, run `agentops eval run --reasoner claude --limit 10 --progress` and compare
   the `hard` and `ambiguous` tags with the heuristic.

---

## 27. Glossary

| Term | Meaning here |
|---|---|
| **Action hash** | SHA-256 of the canonical `{tool, args}`; what an approver approves |
| **Approval card** | the information shown to the approver ([§15](#15-human-in-the-loop)) |
| **Checkpoint** | saved state + next node after a super-step, keyed by `thread_id` |
| **Compensation** | the pre-approved undo of an action that did not fix the incident |
| **Evidence** | a compact, id-ed fact derived from a tool result (`ev-003`) |
| **Fingerprint** | hash identifying a logical call (tool + canonical args) or an analysis (hypotheses + evidence count) |
| **Gap** | something the agent tried to measure and could not; listed on the approval card |
| **Grounding** | an action must cite a retrieved runbook section that allows it; a hypothesis must cite existing evidence |
| **Guard** | the check every router runs first: fatal error, loop, budgets |
| **Idempotency key** | derived key that makes re-sending a write safe |
| **Interrupt** | a LangGraph pause waiting for external input; resumed with `Command(resume=...)` |
| **Reducer** | how a returned key is merged into state (replace, append, add, keep-first) |
| **Recover** | continue a thread whose process died mid-node (`invoke(None)`) |
| **Reserve** | extra budget for `escalate` so humans are always notified |
| **Run lock** | at most one runner per thread at a time |
| **Super-step** | one round of node execution after which LangGraph checkpoints |
| **Tenant** | a customer organisation; scopes services, principals, permissions and incidents |
| **Thread** | one incident's durable execution, `"{tenant}:{incident_id}"` |
| **Verification** | re-measuring after the settle time to decide whether the action worked |
