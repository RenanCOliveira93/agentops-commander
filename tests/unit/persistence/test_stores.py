from __future__ import annotations

import dataclasses
import threading

import pytest

from agentops_commander.clock import SimClock
from agentops_commander.persistence.audit import InMemoryAuditLog, verify_chain
from agentops_commander.persistence.idempotency import InMemoryIdempotencyStore
from agentops_commander.persistence.incidents import InMemoryIncidentIndex
from agentops_commander.persistence.locks import InMemoryRunLock, LockNotAcquired


def _audit_with(n=3):
    log, clock = InMemoryAuditLog(), SimClock()
    for i in range(n):
        log.append(
            tenant_id="acme",
            incident_id="inc-1",
            event_id=f"e{i}",
            event_type="t",
            actor="agent",
            at=clock.now(),
            payload={"i": i},
        )
    return log


def test_audit_chain_intact_and_dedup_by_event_id():
    log = _audit_with()
    assert (
        log.append(
            tenant_id="acme",
            incident_id="inc-1",
            event_id="e0",
            event_type="t",
            actor="agent",
            at=SimClock().now(),
            payload={},
        )
        is None
    )
    events = log.events("acme", "inc-1")
    assert len(events) == 3 and verify_chain(events) == (True, "3 events, chain intact")


@pytest.mark.parametrize(
    "tamper",
    [
        lambda evs: evs.__setitem__(1, dataclasses.replace(evs[1], payload={"i": 999})),
        lambda evs: evs.__setitem__(1, dataclasses.replace(evs[1], actor="human:mallory")),
        lambda evs: evs.pop(1),
        lambda evs: evs.__setitem__(2, dataclasses.replace(evs[2], seq=2)),
    ],
    ids=["payload", "actor", "deleted", "reordered"],
)
def test_audit_tampering_detected(tamper):
    events = _audit_with().events("acme", "inc-1")
    tamper(events)
    ok, message = verify_chain(events)
    assert not ok, message


def test_audit_chains_are_per_incident():
    log = _audit_with()
    log.append(
        tenant_id="acme", incident_id="inc-2", event_id="x", event_type="t", actor="a", at=SimClock().now(), payload={}
    )
    assert log.events("acme", "inc-2")[0].seq == 1


def test_idempotency_lifecycle():
    s = InMemoryIdempotencyStore()
    kw = {"tenant_id": "acme", "incident_id": "inc-1", "tool": "restart_service"}
    assert s.claim("k", **kw) == ("claimed", None)
    assert s.claim("k", **kw) == ("in_progress", None)
    s.complete("k", {"restart_id": "r"})
    assert s.claim("k", **kw) == ("completed", {"restart_id": "r"})
    s.fail("k")  # a completed record is never downgraded
    assert s.status("k") == "completed"
    s.claim("k2", **kw)
    s.fail("k2")
    assert s.claim("k2", **kw) == ("claimed", None)  # a definite failure may be retried


def test_incident_index_dedup_and_tenant_isolation():
    idx, clock = InMemoryIncidentIndex(), SimClock()
    kw = {"incident_id": "inc-1", "thread_id": "acme:inc-1", "fingerprint": "f", "title": "t", "at": clock.now()}
    assert idx.register(tenant_id="acme", **kw)[0] is True
    assert idx.register(tenant_id="acme", **kw)[0] is False
    assert idx.get("globex", "inc-1") is None
    assert [r["incident_id"] for r in idx.list("acme")] == ["inc-1"] and idx.list("globex") == []


def test_run_lock_excludes_concurrent_runner():
    lock = InMemoryRunLock()
    entered = threading.Event()
    release = threading.Event()

    def holder():
        with lock.hold("t1"):
            entered.set()
            release.wait(2)

    th = threading.Thread(target=holder)
    th.start()
    entered.wait(2)
    with pytest.raises(LockNotAcquired), lock.hold("t1", wait_s=0.05):
        pass
    with lock.hold("t2", wait_s=0.05):  # other threads are independent
        pass
    release.set()
    th.join()
    with lock.hold("t1", wait_s=0.05):
        pass
