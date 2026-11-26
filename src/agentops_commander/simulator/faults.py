"""Fault injection rules for the simulated backend.

A rule matches a tool (and optionally some argument values) and fires for the first ``times`` matching invocations.
Kinds:

* ``rate_limit``         raise HTTP 429 (``retry_after_s`` optional)
* ``timeout``            block until the executor's timeout fires (real time — keep tool timeouts small in sims)
* ``transient``          raise HTTP 503
* ``permission_denied``  raise HTTP 403 (the target's own IAM refuses, independently of our RBAC)
* ``unknown_error``      raise an untyped exception
* ``bad_output``         return data that violates the output contract
* ``hang_after_effect``  apply the side effect, then block until the timeout (outcome unknown to the caller)
* ``crash_after_effect`` apply the side effect, then raise ``SimulatedCrash`` (the process "dies")
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Literal

FaultKind = Literal[
    "rate_limit",
    "timeout",
    "transient",
    "permission_denied",
    "unknown_error",
    "bad_output",
    "hang_after_effect",
    "crash_after_effect",
]


@dataclass
class FaultRule:
    tool: str
    kind: FaultKind
    times: int = 1
    match: dict[str, Any] = field(default_factory=dict)
    retry_after_s: float | None = None
    fired: int = 0

    def matches(self, tool: str, args: dict[str, Any]) -> bool:
        return tool == self.tool and self.fired < self.times and all(args.get(k) == v for k, v in self.match.items())


class FaultPlan:
    def __init__(self, rules: list[FaultRule] | None = None) -> None:
        self.rules = rules or []
        self._lock = threading.Lock()

    def take(self, tool: str, args: dict[str, Any]) -> FaultRule | None:
        """Return the first matching rule and count it as fired."""
        with self._lock:
            for rule in self.rules:
                if rule.matches(tool, args):
                    rule.fired += 1
                    return rule
        return None
