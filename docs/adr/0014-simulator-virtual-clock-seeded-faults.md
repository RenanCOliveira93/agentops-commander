# ADR 0014 — Simulated environment with a virtual clock and seeded faults

## Context

We need reproducible incidents and failures (rate limits, timeouts, permission errors, crashes) to test and evaluate
the agent, without real infrastructure, and with time-based metrics (time to diagnose) that do not depend on the
laptop's speed.

## Decision

- `SimulatedWorld` is built from the service catalog, a scenario and a seed: metric series, log streams (including
  distractor and injected lines), deployments, cameras and a root cause that the correct action fixes.
- A `Clock` abstraction: `SimClock` advances on simulated tool latency and back-off sleeps; `SystemClock` in the API.
- Fault rules per tool and attempt number (`rate_limit`, `timeout`, `transient`, `permission_denied`,
  `hang_after_effect`, `unknown_error`). Timeouts are real (a hanging call blocks until the executor's timeout, kept
  small in simulations) so the timeout path is genuinely exercised.
- `SimulatedCrash` (a `BaseException`) models the process dying mid-node to test checkpoint resume.

## Consequences

- All metrics labelled "simulated time" are measured on the virtual clock.
- The simulator encodes the same incident types the heuristic reasoner knows; evaluation variants (paraphrases,
  distractor deploys, noisy logs, ambiguous alerts) reduce but do not remove that bias. The README says so.
