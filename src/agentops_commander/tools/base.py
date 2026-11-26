"""``ToolSpec``: the declaration of one tool, and helpers shared by the executor and the policy.

A spec is pure data. It says *what* a tool accepts and returns and *which guarantees* the executor must apply
(permission, timeout, retry profile, idempotency). The implementation lives in a backend (simulator, runbook index).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from threading import Event
from typing import Any, Literal, Protocol

from pydantic import BaseModel


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    access: Literal["read", "write"]
    permission: str
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    timeout_s: float
    retry_profile: Literal["read", "write"]
    requires_idempotency_key: bool = False
    # Name of the argument that identifies the service the call acts on (for RBAC scoping and policy). ``None`` for
    # tools that are not service-scoped (e.g. retrieve_runbook).
    target_service_arg: str | None = "service"

    def json_schema(self) -> dict[str, Any]:
        return self.input_model.model_json_schema()


class ToolBackend(Protocol):
    """Whatever actually performs a tool call (simulated control plane, runbook index, a real HTTP client).

    ``cancel`` is set by the executor when the attempt timed out; long-running implementations should check it.
    Credentials are obtained by the backend itself (SecretProvider), never passed in ``args``.
    """

    def invoke(
        self, tool: str, tenant_id: str, args: dict[str, Any], *, idempotency_key: str | None, cancel: Event
    ) -> dict[str, Any]: ...


def canonical_json(value: Any) -> str:
    """Deterministic JSON (sorted keys, no whitespace) used for fingerprints, hashes and idempotency keys."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def call_fingerprint(tool: str, args: dict[str, Any]) -> str:
    """Identity of a logical call: same tool + same canonical args (the idempotency key itself is excluded)."""
    clean = {k: v for k, v in args.items() if k != "idempotency_key"}
    return sha256_hex(f"{tool}|{canonical_json(clean)}")[:24]


def derive_idempotency_key(tenant_id: str, incident_id: str, tool: str, args: dict[str, Any]) -> str:
    """``sha256(tenant | incident | tool | canonical args)`` — see docs/adr/0005.

    Derived (not random) so that a retry, or a node re-executed after a crash, produces the *same* key.
    """
    clean = {k: v for k, v in args.items() if k != "idempotency_key"}
    return "idk-" + sha256_hex(f"{tenant_id}|{incident_id}|{tool}|{canonical_json(clean)}")[:40]


def has_permission(granted: list[str], permission: str, service: str | None) -> bool:
    """RBAC check. ``service:restart`` grants every service; ``service:restart:order-worker`` grants one service."""
    if permission in granted:
        return True
    return service is not None and f"{permission}:{service}" in granted
