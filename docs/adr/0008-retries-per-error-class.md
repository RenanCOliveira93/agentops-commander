# ADR 0008 — Retries per error class, deadline- and budget-aware

## Context

Retrying everything wastes time and can amplify incidents (retrying a 403 never helps; hammering a rate-limited API
makes it worse). Not retrying at all makes the agent fragile to ordinary transient failures.

## Decision

Classify every failure (`rate_limited`, `timeout`, `transient`, `permission_denied`, `not_found`, `invalid_arguments`,
`output_contract`, `unknown`) and look up a retry rule per class and per profile (`read`/`write`). Back-off is
exponential with full jitter; `Retry-After` wins when present (capped). The jitter RNG is seeded from the call
fingerprint so scenarios are reproducible. Before sleeping, the executor checks the run deadline and the incident's
`max_total_retries`; if the retry cannot fit, the call stops with the stop reason `retry budget exhausted` or
`retry would cross the run deadline` (audited as `budget.exhausted`).

LangGraph's node-level `RetryPolicy` is **not** used. Tool retries live in the executor (per error class, with
idempotency); reasoner network errors are retried by the Anthropic SDK's own `max_retries`, and a reasoner output that
stays invalid is handled by bounded re-generation (ADR 0010). Re-running a whole node would repeat its tool calls and
audit events, which the executor would then have to deduplicate — retrying at the call is simpler and cheaper.

## Consequences

- 403/404/validation errors fail fast and escalate with a precise reason.
- Write timeouts are retried with the same idempotency key, which is only safe because of ADR 0005.
- Total time spent in back-off is visible in `retry_count` and in the virtual clock (MTTD includes it).
