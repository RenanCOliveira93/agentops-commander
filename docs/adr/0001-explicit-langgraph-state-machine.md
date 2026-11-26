# ADR 0001 — Explicit LangGraph state machine instead of a free-form ReAct loop

## Context

Incident response mixes steps that must always happen in a fixed order (collect evidence before acting, check policy
before executing, verify after executing) with steps where judgment helps (what is the cause, which runbook action
fits). A ReAct-style loop — "the model picks the next tool until it says it is done" — makes the order a property of
the model's output, which is hard to test, hard to audit and easy to subvert with prompt injection.

## Decision

Model the workflow as an explicit `StateGraph` with 17 named nodes and conditional edges whose routing functions are
plain, unit-tested Python. The model is consulted inside two nodes (`classify`, `analyze`) and its output only
selects among edges the graph already allows. The only cycle the model influences is the bounded
`analyze ⇄ follow_up` investigation loop; the missing-information loop (`request_info → ingest_alert`) is driven by
a human.

## Consequences

- Every path is enumerable; integration tests assert the exact node sequence per scenario.
- Adding a capability means adding a node and an edge, not a paragraph to a prompt.
- Less flexible than an open agent: an incident type with no plan in the investigation table gets the generic plan
  and is more likely to escalate. That is the intended failure direction.
