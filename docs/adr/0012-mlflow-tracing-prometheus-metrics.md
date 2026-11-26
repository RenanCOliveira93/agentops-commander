# ADR 0012 — MLflow for traces and evaluation runs; Prometheus for operational metrics

## Context

The specification allows MLflow or LangSmith. We need (a) per-run traces of graph nodes, tool calls, retrieval and
LLM calls, (b) a place to compare evaluation runs, and (c) operational counters for dashboards and alerts. The stack
should be self-hostable without a SaaS account.

## Decision

- MLflow tracking server in Compose. `mlflow.langchain.autolog()` traces the LangGraph run; the executor and
  retriever add `TOOL` and `RETRIEVER` spans; `mlflow.anthropic.autolog()` adds LLM spans. The `thread_id` is the
  trace `session_id`, grouping all resumes of one incident. Tracing is disabled when `MLFLOW_TRACKING_URI` is unset
  (tests, CI).
- The evaluation runner logs one MLflow run per evaluation (params: reasoner, dataset hash, seed; metrics; artifacts:
  report and per-case results).
- Prometheus client metrics on `/metrics`.

## Consequences

- One self-hosted UI for both traces and experiment comparison.
- LangSmith would offer richer LangGraph-specific views; switching is a tracing-module change because nodes never
  call MLflow directly.
- Trace payloads are the (redacted) state; anything that must not leave the process must be redacted before state.
