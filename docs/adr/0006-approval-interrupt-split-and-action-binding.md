# ADR 0006 — Approval as two nodes around `interrupt()`, bound to an action hash

## Context

LangGraph's `interrupt()` pauses a run and `Command(resume=...)` continues it, but on resume **the interrupted node
runs again from its first line**. Side effects placed before `interrupt()` in the same node would repeat. An approval
must also be specific: approving "a rollback" must not authorize a different rollback.

## Decision

- `request_approval` does everything with side effects (create the approval record with a deterministic id, audit,
  page the approver) and is idempotent. `await_approval` contains only `interrupt(card)` and the validation of the
  answer.
- The card includes evidence, action, impact, risk, reasons and the compensation plan.
- The decision carries the `action_hash` the approver saw. `await_approval` accepts it only if it equals the hash of
  the current `proposed_action`, the approval has not expired, and the approver holds `approver` in the incident
  tenant. The API performs the same checks before resuming (fail fast), the node re-checks (defence in depth).

## Consequences

- Re-delivering the same decision, or resuming twice, does not duplicate pages or audit rows.
- A decision for an outdated action (e.g., the analysis was re-run) is rejected as `invalid` and escalated.
- Expiry is evaluated with the injected clock, so tests can expire approvals deterministically.
