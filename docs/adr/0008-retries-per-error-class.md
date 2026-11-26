# ADR 0008 — Retries per error class, deadline- and budget-aware

## Context

Retrying everything wastes time and can amplify incidents (retrying a 403 never helps; hammering a rate-limited API
makes it worse). Not retrying at all makes the agent fragile to ordinary transient failures.

## Decision

Classify every failure (`rate_limited`, `timeout`, `transient`, `permission_denied`, `not_found`, `invalid_arguments`,
`output_contract`, `unknown`) and look up a retry rule per class and per profile (`read`/`write`). Back-off is
exponential with full jitter; `Retry-After` wins when present (capped). The jitter RNG is seeded from the call
fingerprint so scenarios are reproducible. Before sleeping, the executor checks the run deadline and the incident's
`max_total_retries`; if the retry cannot fit, the call fails with `budget_exhausted`. Node-level LangGraph
`RetryPolicy` is used only for the reasoner nodes (network errors talking to the LLM provider), where an idempotent
re-run of the whole node is safe.

## Consequences

- 403/404/validation errors fail fast and escalate with a precise reason.
- Write timeouts are retried with the same idempotency key, which is only safe because of ADR 0005.
- Total time spent in back-off is visible in `retry_count` and in the virtual clock (MTTD includes it).
