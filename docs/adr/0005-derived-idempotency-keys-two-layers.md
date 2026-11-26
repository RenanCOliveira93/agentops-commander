# ADR 0005 — Derived idempotency keys and two-layer deduplication

## Context

Two situations can repeat a write: a retry after a timeout whose outcome is unknown, and a node re-executed after a
crash (LangGraph re-runs the node that did not finish). A random key per attempt cannot deduplicate either.

## Decision

- Key = `sha256(tenant | incident | tool | canonical_json(args))`. The same logical action in the same incident always
  has the same key, across retries, re-executions and processes.
- Layer 1, our store (`idempotency_records` in PostgreSQL): `claim → in_progress → completed(result)`. A completed key
  returns the stored result without contacting the target (`idempotent_replay`).
- Layer 2, the target: the key is sent as `Idempotency-Key`; the target returns the original result for a repeated
  key. This covers the window where the side effect happened but our store never recorded completion (timeout,
  crash).

## Consequences

- `crash_resume` and `timeout_write_idempotent` scenarios assert exactly one restart/rollback in the simulated world.
- Two different remediations with identical arguments in one incident would collide — prevented anyway by
  `R-ONE-REMEDIATION`. Compensation has different arguments and therefore a different key.
- Targets without idempotency support would need a read-before-write check ("is the version already X?"); the
  executor's `unknown` status routes to `verify`, which provides that observation.
