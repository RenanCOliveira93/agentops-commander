"""Our side of idempotency for write tools (docs/adr/0005).

Lifecycle of a key: ``claim`` → ``in_progress`` → ``complete`` (stores the result) or ``fail`` (definite failure,
e.g. 403 — a later call may claim it again). ``claim`` tells the caller what to do:

* ``("claimed", None)``        — first time: execute.
* ``("in_progress", None)``    — a previous attempt never finished (timeout or crash). Execute again **with the same
  key**; the target deduplicates.
* ``("completed", result)``    — already done: return the stored result, do not contact the target.
"""

from __future__ import annotations

import threading
from typing import Any, Literal, Protocol

from psycopg.types.json import Jsonb

from agentops_commander.persistence.db import Pool

ClaimStatus = Literal["claimed", "in_progress", "completed"]


class IdempotencyStore(Protocol):
    def claim(self, key: str, *, tenant_id: str, incident_id: str, tool: str) -> tuple[ClaimStatus, dict | None]: ...

    def complete(self, key: str, result: dict[str, Any]) -> None: ...

    def fail(self, key: str) -> None: ...


class InMemoryIdempotencyStore:
    def __init__(self) -> None:
        self._records: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def claim(self, key, *, tenant_id, incident_id, tool):  # type: ignore[no-untyped-def]
        with self._lock:
            rec = self._records.get(key)
            if rec is None or rec["status"] == "failed":
                self._records[key] = {"status": "in_progress", "tenant_id": tenant_id, "tool": tool, "result": None}
                return "claimed", None
            if rec["status"] == "completed":
                return "completed", rec["result"]
            return "in_progress", None

    def complete(self, key: str, result: dict[str, Any]) -> None:
        with self._lock:
            self._records.setdefault(key, {})
            self._records[key].update(status="completed", result=result)

    def fail(self, key: str) -> None:
        with self._lock:
            if key in self._records and self._records[key]["status"] != "completed":
                self._records[key]["status"] = "failed"

    def status(self, key: str) -> str | None:
        rec = self._records.get(key)
        return rec["status"] if rec else None


class PostgresIdempotencyStore:
    def __init__(self, pool: Pool) -> None:
        self._pool = pool

    def claim(self, key, *, tenant_id, incident_id, tool):  # type: ignore[no-untyped-def]
        with self._pool.connection() as conn, conn.transaction():
            inserted = conn.execute(
                """INSERT INTO idempotency_records (key, tenant_id, incident_id, tool, status)
                   VALUES (%s, %s, %s, %s, 'in_progress') ON CONFLICT (key) DO NOTHING RETURNING key""",
                (key, tenant_id, incident_id, tool),
            ).fetchone()
            if inserted:
                return "claimed", None
            row = conn.execute(
                "SELECT status, result FROM idempotency_records WHERE key = %s FOR UPDATE", (key,)
            ).fetchone()
            if row["status"] == "completed":
                return "completed", row["result"]
            if row["status"] == "failed":
                conn.execute(
                    "UPDATE idempotency_records SET status = 'in_progress', updated_at = now() WHERE key = %s", (key,)
                )
                return "claimed", None
            return "in_progress", None

    def complete(self, key: str, result: dict[str, Any]) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                "UPDATE idempotency_records SET status = 'completed', result = %s, updated_at = now() WHERE key = %s",
                (Jsonb(result), key),
            )

    def fail(self, key: str) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                """UPDATE idempotency_records SET status = 'failed', updated_at = now()
                   WHERE key = %s AND status <> 'completed'""",
                (key,),
            )
