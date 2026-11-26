"""Runbook retriever: metadata filter first, then BM25 ranking.

Filtering before ranking is what keeps a database runbook from outranking the camera runbook just because both say
"timeout". If the filter leaves nothing (e.g. an unknown incident type), we fall back to ranking every chunk.
"""

from __future__ import annotations

from pathlib import Path

from agentops_commander.observability import tracing
from agentops_commander.rag.bm25 import BM25, tokenize
from agentops_commander.rag.loader import Chunk, load_runbooks


class RunbookRetriever:
    def __init__(self, chunks: list[Chunk]) -> None:
        self.chunks = chunks
        self.bm25 = BM25([c.tokens for c in chunks])
        self.by_id = {c.chunk_id: c for c in chunks}

    @classmethod
    def from_directory(cls, directory: Path) -> RunbookRetriever:
        return cls(load_runbooks(directory))

    def search(
        self, query: str, *, incident_type: str | None = None, service_kind: str | None = None, k: int = 3
    ) -> list[dict]:
        with tracing.retriever_span(query, {"incident_type": incident_type, "service_kind": service_kind}) as span:
            candidates = [
                i
                for i, c in enumerate(self.chunks)
                if (incident_type is None or incident_type in c.runbook.incident_types)
                and (service_kind is None or service_kind in c.runbook.service_kinds)
            ] or list(range(len(self.chunks)))
            q = tokenize(query)
            scored = sorted(((self.bm25.score(q, i), i) for i in candidates), key=lambda t: (-t[0], t[1]))
            hits = []
            for score, i in scored[:k]:
                c = self.chunks[i]
                hits.append(
                    {
                        "chunk_id": c.chunk_id,
                        "runbook_id": c.runbook.id,
                        "title": c.runbook.title,
                        "section": c.section,
                        "text": c.text,
                        "score": round(score, 4),
                        "allowed_actions": list(c.runbook.allowed_actions),
                        "escalation_team": c.runbook.escalation_team,
                    }
                )
            tracing.set_outputs(span, [{"chunk_id": h["chunk_id"], "score": h["score"]} for h in hits])
            return hits

    def runbook_of(self, chunk_id: str) -> Chunk | None:
        return self.by_id.get(chunk_id)
