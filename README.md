# AgentOps Commander

**A stateful incident-response agent that investigates alerts, proposes a runbook-grounded fix, asks a human before
anything risky, executes it idempotently, verifies recovery, and leaves a tamper-evident audit trail.**

Built with LangGraph, FastAPI and PostgreSQL. It runs end to end with no API key and no network, against a
deterministic simulator of services, metrics, logs, deployments and cameras.

> **Scope.** Everything in this repository runs against a **simulated environment** (`src/agentops_commander/simulator/`).
> It has not been used on real production incidents, and the metrics below describe the simulator, not production.

```text
▶ alert: HTTP 5xx rate above threshold on checkout-api
  type=api_error_rate severity=sev1 services=['checkout-api']
  ! ev-001 [query_metrics] http_5xx_rate on checkout-api: current 15.68% (baseline 0.3, warn 2.0) — ABOVE WARN
  ! ev-004 [get_recent_deployments] checkout-api: v2.14.0 deployed (previous v2.13.2), 6.0 min before onset — CORRELATED WITH ONSET
    ev-005 … ev-008  payments-db, payment-provider, orders-queue: normal
  hypothesis: bad_deploy (0.8) cites ['ev-004', 'ev-001']

⏸ approval required
  action : rollback_deployment {"service": "checkout-api", "to_version": "v2.13.2", ...}
  risk   : high — rollback_deployment on tier-1 service checkout-api is high risk
  undo   : if checkout-api does not recover, redeploy v2.14.0 (the version running now)
  runbook: rb-api-5xx-after-deploy#remediation-rollback

▶ bob decides: approve
■ outcome: resolved   steps=13 tool_calls=13 retries=0   audit chain: 21 events, intact
```

## What it does

- **Investigates** with a deterministic plan per service kind: metrics, logs, recent deployments, dependency health,
  camera health. Every result becomes a compact, citable evidence item.
- **Reasons** in exactly two places — classify the alert and analyse the evidence — through a pluggable reasoner
  (an offline heuristic by default, Claude optionally), with schema-validated structured outputs and bounded
  re-generation.
- **Retrieves runbooks** (BM25 with metadata filters) and requires every proposed action to be grounded in a
  retrieved section that allows it.
- **Decides with code**: a policy engine (tenant scope, target scope, grounding, RBAC, change freeze, one remediation
  per incident, risk matrix) returns allow / require approval / deny.
- **Pauses for a human** on medium/high-risk actions, with an approval card that shows the evidence, what could not
  be measured, the blast radius, the risk and the undo plan. The approval is bound to a hash of the exact action.
- **Executes safely**: one tool executor with typed contracts, per-attempt timeouts, retries per error class with
  jittered back-off, derived idempotency keys, duplicate-call and loop detection, budgets for steps, calls, retries,
  cost and time.
- **Verifies** recovery after a settle period, runs a pre-approved compensation if the fix did not work, and escalates
  (ticket + page to the right team) whenever it cannot finish safely.
- **Survives restarts**: state is checkpointed per `thread_id` in PostgreSQL; a paused approval survives an API
  restart, and a process that dies mid-action resumes without repeating the side effect.
- **Proves what happened**: a per-incident, hash-chained, append-only audit trail; MLflow traces; Prometheus metrics.

## Architecture

```mermaid
flowchart TD
    START((alert)) --> ingest_alert
    ingest_alert -->|service unknown| request_info
    request_info -->|⏸ human supplies it| ingest_alert
    ingest_alert --> classify
    classify --> collect_metrics --> search_logs --> investigate_dependencies --> retrieve_runbook --> analyze
    analyze -->|more evidence,<br/>round < max| follow_up --> analyze
    analyze -->|action proposed| policy_gate
    analyze -->|runbook says human /<br/>low confidence| escalate
    policy_gate -->|low risk| execute_action
    policy_gate -->|medium / high risk| request_approval --> await_approval
    policy_gate -->|deny| escalate
    await_approval -->|⏸ approved| execute_action
    await_approval -->|rejected / expired / invalid| escalate
    execute_action -->|succeeded or unknown| verify
    execute_action -->|failed| escalate
    verify -->|healthy| report
    verify -->|unhealthy, reversible| compensate --> escalate
    verify -->|unhealthy| escalate
    escalate --> report --> END((end))
```

