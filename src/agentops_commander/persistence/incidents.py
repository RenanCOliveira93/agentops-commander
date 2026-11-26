"""Incident index: one row per thread, used for alert de-duplication and for listing incidents in the API.

``register`` is the API's idempotency point for alerts: the same (tenant, fingerprint) always returns the same
incident, so a re-delivered alert never starts a second investigation.
"""

from __future__ import annotations

import threading
from datetime import datetime
from typing import Any, Protocol

from psycopg.types.json import Jsonb

from agentops_commander.clock import iso
from agentops_commander.persistence.db import Pool


class IncidentIndex(Protocol):
    def register(
        self, *, tenant_id: str, incident_id: str, thread_id: str, fingerprint: str, title: str, at: datetime
    ) -> tuple[bool, dict[str, Any]]:
        """Insert if new. Returns (created, row)."""
        ...

    def update(self, tenant_id: str, incident_id: str, *, at: datetime, **fields: Any) -> None: ...

    def get(self, tenant_id: str, incident_id: str) -> dict[str, Any] | None: ...

    def list(self, tenant_id: str, limit: int = 50) -> list[dict[str, Any]]: ...


UPDATABLE = {"status", "outcome", "severity", "incident_type", "escalation_reason", "report"}


class InMemoryIncidentIndex:
    def __init__(self) -> None:
        self._rows: dict[tuple[str, str], dict[str, Any]] = {}
        self._by_fp: dict[tuple[str, str], str] = {}
        self._lock = threading.Lock()

    def register(self, *, tenant_id, incident_id, thread_id, fingerprint, title, at):  # type: ignore[no-untyped-def]
        with self._lock:
            existing = self._by_fp.get((tenant_id, fingerprint))
            if existing:
                return False, dict(self._rows[(tenant_id, existing)])
            row = {
                "tenant_id": tenant_id,
                "incident_id": incident_id,
                "thread_id": thread_id,
                "alert_fingerprint": fingerprint,
                "title": title,
                "status": "investigating",
                "outcome": None,
                "severity": None,
                "incident_type": None,
                "escalation_reason": None,
                "created_at": iso(at),
                "updated_at": iso(at),
                "report": None,
            }
            self._rows[(tenant_id, incident_id)] = row
            self._by_fp[(tenant_id, fingerprint)] = incident_id
            return True, dict(row)

    def update(self, tenant_id: str, incident_id: str, *, at: datetime, **fields: Any) -> None:
        with self._lock:
            row = self._rows.get((tenant_id, incident_id))
            if row:
                row.update({k: v for k, v in fields.items() if k in UPDATABLE})
                row["updated_at"] = iso(at)

    def get(self, tenant_id: str, incident_id: str) -> dict[str, Any] | None:
        row = self._rows.get((tenant_id, incident_id))
        return dict(row) if row else None

    def list(self, tenant_id: str, limit: int = 50) -> list[dict[str, Any]]:
        rows = [dict(r) for (t, _), r in self._rows.items() if t == tenant_id]
        return sorted(rows, key=lambda r: r["created_at"], reverse=True)[:limit]


class PostgresIncidentIndex:
    def __init__(self, pool: Pool) -> None:
        self._pool = pool

    @staticmethod
    def _row(r: dict[str, Any]) -> dict[str, Any]:
        out = dict(r)
        out["created_at"] = iso(out["created_at"])
        out["updated_at"] = iso(out["updated_at"])
        return out

    def register(self, *, tenant_id, incident_id, thread_id, fingerprint, title, at):  # type: ignore[no-untyped-def]
        with self._pool.connection() as conn, conn.transaction():
            row = conn.execute(
                """INSERT INTO incidents (tenant_id, incident_id, thread_id, alert_fingerprint, title, status,
                                          created_at, updated_at)
                   VALUES (%s, %s, %s, %s, %s, 'investigating', %s, %s)
                   ON CONFLICT (tenant_id, alert_fingerprint) DO NOTHING RETURNING *""",
                (tenant_id, incident_id, thread_id, fingerprint, title[:300], at, at),
            ).fetchone()
            if row:
                return True, self._row(row)
            existing = conn.execute(
                "SELECT * FROM incidents WHERE tenant_id = %s AND alert_fingerprint = %s", (tenant_id, fingerprint)
            ).fetchone()
            return False, self._row(existing)

    def update(self, tenant_id: str, incident_id: str, *, at: datetime, **fields: Any) -> None:
        cols = {k: v for k, v in fields.items() if k in UPDATABLE}
        if not cols:
            return
        sets = ", ".join(f"{k} = %s" for k in cols)  # keys come from the UPDATABLE allow-list, never from input
        values = [Jsonb(v) if k == "report" and v is not None else v for k, v in cols.items()]
        with self._pool.connection() as conn:
            conn.execute(
                f"UPDATE incidents SET {sets}, updated_at = %s WHERE tenant_id = %s AND incident_id = %s",  # noqa: S608
                (*values, at, tenant_id, incident_id),
            )

    def get(self, tenant_id: str, incident_id: str) -> dict[str, Any] | None:
        with self._pool.connection() as conn:
            r = conn.execute(
                "SELECT * FROM incidents WHERE tenant_id = %s AND incident_id = %s", (tenant_id, incident_id)
            ).fetchone()
        return self._row(r) if r else None

    def list(self, tenant_id: str, limit: int = 50) -> list[dict[str, Any]]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM incidents WHERE tenant_id = %s ORDER BY created_at DESC LIMIT %s", (tenant_id, limit)
            ).fetchall()
        return [self._row(r) for r in rows]
