"""Redaction of tool outputs before they enter graph state, prompts, audit payloads and traces.

Two mechanisms:

1. **Known secrets** — every secret value the SecretProvider handed out is replaced by ``[REDACTED:secret]``. This
   catches a credential echoed back by a target system regardless of its format.
2. **Patterns** — common credential and personal-data shapes (bearer tokens, ``password=``, API keys, e-mail
   addresses, AWS access key ids).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?i)bearer\s+[a-z0-9._\-]{8,}"), "Bearer [REDACTED:token]"),
    (re.compile(r"(?i)\b(password|passwd|pwd|secret|api[_-]?key|token)\s*[=:]\s*\S+"), r"\1=[REDACTED]"),
    (re.compile(r"\bsk_(live|test)_[A-Za-z0-9]{8,}\b"), "[REDACTED:key]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED:aws_key]"),
    (re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"), "[REDACTED:email]"),
]


class Redactor:
    def __init__(self, known_secrets: Iterable[str] = ()) -> None:
        self._secrets = sorted({s for s in known_secrets if s and len(s) >= 6}, key=len, reverse=True)

    def add_secret(self, value: str) -> None:
        if value and len(value) >= 6 and value not in self._secrets:
            self._secrets.append(value)
            self._secrets.sort(key=len, reverse=True)

    def text(self, value: str) -> str:
        for secret in self._secrets:
            value = value.replace(secret, "[REDACTED:secret]")
        for pattern, replacement in PATTERNS:
            value = pattern.sub(replacement, value)
        return value

    def value(self, obj: Any) -> Any:
        """Recursively redact strings inside dicts/lists."""
        if isinstance(obj, str):
            return self.text(obj)
        if isinstance(obj, dict):
            return {k: self.value(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.value(v) for v in obj]
        return obj
