"""Load runbooks: YAML front matter (metadata) + Markdown body split into ``##`` sections (chunks)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from agentops_commander.errors import ConfigError

FRONT_MATTER = re.compile(r"^---\n(.*?)\n---\n(.*)$", re.DOTALL)


@dataclass(frozen=True)
class Runbook:
    id: str
    title: str
    service_kinds: list[str]
    incident_types: list[str]
    root_causes: list[str]
    allowed_actions: list[str]
    escalation_team: str | None
    path: str


@dataclass(frozen=True)
class Chunk:
    chunk_id: str  # "<runbook id>#<section slug>" — what ``ProposedAction.runbook_ref`` points to
    runbook: Runbook
    section: str
    text: str
    tokens: list[str] = field(default_factory=list, compare=False, repr=False)


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def load_runbooks(directory: Path) -> list[Chunk]:
    from agentops_commander.rag.bm25 import tokenize

    if not directory.is_dir():
        raise ConfigError(f"runbook directory not found: {directory}")
    chunks: list[Chunk] = []
    for path in sorted(directory.glob("*.md")):
        match = FRONT_MATTER.match(path.read_text(encoding="utf-8"))
        if not match:
            raise ConfigError(f"{path.name}: missing YAML front matter")
        meta = yaml.safe_load(match.group(1)) or {}
        try:
            rb = Runbook(
                id=meta["id"],
                title=meta["title"],
                service_kinds=list(meta.get("service_kinds", [])),
                incident_types=list(meta.get("incident_types", [])),
                root_causes=list(meta.get("root_causes", [])),
                allowed_actions=list(meta.get("allowed_actions", [])),
                escalation_team=meta.get("escalation_team"),
                path=path.name,
            )
        except KeyError as exc:
            raise ConfigError(f"{path.name}: front matter missing {exc}") from exc
        # Split on "## " headings; text before the first heading is ignored (front matter already parsed).
        parts = re.split(r"^## +(.+)$", match.group(2), flags=re.MULTILINE)
        for heading, body in zip(parts[1::2], parts[2::2], strict=True):
            text = body.strip()
            # The title and section heading are indexed with the body: they carry strong vocabulary.
            chunks.append(
                Chunk(
                    f"{rb.id}#{slugify(heading)}", rb, heading.strip(), text, tokenize(f"{rb.title} {heading} {text}")
                )
            )
    return chunks
