# Architecture Decision Records

Each ADR records one decision: the context that forced it, what was decided, and what it costs. Status is
`Accepted` unless stated otherwise.

| # | Decision |
|---|---|
| [0001](0001-explicit-langgraph-state-machine.md) | Explicit LangGraph state machine instead of a free-form ReAct loop |
| [0002](0002-llm-proposes-code-disposes.md) | The LLM proposes, deterministic code disposes |
| [0003](0003-postgres-checkpointer-json-state.md) | PostgreSQL checkpointer, `thread_id = tenant:incident`, JSON-only state |
| [0004](0004-tool-executor-typed-contracts.md) | One tool executor with typed contracts and authorization outside the LLM |
| [0005](0005-derived-idempotency-keys-two-layers.md) | Derived idempotency keys and two-layer deduplication |
| [0006](0006-approval-interrupt-split-and-action-binding.md) | Approval as two nodes around `interrupt()`, bound to an action hash |
| [0007](0007-pre-approved-compensation.md) | Compensation is declared by the policy and approved with the action |
| [0008](0008-retries-per-error-class.md) | Retries per error class, deadline- and budget-aware |
| [0009](0009-budgets-and-loop-detection.md) | Budgets, duplicate-call and no-progress loop detection |
| [0010](0010-pluggable-reasoner-structured-outputs.md) | Pluggable reasoner, structured outputs, bounded re-generation |
| [0011](0011-bm25-runbook-rag-with-grounding.md) | BM25 runbook retrieval with metadata filters and an action-grounding check |
| [0012](0012-mlflow-tracing-prometheus-metrics.md) | MLflow for traces and evaluation runs; Prometheus for operational metrics |
| [0013](0013-hash-chained-audit-trail.md) | Hash-chained, append-only audit trail |
| [0014](0014-simulator-virtual-clock-seeded-faults.md) | Simulated environment with a virtual clock and seeded faults |
| [0015](0015-optional-redis-run-lock.md) | Redis is optional and only used for the distributed run lock |
