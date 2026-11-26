# ADR 0010 — Pluggable reasoner, structured outputs, bounded re-generation

## Context

CI and the evaluation baseline must run without network or API keys and must be reproducible. Real use benefits from
a capable model. Model output must be machine-checked before the graph uses it.

## Decision

- `Reasoner` protocol with `classify()` and `analyze()` returning raw text plus usage.
- `HeuristicReasoner` (default): deterministic keyword/evidence rules. It is a *baseline*, written with knowledge of
  the simulator's incident types, so its scores are an upper bound for this synthetic environment, not evidence of
  model quality.
- `ClaudeReasoner` (optional, `AGENTOPS_REASONER=claude`): Anthropic SDK, `claude-opus-5-5` by default (configurable),
  JSON-schema structured outputs via `output_config.format`, server-side refusal fallback enabled, token usage
  converted to cost with a price table.
- `structured.generate_structured()` parses and validates with Pydantic regardless of the provider; on failure it
  re-prompts with the validation error, up to `max_structured_retries` (2). Still invalid →
  `structured_output_invalid` → escalate.
- Test doubles (`FaultyReasoner`) inject malformed output, repeated queries and injection-following behaviour.

## Consequences

- Evaluation numbers in the README are labelled with the reasoner that produced them; Claude numbers are only
  reported from an actual run.
- Structured outputs make invalid JSON rare with Claude, but semantic validation (evidence ids exist, tools are
  read-only) is still needed and is provider-independent.
