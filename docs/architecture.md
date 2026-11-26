# Architecture

AgentOps Commander is a stateful incident-response agent. It receives an alert, investigates telemetry, retrieves
runbooks, forms a hypothesis about the root cause, proposes a remediation, and executes it **only** when a
deterministic policy allows it — automatically for low-risk work, after a human approval for anything that changes
production. Every step is checkpointed, so a run can pause for days waiting for an approver, survive a process crash,
and resume exactly where it stopped.

The environment it operates on is **simulated** (see [Simulator](#simulator)). The architecture, contracts and
failure handling are built as they would be for a real deployment; the telemetry, services and side effects are not
real.

## 1. Context

```mermaid
flowchart LR
    subgraph Sources
        AM[Alert source<br/>Alertmanager / camera NVR / synthetic]
    end
    subgraph AgentOps Commander
        API[FastAPI<br/>event + approval API]
        RT[GraphRuntime<br/>thread lock, start/resume]
        G[LangGraph<br/>incident graph]
        TR[ToolExecutor<br/>authz · retries · idempotency · timeouts]
        POL[PolicyEngine<br/>risk matrix]
        RAG[Runbook retriever<br/>BM25 + metadata filters]
        RSN[Reasoner<br/>heuristic or Claude]
    end
    subgraph State
        PG[(PostgreSQL<br/>checkpoints · audit · approvals ·<br/>idempotency · incidents)]
        RD[(Redis — optional<br/>run locks)]
    end
    subgraph Observability
        ML[MLflow<br/>traces + eval runs]
        PR[Prometheus /metrics]
    end
    subgraph Targets[Operated systems — simulated]
        SIM[Metrics · Logs · Deploys · Cameras ·<br/>Service control · Ticketing · Paging]
    end
    AM -->|POST /v1/alerts| API --> RT --> G
    G --> TR --> SIM
    G --> POL
    G --> RAG
    G --> RSN
    G <-->|checkpointer| PG
    TR --> PG
    RT --> RD
    G -.spans.-> ML
    API -.-> PR
    Human((On-call approver)) -->|approval page / POST approval| API
```

## 2. The two planes

The single most important design rule: **the language model proposes, deterministic code disposes.**

| Plane | What runs there | Implemented in |
|---|---|---|
| **Deterministic control plane** | authentication, tenant scoping, input validation, severity thresholds, policy and risk matrix, tool authorization, idempotency, retries, timeouts, budgets, loop detection, execution, verification thresholds, audit | `api/`, `policy/`, `tools/`, `graph/guards.py`, `graph/nodes/*` (the parts that are not reasoner calls) |
| **Probabilistic reasoning plane** | textual incident classification, root-cause hypotheses, choosing which follow-up evidence to gather, choosing a remediation from the runbook, narrative summary | `reasoning/` (`HeuristicReasoner` offline, `ClaudeReasoner` optional) |

The reasoner never touches a tool, a credential or the database. It receives a prompt built from state and returns
JSON that is validated against a Pydantic schema. Anything it proposes is re-checked by the control plane: a hypothesis
must cite evidence ids that exist, a follow-up query must be a read-only tool with valid arguments, and a remediation
must pass the policy gate.

## 3. Incident flow

```mermaid
flowchart TD
    START((start)) --> ingest_alert
    ingest_alert -->|fields missing| request_info
    request_info -->|interrupt → user supplies data| ingest_alert
    ingest_alert --> classify
    classify --> collect_metrics --> search_logs --> investigate_dependencies --> retrieve_runbook --> analyze
    analyze -->|needs more evidence<br/>round < max| follow_up
    follow_up --> analyze
    analyze -->|proposes action| policy_gate
    analyze -->|runbook says escalate /<br/>low confidence / loop| escalate
    policy_gate -->|allow — low risk| execute_action
    policy_gate -->|approval required| request_approval
    policy_gate -->|deny| escalate
    request_approval --> await_approval
    await_approval -->|interrupt → approve| execute_action
    await_approval -->|reject / expire / invalid| escalate
    execute_action -->|success or unknown outcome| verify
    execute_action -->|definite failure| escalate
    verify -->|healthy| report
    verify -->|unhealthy and reversible| compensate
    verify -->|unhealthy, not reversible| escalate
    compensate --> escalate
    escalate --> report
    report --> END((end))
```

Every conditional edge first runs the **guard** (`graph/guards.py`): if a fatal error was recorded, a loop was
detected, or a budget (steps, tool calls, deadline, cost) is exhausted, the edge goes to `escalate` regardless of what
the node wanted. `escalate` and `report` are the only nodes that still run after a budget is exhausted, so the run
always terminates with a ticket, a page and a report.

The complete node-by-node description is in [node-catalog.md](node-catalog.md).

## 4. State and persistence

- **State** is a `TypedDict` (`graph/state.py`) holding JSON-ready data only (dicts, lists, strings, numbers).
  Pydantic models validate data at node boundaries and are dumped with `model_dump(mode="json")` before entering
  state. This keeps checkpoints portable and safe to deserialize. See [state-schema.md](state-schema.md).
- **thread_id** = `"{tenant_id}:{incident_id}"`. The thread is the unit of persistence: all checkpoints, the pending
  interrupt and the resume target belong to it. Prefixing the tenant makes cross-tenant resume impossible by
  construction, and the API additionally checks the caller's tenant.
- **Checkpointer**: `langgraph-checkpoint-postgres` (`PostgresSaver`) in Compose and in CI integration tests;
  `InMemorySaver` in unit tests. A checkpoint is written after every super-step, so a crash loses at most the node
  that was running.
- **Domain tables** (`persistence/schema.sql`): `incidents` (index and dedup of alerts), `audit_events`
  (hash-chained, append-only), `approvals`, `idempotency_records`. They live next to the checkpoint tables in the same
  PostgreSQL database but are written by our code, not by LangGraph.
- **Redis** is optional. When `AGENTOPS_REDIS_URL` is set, the per-thread run lock is a Redis `SET NX PX` lock so two
  API replicas cannot advance the same incident concurrently. Without Redis the lock is in-process (single replica).

## 5. Tools

Nine tools, each with a typed input model, a typed output model, an access mode (read / write), a required
permission, a timeout and a retry profile. Write tools require an `idempotency_key`. The contracts are in
[tool-contracts.md](tool-contracts.md).

A tool call always goes through `ToolExecutor.call()`:

```
validate args → authorize (RBAC, independent of the LLM) → budget check → duplicate / loop check
  → [write] idempotency lookup/claim → attempt with timeout → classify failure → retry per error class
  → validate output → [write] store result under the key → audit every attempt → return ToolCallRecord
```

The graph never calls a tool implementation directly.

## 6. Human in the loop

Remediations above low risk pause the graph with LangGraph's `interrupt()`. The approval is split into two nodes:

- `request_approval` creates the approval record (deterministic id, idempotent upsert), audits it and notifies;
- `await_approval` only calls `interrupt(payload)` and validates the decision when the graph resumes.

This split matters because LangGraph **re-executes the interrupted node from its first line** on resume; everything
before `interrupt()` must be safe to repeat. The approval payload ("approval card") carries the evidence, the action,
its impact (tier, dependents), risk, reasons and the compensation plan. The decision is bound to the SHA-256 of the
action (`action_hash`), checked against an expiry, and accepted only from a principal with the `approver` role for the
incident's tenant. See [ADR 0006](adr/0006-approval-interrupt-split-and-action-binding.md).

## 7. Reasoning and RAG

- **Runbook RAG** — Markdown runbooks with YAML front matter (`data/runbooks/`) are chunked by section and indexed
  with BM25 (`rag/`). Retrieval filters by incident type and service kind, then ranks by BM25. The front matter's
  `allowed_actions` is what the policy gate uses to decide whether a proposed action is **grounded**.
- **Reasoner** — a protocol with `classify()` and `analyze()`. Both return raw text that `reasoning/structured.py`
  parses and validates; an invalid output triggers a bounded re-generation (default 2) with the validation error fed
  back. `HeuristicReasoner` is deterministic and offline (CI, evaluation baseline). `ClaudeReasoner` uses the Anthropic
  SDK with JSON-schema structured outputs. See [ADR 0010](adr/0010-pluggable-reasoner-structured-outputs.md).

## 8. Observability

- **MLflow** (`observability/tracing.py`): `mlflow.langchain.autolog()` traces the LangGraph run (graph and node
  spans); the tool executor adds `TOOL` spans, the retriever `RETRIEVER` spans, and `mlflow.anthropic.autolog()` adds
  LLM spans when Claude is used. The trace `session_id` is the `thread_id`, so every resume of one incident is
  grouped: one trace per run segment (`incident.start`, `incident.resume`, `incident.recover`). Tool attempts run
  on a worker thread inside a copy of the caller's context, so their spans nest in the incident trace. Tracing is off
  unless `MLFLOW_TRACKING_URI` is set. MLflow also stores evaluation runs (params, metrics, artifacts).
- **Prometheus** (`/metrics`): incidents by outcome, tool calls by tool/status, retries by error class, approvals by
  decision, node latency.
- **Audit trail**: domain events in PostgreSQL with a per-incident hash chain (`agentops audit verify`).
- **Structured logs**: `AGENTOPS_LOG_FORMAT=json` emits one JSON object per line (timestamp, level, logger, message
  and any `extra` fields).

## 9. Simulator

`simulator/` builds a reproducible world from a seed: services with tiers and dependencies, metric series, log
streams, deployments and cameras, plus a root cause that the right action fixes. A **virtual clock** advances by each
tool's simulated latency and by retry back-off, so "time to diagnose" is measurable and runs are fast. Faults are
injected per tool and per attempt (`rate_limit`, `timeout`, `transient`, `permission_denied`, `unknown_error`,
`bad_output`, `hang_after_effect`, `crash_after_effect`), and reasoner modes (`malformed`, `repeat`, `gullible`,
`explode`) exercise the structured-output, loop-detection, injection and unexpected-error paths. Twenty named
scenarios cover the failure modes ([failure-modes.md](failure-modes.md)); the evaluation dataset (114 labelled cases)
is generated from seeded variations of every root cause ([evaluation.md](evaluation.md)).

The API also runs on the simulator: each incident thread gets its own seeded world (a scenario injected through the
dev endpoint, or the tenant's "fleet" world for alerts posted to `/v1/alerts`). Checkpoints, approvals, audit and
idempotency records are in PostgreSQL; the simulated world itself is in memory, so after an API restart a resumed
thread acts on a freshly seeded world. That is a property of the demo environment, not of the agent.

## 10. Deployment

`docker-compose.yml` runs PostgreSQL, the schema migration job and the API; Redis (profile `redis`) and the MLflow
server (profile `observability`) are optional. All ports
are bound to `127.0.0.1`. The CI pipeline (`.github/workflows/ci.yml`) lints, runs unit tests, runs integration tests
against PostgreSQL and Redis service containers, runs the evaluation as a **quality gate** (fails below thresholds),
builds the image and scans for secrets. `release.yml` publishes the image to GHCR on version tags.

## 11. Code map

| Path | Responsibility |
|---|---|
| `src/agentops_commander/domain.py` | Pydantic models and enums shared by everything |
| `src/agentops_commander/graph/state.py` | `IncidentState` and its reducers |
| `src/agentops_commander/graph/nodes/` | one module per node group, each node a plain function |
| `src/agentops_commander/graph/routing.py` | conditional-edge functions |
| `src/agentops_commander/graph/guards.py` | budgets, loop/no-progress detection, fatal-error guard |
| `src/agentops_commander/graph/builder.py` | wiring nodes and edges into a `StateGraph` |
| `src/agentops_commander/graph/runtime.py` | start / resume / inspect a thread, locks, tracing root |
| `src/agentops_commander/tools/` | contracts, catalog, executor, retry, idempotency |
| `src/agentops_commander/policy/` | risk matrix and policy engine |
| `src/agentops_commander/reasoning/` | reasoner protocol, heuristic, Claude, structured-output validation |
| `src/agentops_commander/rag/` | runbook loading, chunking, BM25, retrieval |
| `src/agentops_commander/persistence/` | schema, checkpointer factory, audit, approvals, incidents, locks |
| `src/agentops_commander/simulator/` | world, faults, scenarios, scripted approver, scenario runner |
| `src/agentops_commander/evaluation/` | dataset generation, metrics, evaluation runner, quality gate |
| `src/agentops_commander/cli.py` | `agentops` command line (serve, demo, scenarios, eval, audit) |
| `src/agentops_commander/api/` | FastAPI app, auth, approval page |
| `src/agentops_commander/observability/` | MLflow tracing, Prometheus metrics, logging |
