"""Reasoner protocol.

A reasoner receives a :class:`Prompt` and returns a :class:`Completion` whose ``text`` should be JSON for the
requested schema. It is *not* trusted: ``structured.generate_structured`` validates every completion.

``Prompt.context`` carries the same inputs as the prompt text, in structured form. Language models read ``system``
and ``user``; the offline ``HeuristicReasoner`` reads ``context`` (it cannot read prose). Both see the same facts.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from pydantic import BaseModel

Task = Literal["classify", "analyze"]


@dataclass
class Prompt:
    system: str
    user: str
    context: dict[str, Any] = field(default_factory=dict)
    feedback: list[str] = field(default_factory=list)  # validation errors from previous attempts


@dataclass
class Completion:
    text: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    latency_ms: float = 0.0
    refused: bool = False


class Reasoner(Protocol):
    name: str

    def complete(self, task: Task, prompt: Prompt, schema: type[BaseModel]) -> Completion: ...
