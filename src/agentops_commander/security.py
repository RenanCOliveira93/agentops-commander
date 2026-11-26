"""Principals (API callers) and their roles, loaded from ``config/principals.yaml``.

Keys are stored only as SHA-256 hashes; authentication hashes the presented key and compares in constant time.
The registry is used twice for approvals: by the API (before resuming) and by ``await_approval`` (defence in depth).
"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass
from pathlib import Path

from agentops_commander.config import load_yaml

ROLES = frozenset({"alert_source", "viewer", "approver"})


@dataclass(frozen=True)
class Principal:
    id: str
    tenant: str
    roles: frozenset[str]

    def has(self, role: str) -> bool:
        return role in self.roles


class PrincipalRegistry:
    def __init__(self, entries: list[tuple[Principal, str]]) -> None:
        self._by_hash = {h: p for p, h in entries}
        self._by_id = {p.id: p for p, _ in entries}

    @classmethod
    def from_file(cls, path: Path) -> PrincipalRegistry:
        entries = []
        for raw in load_yaml(path).get("principals", []):
            roles = frozenset(raw.get("roles", [])) & ROLES
            entries.append((Principal(raw["id"], raw["tenant"], roles), raw["key_sha256"].lower()))
        return cls(entries)

    def authenticate(self, api_key: str | None) -> Principal | None:
        if not api_key:
            return None
        digest = hashlib.sha256(api_key.encode()).hexdigest()
        for stored, principal in self._by_hash.items():
            if hmac.compare_digest(stored, digest):
                return principal
        return None

    def get(self, principal_id: str) -> Principal | None:
        return self._by_id.get(principal_id)

    def has_role(self, principal_id: str, tenant: str, role: str) -> bool:
        p = self._by_id.get(principal_id)
        return p is not None and p.tenant == tenant and p.has(role)
