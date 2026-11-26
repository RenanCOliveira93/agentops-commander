# ADR 0003 — PostgreSQL checkpointer, `thread_id = tenant:incident`, JSON-only state

## Context

An incident can wait hours for an approval, and the API process may be redeployed meanwhile. The graph must resume
from durable state. LangGraph offers memory, SQLite and PostgreSQL checkpointers. The rest of the domain data
(incidents, approvals, audit, idempotency) also needs a transactional store.

## Decision

- Use `langgraph-checkpoint-postgres` (`PostgresSaver`) in every non-unit-test environment and `InMemorySaver` in
  unit tests. Same database as the domain tables; the checkpoint tables are created by `PostgresSaver.setup()` in
  the migration job.
- `thread_id = "{tenant_id}:{incident_id}"`; `incident_id` derives from the alert fingerprint, so a duplicated alert
  maps to the same thread instead of starting a second investigation.
- State holds only JSON-ready values; Pydantic models are dumped at node boundaries. Checkpoints never contain
  application classes, so deserialization cannot instantiate arbitrary types and old checkpoints survive refactors.
- Tenancy isolation is enforced in the application (thread prefix, API tenant checks, policy tenant rule), not with
  PostgreSQL row-level security. This keeps the demo stack simple; RLS is the documented next step for a shared
  multi-tenant deployment.

## Consequences

- Crash-resume works across processes (proved by `tests/integration/test_checkpoint_resume_postgres.py`).
- Pydantic round-trips cost a little CPU per node; negligible next to tool latency.
- Without RLS, a bug in a query that forgets the tenant filter could leak data; every repository method takes
  `tenant_id` as a required argument to make that bug visible in review.
