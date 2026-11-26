"""Append-only, hash-chained audit trail (docs/adr/0013).

Each incident has its own chain: ``hash_n = sha256(hash_{n-1} || canonical(event_n))`` with ``hash_0 = "genesis"``.
Changing, inserting or removing any event changes every later hash, so :func:`verify_chain` detects it.

``event_id`` is deterministic (callers derive it from what makes the event unique, e.g. the tool call id). Appending
an event whose id already exists is a no-op — this is what makes nodes that re-run after a resume safe to audit.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from psycopg.types.json import Jsonb

from agentops_commander.clock import iso
from agentops_commander.persistence.db import Pool
from agentops_commander.tools.base import canonical_json, sha256_hex

GENESIS = "genesis"


@dataclass
class AuditEvent:
    tenant_id: str
    incident_id: str
    seq: int
    event_id: str
    event_type: str
    actor: str
    ts: str
    payload: dict[str, Any]
    prev_hash: str
    hash: str

    def as_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


def event_hash(prev_hash: str, *, event_id: str, event_type: str, actor: str, ts: str, payload: dict[str, Any]) -> str:
    body = canonical_json({"event_id": event_id, "type": event_type, "actor": actor, "ts": ts, "payload": payload})
    return sha256_hex(prev_hash + body)


def verify_chain(events: list[AuditEvent]) -> tuple[bool, str]:
    """Recompute the chain. Returns (ok, message)."""
    prev = GENESIS
    for expected_seq, ev in enumerate(sorted(events, key=lambda e: e.seq), start=1):
        if ev.seq != expected_seq:
            return False, f"gap or reorder at seq {ev.seq} (expected {expected_seq})"
        if ev.prev_hash != prev:
            return False, f"prev_hash mismatch at seq {ev.seq}"
        recomputed = event_hash(
            prev, event_id=ev.event_id, event_type=ev.event_type, actor=ev.actor, ts=ev.ts, payload=ev.payload
        )
        if recomputed != ev.hash:
            return False, f"hash mismatch at seq {ev.seq} ({ev.event_type})"
        prev = ev.hash
    return True, f"{len(events)} events, chain intact"


class AuditLog(Protocol):
    def append(
        self,
        *,
        tenant_id: str,
        incident_id: str,
        event_id: str,
        event_type: str,
        actor: str,
        at: datetime,
        payload: dict[str, Any],
    ) -> AuditEvent | None: ...

    def events(self, tenant_id: str, incident_id: str) -> list[AuditEvent]: ...


class InMemoryAuditLog:
    def __init__(self) -> None:
        self._events: dict[tuple[str, str], list[AuditEvent]] = {}
        self._ids: set[str] = set()
        self._lock = threading.Lock()

    def append(self, *, tenant_id, incident_id, event_id, event_type, actor, at, payload):  # type: ignore[no-untyped-def]
        with self._lock:
            if event_id in self._ids:
                return None
            chain = self._events.setdefault((tenant_id, incident_id), [])
            prev = chain[-1].hash if chain else GENESIS
            ts = iso(at)
            ev = AuditEvent(
                tenant_id=tenant_id,
                incident_id=incident_id,
                seq=len(chain) + 1,
                event_id=event_id,
                event_type=event_type,
                actor=actor,
                ts=ts,
                payload=payload,
                prev_hash=prev,
                hash=event_hash(prev, event_id=event_id, event_type=event_type, actor=actor, ts=ts, payload=payload),
            )
            chain.append(ev)
            self._ids.add(event_id)
            return ev

    def events(self, tenant_id: str, incident_id: str) -> list[AuditEvent]:
        with self._lock:
            return list(self._events.get((tenant_id, incident_id), []))


class PostgresAuditLog:
    def __init__(self, pool: Pool) -> None:
        self._pool = pool

    def append(self, *, tenant_id, incident_id, event_id, event_type, actor, at, payload):  # type: ignore[no-untyped-def]
        ts = iso(at)
        with self._pool.connection() as conn, conn.transaction():
            # Serialize writers of the same chain for the duration of this transaction.
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"audit:{tenant_id}:{incident_id}",))
            if conn.execute("SELECT 1 FROM audit_events WHERE event_id = %s", (event_id,)).fetchone():
                return None
            last = conn.execute(
                "SELECT seq, hash FROM audit_events WHERE tenant_id = %s AND incident_id = %s "
                "ORDER BY seq DESC LIMIT 1",
                (tenant_id, incident_id),
            ).fetchone()
            seq = (last["seq"] + 1) if last else 1
            prev = last["hash"] if last else GENESIS
            digest = event_hash(prev, event_id=event_id, event_type=event_type, actor=actor, ts=ts, payload=payload)
            conn.execute(
                """INSERT INTO audit_events (tenant_id, incident_id, seq, event_id, event_type, actor, ts, payload,
                                             prev_hash, hash)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (tenant_id, incident_id, seq, event_id, event_type, actor, at, Jsonb(payload), prev, digest),
            )
            return AuditEvent(tenant_id, incident_id, seq, event_id, event_type, actor, ts, payload, prev, digest)

    def events(self, tenant_id: str, incident_id: str) -> list[AuditEvent]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                """SELECT tenant_id, incident_id, seq, event_id, event_type, actor, ts, payload, prev_hash, hash
                   FROM audit_events WHERE tenant_id = %s AND incident_id = %s ORDER BY seq""",
                (tenant_id, incident_id),
            ).fetchall()
        return [
            AuditEvent(
                r["tenant_id"],
                r["incident_id"],
                r["seq"],
                r["event_id"],
                r["event_type"],
                r["actor"],
                iso(r["ts"]),
                r["payload"],
                r["prev_hash"],
                r["hash"],
            )
            for r in rows
        ]
