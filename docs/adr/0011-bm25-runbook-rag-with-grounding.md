# ADR 0011 — BM25 runbook retrieval with metadata filters and an action-grounding check

## Context

Runbooks are a small corpus (tens of documents) written with consistent vocabulary (service names, error strings,
procedure names). Retrieval quality matters less than *traceability*: the action must come from a runbook a human
wrote.

## Decision

- Markdown runbooks with YAML front matter (`id`, `services`, `service_kinds`, `incident_types`, `root_causes`,
  `allowed_actions`, `escalation_team`), chunked by `##` section.
- Retrieval: filter by incident type / service kind, rank with BM25 (implemented in `rag/bm25.py`, ~60 lines,
  documented), top-k = 3. No embeddings, no vector database.
- Grounding: the proposed action's `runbook_ref` must be a retrieved chunk and its tool must be in that runbook's
  `allowed_actions` (`R-GROUNDING`).
- Retrieval quality is measured (`runbook hit@3`) in the evaluation.

## Consequences

- Zero infrastructure, deterministic, fast, explainable scores.
- Paraphrased alerts with no lexical overlap retrieve worse than with embeddings; the metadata filter mitigates it.
  Swapping in a dense retriever only requires another `Retriever` implementation.