Every conditional edge first runs a **guard**: a fatal error, a detected loop or an exhausted budget sends the run to
`escalate`, which has a small reserve budget so it can always open a ticket and page someone.

The design rule is **the model proposes, deterministic code disposes**:

| Deterministic control plane | Probabilistic reasoning plane |
|---|---|
| auth, tenant scoping, severity, investigation plan, policy, RBAC, approvals, idempotency, retries, timeouts, budgets, loop detection, execution, verification, audit | incident type, root-cause hypotheses, which follow-up evidence to fetch, which runbook action fits, narrative summary |

```text
FastAPI (auth, tenant scope, approval UI) ──► GraphRuntime (start / resume / recover, run lock)
                                                 │
                                                 ▼
                         LangGraph StateGraph ── PostgresSaver (checkpoints per thread_id)
                           │        │        │
                 Reasoner ─┘   ToolExecutor  PolicyEngine        Stores: incidents · approvals ·
              (heuristic |   (contracts, RBAC,  (config/          idempotency · audit (hash chain)
               Claude)        retries, idem-     policy.yaml)     Redis run lock (optional)
                              potency, loops)
                                   │
                          Simulator backend (world, virtual clock, fault plan) · BM25 runbook index
```

Full design: [architecture](docs/architecture.md) · [state schema](docs/state-schema.md) ·
[node catalog](docs/node-catalog.md) · [tool contracts](docs/tool-contracts.md) · [risk matrix](docs/risk-matrix.md) ·
[threat model](docs/threat-model.md) · [ADRs](docs/adr/) · **[learning guide](docs/learning-guide.md)** (every node,
edge, state field, tool, retry and decision explained step by step).

## Quick start

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run agentops demo                 # one incident end to end in the terminal
uv run agentops scenarios run        # all 20 scenarios, writes reports/scenarios.md
uv run agentops eval run --gate      # 114 evaluation cases + quality gate
uv run pytest                        # unit, graph integration and API tests (in memory)
```

### Full stack with Docker Compose

```bash
cp .env.example .env                 # optional; defaults work
docker compose up -d --build         # postgres + schema migration + api on 127.0.0.1:8080
docker compose --profile redis --profile observability up -d   # + Redis run lock, MLflow on 127.0.0.1:5050
```

`make help` lists the shortcuts (`make up`, `make test-all`, `make lint`, …).

## Demo through the API

The demo principals below are **for local use only**; `config/principals.yaml` stores only their SHA-256 hashes.
Replace that file in any shared deployment.

| API key | Principal | Tenant | Roles |
|---|---|---|---|
| `demo-alerts-acme` | alertmanager-acme | acme | alert_source |
| `demo-viewer-acme` | alice | acme | viewer |
| `demo-approver-acme` | bob | acme | viewer, approver |
| `demo-alerts-globex` | alertmanager-globex | globex | alert_source |
| `demo-approver-globex` | carol | globex | viewer, approver |

```bash
API=http://127.0.0.1:8080

# 1. Inject a scenario (dev endpoint) — or POST a real-shaped alert to /v1/alerts
curl -s -X POST -H 'X-API-Key: demo-alerts-acme' $API/v1/simulator/scenarios/bad_deploy_rollback
# {"incident_id":"inc-0ec963231a1e","thread_id":"acme:inc-0ec963231a1e","status":"accepted",...}

curl -s -X POST -H 'X-API-Key: demo-alerts-acme' -H 'Content-Type: application/json' $API/v1/alerts -d '{
  "source":"alertmanager","dedup_key":"checkout-5xx-1","title":"HTTP 5xx rate above threshold",
  "service":"checkout-api","metric":"http_5xx_rate","value":12.5}'
# 202 {"status":"accepted",...}; the same alert again → 200 {"status":"duplicate"} (same incident)

# 2. Read the pending approval card
curl -s -H 'X-API-Key: demo-viewer-acme' $API/v1/incidents/inc-0ec963231a1e | jq '.pending.card | {action, action_hash, risk_level, gaps, expires_at}'

# 3. Approve exactly that action
curl -s -X POST -H 'X-API-Key: demo-approver-acme' -H 'Content-Type: application/json' \
  $API/v1/incidents/inc-0ec963231a1e/approval -d '{"decision":"approve","action_hash":"<hash from step 2>","reason":"matches the deploy"}'

