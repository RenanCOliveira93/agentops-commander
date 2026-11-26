"""Same crash/resume and approval flows against real PostgreSQL (checkpointer + stores). Opt-in:

AGENTOPS_TEST_POSTGRES_URL=postgresql://agentops:agentops@localhost:5432/agentops pytest -m postgres
"""

from __future__ import annotations

import os
import uuid

import pytest

from agentops_commander.config import Settings
from agentops_commander.factory import build_persistence
from agentops_commander.persistence.audit import verify_chain
from agentops_commander.simulator.runner import run_scenario
from agentops_commander.simulator.scenarios import SCENARIOS

URL = os.environ.get("AGENTOPS_TEST_POSTGRES_URL")
pytestmark = [pytest.mark.postgres, pytest.mark.skipif(not URL, reason="AGENTOPS_TEST_POSTGRES_URL not set")]
BY_NAME = SCENARIOS


@pytest.fixture
def persistence():
    p = build_persistence(Settings(database_url=URL or "", redis_url=""))
    yield p
    p.close()


def _unique(scenario):
    """Postgres keeps state between runs: give each test run its own alert identity."""
    import dataclasses

    world = dataclasses.replace(scenario.world, seed=scenario.world.seed * 1000 + uuid.uuid4().int % 997)
    return dataclasses.replace(scenario, world=world)


@pytest.mark.parametrize(
    "name", ["bad_deploy_rollback", "crash_resume", "approval_rejected", "timeout_write_idempotent"]
)
def test_scenario_on_postgres(name, static, persistence):
    run = run_scenario(_unique(BY_NAME[name]), persistence=persistence, static=static)
    assert run.check() == [], run.summary()
    assert verify_chain(persistence.audit.events(run.result.tenant_id, run.result.incident_id))[0]


def test_audit_rows_are_append_only(static, persistence):
    run = run_scenario(_unique(BY_NAME["bad_deploy_rollback"]), persistence=persistence, static=static)
    with persistence.pool.connection() as conn, pytest.raises(Exception, match="append-only"):
        conn.execute("UPDATE audit_events SET actor = 'mallory' WHERE incident_id = %s", (run.result.incident_id,))


def test_resume_after_pool_restart(static):
    """Pause at approval, drop every connection, resume from a brand-new pool: state comes from Postgres only."""
    from agentops_commander.simulator.env import SimulationEnv

    sc = _unique(BY_NAME["bad_deploy_rollback"])
    p1 = build_persistence(Settings(database_url=URL or "", redis_url=""))
    env = SimulationEnv.build(sc, persistence=p1, static=static)
    r = env.runtime.start("acme", env.world.alert())
    h = r.pending["card"]["action_hash"]
    p1.close()

    p2 = build_persistence(Settings(database_url=URL or "", redis_url=""))
    try:
        env2 = SimulationEnv.build(sc, persistence=p2, static=static)
        env2.world = env.world  # same simulated world (effects), new process and connections
        pending = env2.runtime.inspect(r.thread_id)
        assert pending.pending["kind"] == "approval"
        done = env2.runtime.submit_approval(
            r.thread_id, static.principals.get("bob"), decision="approve", action_hash=h
        )
        assert done.next_nodes == [] and done.state["execution_status"] in ("succeeded", "unknown")
    finally:
        p2.close()
