# ADR 0009 — Budgets, duplicate-call and no-progress loop detection

## Context

Agents fail by looping: asking for the same query again, re-analysing without new evidence, or burning tokens. The
LangGraph `recursion_limit` stops infinite runs but ends them with an exception and no report.

## Decision

- `RunLimits` frozen in state at start: `max_steps` (40), `max_tool_calls` (30), `max_investigation_rounds` (2),
  `loop_repeat_threshold` (3), `deadline_at` (start + 15 min), `max_cost_usd` (0.50), `max_total_retries` (10).
- Every conditional edge calls the guard first; any exhausted budget routes to `escalate` → `report`, so the run ends
  with a ticket and a report. `recursion_limit` is set above `max_steps` as a last-resort backstop only.
- Duplicate calls: identical read (tool + canonical args) inside an incident returns the cached result
  (`deduplicated`) and records a loop signal; at the threshold the executor blocks it (`blocked_loop`) and sets
  `loop_detected`.
- No progress: `analyze` hashes (hypotheses, evidence count); the same hash twice while asking for more evidence is a
  loop.

## Consequences

- `loop rate` is a first-class evaluation metric.
- Legitimate re-reads after a change (`verify`) call the executor with `fresh=True`, which skips duplicate
  detection: verification must observe the system *after* the action, not replay a pre-change answer. (Found by the
  `camera_stream_restart` scenario: the camera health check had identical arguments and was being deduplicated.)
- Escalation runs with a reserve (+4 tool calls, +600 s, +4 retries) so that a run that exhausted its budget can still
  open a ticket and page a human.
- Time waiting for a human approver extends `deadline_at` by the wait; the approval's own expiry bounds that wait.
- The missing-information loop is bounded too: after two `request_info` rounds the run escalates.
