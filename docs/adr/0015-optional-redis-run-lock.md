# ADR 0015 — Redis is optional and only used for the distributed run lock

## Context

Two API replicas receiving the approval and a retry of the alert at the same time could advance the same thread
concurrently, producing conflicting checkpoints.

## Decision

`RunLock` protocol with `InMemoryRunLock` (default, single process) and `RedisRunLock` (`SET key token NX PX ttl`,
release with a compare-and-delete Lua script). Enabled when `AGENTOPS_REDIS_URL` is set; Compose starts Redis under
the `redis` profile. Idempotency and audit stay in PostgreSQL (they need durability and transactions); Redis holds
nothing that must survive a restart.

## Consequences

- Single-replica deployments need no Redis.
- The lock TTL must exceed the longest node; it is renewed by not holding it across interrupts (the lock is released
  when the graph pauses, re-acquired on resume).
