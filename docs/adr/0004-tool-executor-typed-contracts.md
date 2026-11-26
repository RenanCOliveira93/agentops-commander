# ADR 0004 — One tool executor with typed contracts and authorization outside the LLM

## Context

Retries, timeouts, idempotency, RBAC and audit are easy to get almost right in nine places and wrong in one. Tools are
also the point where a manipulated model would cause harm.

## Decision

A single `ToolExecutor.call(name, args, ctx)` is the only path to a tool implementation. Each tool is a `ToolSpec`
with Pydantic input/output models (`extra="forbid"`), access mode, permission, timeout, retry profile and
idempotency requirement. The executor validates, authorizes against the agent's permissions (optionally scoped per
service), enforces budgets, detects duplicates and loops, applies idempotency, enforces the timeout in a worker
thread, retries per error class, validates the output, redacts it and audits every attempt. It returns a
`ToolCallRecord` that the node appends to state.

## Consequences

- Each concern is implemented and tested once; the node code stays short and readable.
- The executor is the largest single module; it is documented step by step and each step is a small, separately
  tested method rather than one generic wrapper.
- Python threads cannot be killed: a timed-out attempt keeps running in the background until it returns. Real
  backends must also set client-side socket timeouts shorter than the executor timeout; the simulator honours a
  cancellation event.
