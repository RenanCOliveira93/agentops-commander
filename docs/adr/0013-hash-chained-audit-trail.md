# ADR 0013 — Hash-chained, append-only audit trail

## Context

After an incident, someone must be able to answer: what did the agent see, what did it propose, who approved, what
was executed, and in what order — and trust that the record was not edited.

## Decision

- `audit_events` table: per incident a sequence number, `prev_hash` and `hash = sha256(prev_hash || canonical(event))`.
- `event_id` is deterministic (incident + event type + discriminator) with a unique constraint, so re-executed nodes
  do not write duplicates.
- A trigger rejects `UPDATE` and `DELETE`. `agentops audit verify --incident <id>` recomputes the chain.
- Event types: `alert.received`, `tool.called`, `tool.attempt_failed`, `tool.denied`, `tool.deduplicated`,
  `loop.detected`, `policy.decision`, `approval.requested`, `approval.decided`, `action.executed`,
  `verification.result`, `compensation.executed`, `escalation.created`, `budget.exhausted`, `incident.closed`.

## Consequences

- Evaluation computes **policy compliance** from the audit trail, independently of the graph's own state.
- Tamper-evident, not tamper-proof: a database owner can rewrite the whole chain. Anchoring the chain head externally
  (e.g. in the ticket) is future work.
