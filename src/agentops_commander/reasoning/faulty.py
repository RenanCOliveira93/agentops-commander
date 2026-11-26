"""Reasoner wrappers that inject reasoning-plane failures for scenarios and tests.

* ``malformed``  — the first ``n`` completions are not valid JSON / not valid for the schema
* ``repeat``     — ``analyze`` always asks for the same follow-up query and never concludes (loop)
* ``explode``    — ``analyze`` raises an unexpected exception (models a bug; exercises ``node_guard``)
"""

from __future__ import annotations

import json

from pydantic import BaseModel

from agentops_commander.reasoning.base import Completion, Prompt, Reasoner, Task

MALFORMED_OUTPUTS = [
    'Sure! Here is my analysis: {"incident_type": "api_error_rate", "confidence": "high"',  # truncated JSON
    '{"incident_type": "database_is_slow", "confidence": 1.7, "summary": ""}',  # valid JSON, invalid schema
]


class FaultyReasoner:
    def __init__(self, inner: Reasoner, *, mode: str, n: int = 2) -> None:
        self.inner = inner
        self.mode = mode
        self.remaining = n
        self.name = f"{inner.name}+{mode}"

    def complete(self, task: Task, prompt: Prompt, schema: type[BaseModel]) -> Completion:
        if self.mode == "malformed" and self.remaining > 0:
            self.remaining -= 1
            return Completion(text=MALFORMED_OUTPUTS[self.remaining % len(MALFORMED_OUTPUTS)], model="faulty")
        if self.mode == "explode" and task == "analyze":
            raise RuntimeError("unexpected None while building analysis context")
        if self.mode == "repeat" and task == "analyze":
            svc = prompt.context["affected_services"][0]
            return Completion(
                model="faulty",
                text=json.dumps(
                    {
                        "hypotheses": [
                            {"cause": "unknown", "description": "not sure yet", "confidence": 0.3, "evidence_ids": []}
                        ],
                        "need_more_evidence": True,
                        "follow_up_queries": [
                            {
                                "tool": "search_logs",
                                "reason": "look again",
                                "args": {"service": svc, "query": "timeout", "level": "warn"},
                            }
                        ],
                        "proposed_action": None,
                        "escalate": False,
                        "summary": "need more evidence",
                    }
                ),
            )
        return self.inner.complete(task, prompt, schema)