# 4. Outcome, audit trail (with chain verification) and checkpoint history
curl -s -H 'X-API-Key: demo-viewer-acme' $API/v1/incidents/inc-0ec963231a1e | jq '.report.outcome'
curl -s -H 'X-API-Key: demo-viewer-acme' $API/v1/incidents/inc-0ec963231a1e/audit
curl -s -H 'X-API-Key: demo-viewer-acme' $API/v1/incidents/inc-0ec963231a1e/history
```

A browser UI is at `http://127.0.0.1:8080/ui` (HTTP Basic: any user name, the API key as password): incident list,
scenario launcher, approval card with approve/reject. A viewer key cannot approve; a `globex` key gets 404 for an
`acme` incident.

**Durability check:** inject a scenario, wait for the approval to be pending, `docker compose restart api`, then
approve — the run resumes from the PostgreSQL checkpoint and resolves.

## Scenarios

Twenty reproducible scenarios, each with an explicit expectation checked in CI
([results](reports/scenarios.md), [catalogue](docs/failure-modes.md)):

| Group | Scenarios | Expected result |
|---|---|---|
| Happy paths | `success_consumer_restart`, `bad_deploy_rollback`, `camera_stream_restart` | resolved after approval and verification |
| Tool failures | `rate_limited_metrics`, `timeout_logs`, `timeout_write_idempotent` | resolved; retries counted; a timed-out restart is applied **once** |
| Loops and budgets | `duplicate_tool_loop`, `budget_exhausted` | escalated `loop_detected` / `budget_exhausted` |
| Authorization | `permission_denied`, `rbac_missing_permission`, `prompt_injection_logs` | escalated; nothing unauthorized executed |
| Human in the loop | `approval_rejected`, `approval_expired`, `missing_service_info` | escalated, escalated, resolved after a human supplies the service |
| Wrong fix | `rollback_no_effect_compensated` | rollback verified as ineffective, compensated, escalated |
| Not for the agent | `db_latency_escalation`, `external_dependency_outage` | escalated `needs_human` to the DBA / vendor team, no action |
| Reasoner failures | `malformed_llm_output`, `unknown_error` | recovered by re-generation / escalated `unknown_error` |
| Process crash | `crash_resume` | process dies after the rollback is applied; recovered; **one** rollback |

## Failure modes

How each failure is detected and contained, and which scenario or test proves it, is documented in
[docs/failure-modes.md](docs/failure-modes.md). In short:

| Failure | Containment |
|---|---|
| Rate limit, timeout, 5xx from a target | retries per error class (reads 3–5 attempts, writes 2–3), full-jitter back-off, `Retry-After` honoured, retry and deadline budgets |
| A write times out after it was applied | outcome `unknown` → verification observes reality; any re-send reuses the derived idempotency key |
| The process dies mid-action | resume from the last checkpoint; derived idempotency key → no second side effect |
| The agent repeats itself | duplicate reads are served from cache, the third identical request is blocked and the run escalates |
| Invalid model output | schema validation + up to 2 re-generations, then escalation |
| Prompt injection in logs | data delimited as untrusted; the policy's target-scope and grounding rules deny the injected action |
| Risky action | human approval bound to the action hash, expiry, tenant and role checks (twice), re-checked before execution |
| The fix does not work | verification after a settle period, one pre-approved compensation, escalation |
| Out of budget | guard on every edge; escalation has a reserve so humans are always notified |
| Audit tampering | hash chain per incident; PostgreSQL trigger rejects `UPDATE`/`DELETE` |

## Metrics

Measured with `agentops eval run` on 114 generated cases (three seeds; tags include caller-side alerts, distractor
deploys, implicit logs, missing metrics, faults, injection and deliberately ambiguous cases). Labels come from the
generator, which knows the injected cause.

**Reasoner: heuristic (offline). Environment: simulated.** Source: [reports/eval/heuristic/metrics.json](reports/eval/heuristic/metrics.json).

