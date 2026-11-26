# ADR 0007 — Compensation is declared by the policy and approved with the action

## Context

When an action runs but the service does not recover, leaving the system in the new state may be worse than the
original incident (a rollback that removed a fix, for instance). Asking for a second approval in the middle of an
incident adds delay at the worst moment.

## Decision

The policy gate computes the compensation plan **before** approval (`rollback_deployment` → redeploy the version that
was running; `restart_service` → irreversible, no compensation). The plan is shown on the approval card; approving
the action approves its compensation. `compensate` runs only after a failed verification, only once, with its own
idempotency key, and always ends in `escalate`.

## Consequences

- The approver decides with full information ("if this does not help, it will be rolled back to v2.14.0").
- Compensation never chains: there is no compensation of a compensation.
- Irreversible actions are visibly marked; their failed verification goes straight to escalation.
