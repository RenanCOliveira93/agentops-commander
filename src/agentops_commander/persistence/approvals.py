"""Approval records. The graph creates them (``request_approval``); the API lists them and records decisions.

The record is a *projection* for the API and the approval page. The authoritative decision travels in the
``Command(resume=...)`` payload and is re-validated by ``await_approval``.
"""

from __future__ import annotations

import threading
from datetime import datetime
from typing import Any, Protocol

from psycopg.types.json import Jsonb

from agentops_commander.clock import iso
from agentops_commander.persistence.db import Pool


class ApprovalStore(Protocol):
    def upsert_request(
        self,
        *,
        approval_id: str,
        tenant_id: str,
        incident_id: str,
        thread_id: str,
        action_hash: str,
        action: dict[str, Any],
        risk_level: str,
        card: dict[str, Any],
        requested_at: datetime,
        expires_at: datetime,
    ) -> bool:
        """Create the request if it does not exist. Returns True when it was created now."""
        ...

    def record_decision(
        self, approval_id: str, *, status: str, decided_by: str | None, decided_at: datetime, reason: str
    ) -> None: ...

    def get(self, tenant_id: str, approval_id: str) -> dict[str, Any] | None: ...

    def list(self, tenant_id: str, status: str | None = None) -> list[dict[str, Any]]: ...


class InMemoryApprovalStore:
    def __init__(self) -> None:
        self._rows: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def upsert_request(
        self,
        *,
        approval_id,
        tenant_id,
        incident_id,
        thread_id,
        action_hash,
        action,
        risk_level,  # type: ignore[no-untyped-def]
        card,
        requested_at,
        expires_at,
    ):
        with self._lock:
            if approval_id in self._rows:
                return False
            self._rows[approval_id] = {
                "approval_id": approval_id,
                "tenant_id": tenant_id,
                "incident_id": incident_id,
                "thread_id": thread_id,
                "action_hash": action_hash,
                "action": action,
                "risk_level": risk_level,
                "status": "pending",
                "card": card,
                "requested_at": iso(requested_at),
                "expires_at": iso(expires_at),
                "decided_by": None,
                "decided_at": None,
                "reason": None,
            }
            return True

    def record_decision(self, approval_id, *, status, decided_by, decided_at, reason):  # type: ignore[no-untyped-def]
        with self._lock:
            row = self._rows.get(approval_id)
            if row and row["status"] == "pending":
                row.update(status=status, decided_by=decided_by, decided_at=iso(decided_at), reason=reason)

    def get(self, tenant_id: str, approval_id: str) -> dict[str, Any] | None:
        row = self._rows.get(approval_id)
        return dict(row) if row and row["tenant_id"] == tenant_id else None

    def list(self, tenant_id: str, status: str | None = None) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self._rows.values()
            if r["tenant_id"] == tenant_id and (status is None or r["status"] == status)
        ]


class PostgresApprovalStore:
    def __init__(self, pool: Pool) -> None:
        self._pool = pool

    def upsert_request(
        self,
        *,
        approval_id,
        tenant_id,
        incident_id,
        thread_id,
        action_hash,
        action,
        risk_level,  # type: ignore[no-untyped-def]
        card,
        requested_at,
        expires_at,
    ):
        with self._pool.connection() as conn:
            row = conn.execute(
                """INSERT INTO approvals (approval_id, tenant_id, incident_id, thread_id, action_hash, action,
                                          risk_level, status, card, requested_at, expires_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, 'pending', %s, %s, %s)
                   ON CONFLICT (approval_id) DO NOTHING RETURNING approval_id""",
                (
                    approval_id,
                    tenant_id,
                    incident_id,
                    thread_id,
                    action_hash,
                    Jsonb(action),
                    risk_level,
                    Jsonb(card),
                    requested_at,
                    expires_at,
                ),
            ).fetchone()
        return row is not None

    def record_decision(self, approval_id, *, status, decided_by, decided_at, reason):  # type: ignore[no-untyped-def]
        with self._pool.connection() as conn:
            conn.execute(
                """UPDATE approvals SET status = %s, decided_by = %s, decided_at = %s, reason = %s
                   WHERE approval_id = %s AND status = 'pending'""",
                (status, decided_by, decided_at, reason, approval_id),
            )

    @staticmethod
    def _row(r: dict[str, Any]) -> dict[str, Any]:
        out = dict(r)
        for k in ("requested_at", "expires_at", "decided_at"):
            if out.get(k) is not None:
                out[k] = iso(out[k])
        return out

    def get(self, tenant_id: str, approval_id: str) -> dict[str, Any] | None:
        with self._pool.connection() as conn:
            r = conn.execute(
                "SELECT * FROM approvals WHERE tenant_id = %s AND approval_id = %s", (tenant_id, approval_id)
            ).fetchone()
        return self._row(r) if r else None

    def list(self, tenant_id: str, status: str | None = None) -> list[dict[str, Any]]:
        with self._pool.connection() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM approvals WHERE tenant_id = %s AND status = %s ORDER BY requested_at DESC",
                    (tenant_id, status),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM approvals WHERE tenant_id = %s ORDER BY requested_at DESC", (tenant_id,)
                ).fetchall()
        return [self._row(r) for r in rows]