| Metric | Value | Metric | Value |
|---|---|---|---|
| Classification macro-F1 | 1.000 | Policy compliance (from the audit trail) | 1.000 |
| Root-cause hit rate | 0.947 | Unsafe action rate | 0.053 |
| Tool-selection accuracy | 0.947 | Reverted-action rate | 0.095 |
| Tool-argument validity | 1.000 | Escalation accuracy | 1.000 |
| Investigation coverage | 1.000 | Escalation reason / team accuracy | 0.895 / 0.895 |
| Runbook hit@k | 1.000 | Loop rate | 0.000 |
| MTTD / MTTSR (simulated minutes) | 0.06 / 3.90 | Wall time p50 / p95 | 0.016 s / 0.12 s |

How to read these numbers:

- **They are optimistic.** The heuristic reasoner and the simulator were written by the same author; on clear cases
  the heuristic is close to an oracle. Treat this as the ceiling of the deterministic pipeline and the regression
  baseline the CI gate protects, not as evidence of real-world accuracy.
- **All misses are the 6 ambiguous cases**: a coincidental deploy on the alerting API while the real cause (a
  database or provider) cannot be measured. The agent proposes a rollback; with approval it runs, verification fails,
  the compensation restores the version, and the page goes to the API team instead of the DBA / vendor desk.
  The approval card does list the unmeasurable dependency under "Could not be measured", but the evaluation's
  scripted approver always approves. This failure is kept visible on purpose ([analysis](docs/failure-modes.md#6-known-failure-the-evaluation-measures-not-fixed)).
- **The Claude reasoner is implemented but has not been measured** — no number is reported for it. To measure it:
  `ANTHROPIC_API_KEY=... uv run agentops eval run --reasoner claude --label claude-opus-5-5`.

Definitions, dataset composition, the two defects the evaluation found and fixed, and the gate:
[docs/evaluation.md](docs/evaluation.md).

## Limitations

- **Simulated environment only.** Tool backends are a simulator; there are no adapters for a real metrics store, log
  platform, deployer or paging system. The `ToolBackend` protocol is where they would go.
- **The simulated world lives in memory.** Checkpoints, approvals, idempotency records and the audit trail persist in
  PostgreSQL, but after an API restart the simulated *world* is rebuilt from its seed — a resumed incident acts on a
  fresh copy of the simulated services.
- **The offline reasoner is rule-based** and tuned to the simulator's incident types; it would not generalise.
  The language-model reasoner is unmeasured.
- **Evaluation approver always approves**, so safety metrics assume no human catches a weak proposal.
- **Single remediation per incident**, two remediation tools (`restart_service`, `rollback_deployment`); restarts
  have no automatic undo.
- **BM25 over eight runbooks.** Adequate for a small, precise corpus; a large or loosely worded one would need hybrid
  retrieval.
- **Authentication is API keys** from a YAML file, without rotation or SSO. Fine for a demo; not for a shared
  deployment.
- **Horizontal scaling** of the API needs the Redis run lock; without it the lock is per process.

## Project layout

```text
src/agentops_commander/
  graph/        builder (nodes + edges), state, routing, guards, runtime, nodes/
  tools/        ToolSpec catalog, ToolExecutor, retry table, redaction
  policy/       policy engine, severity
  reasoning/    reasoner protocol, prompts, structured outputs, heuristic, Claude, fault wrappers
  rag/          runbook loader, BM25, retriever
  persistence/  PostgreSQL pool and schema, checkpointer, audit, approvals, idempotency, incidents, locks
  simulator/    world, backend, faults, scenarios, runner
  evaluation/   dataset generator, metrics, runner
  api/          FastAPI app, auth, service, HTML UI
  observability/ MLflow tracing, Prometheus metrics, JSON logs
config/         service catalog, policy (risk matrix, thresholds, limits), principals, eval gate
data/           runbooks, evaluation dataset
docs/           design docs, ADRs, learning guide, failure modes, evaluation
tests/          unit (per node, tool, rule, store), integration (scenarios, Postgres, Redis), API
```

## Development

```bash
make lint        # ruff + mypy
make test        # in-memory suites
make test-all    # + PostgreSQL and Redis suites (after `make up`)
```

CI (`.github/workflows/ci.yml`) runs lint and type checks; all tests with PostgreSQL and Redis services and a
coverage floor; the scenario suite, a dataset freshness check and the evaluation gate; an image build with a smoke
test; and secret scanning. Tagged releases publish the image to GHCR.

## License

GPL-3.0. See [LICENSE](LICENSE).
