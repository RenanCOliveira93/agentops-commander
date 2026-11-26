# ADR 0002 — The LLM proposes, deterministic code disposes

## Context

The product promise is to reduce triage time *without letting an LLM make dangerous changes without control*. Any
decision with safety impact must therefore be reproducible and independent of model behaviour.

## Decision

Split the system into a deterministic control plane (authentication, tenant scope, validation, severity thresholds,
policy, RBAC, idempotency, retries, budgets, execution, verification) and a probabilistic reasoning plane
(classification text, hypotheses, follow-up choice, action choice from runbooks, summary). Concretely:

- severity is computed from metric thresholds × service tier, never taken from the model;
- risk and approval requirements come from the risk matrix, never from the model;
- the model's affected services are intersected with the tenant catalog;
- verification compares metrics with thresholds; the model is not asked "did it work?".

## Consequences

- The policy can be tested exhaustively with unit tests; the same inputs always give the same decision.
- The model's quality affects *how fast and how well* an incident is diagnosed, not *whether a forbidden action can
  happen*.
- Some nuance is lost (a model might judge a tier-2 restart as harmless at 3 a.m.); the matrix is deliberately
  conservative and a human approver supplies the nuance.
