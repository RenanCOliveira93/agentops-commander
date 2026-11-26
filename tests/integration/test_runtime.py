"""GraphRuntime: thread identity, dedup, interrupt/resume across 'processes', human input validation."""

from __future__ import annotations

import pytest

from agentops_commander.graph.runtime import InputRejected


@pytest.fixture
def env(make_env):
    return make_env("bad_deploy")


def principal(env, pid):
    return env.static.principals.get(pid)


def started(env):
    return env.runtime.start("acme", env.world.alert())


def test_run_pauses_for_approval_with_checkpoint(env):
    r = started(env)
    assert not r.finished and r.pending["kind"] == "approval" and r.next_nodes == ["await_approval"]
    assert r.thread_id == f"acme:{r.incident_id}"
    hist = env.runtime.history(r.thread_id)
    assert len(hist) > 10 and hist[0]["next"] == ["await_approval"]
    assert env.persistence.incidents.get("acme", r.incident_id)["status"] == "awaiting_approval"


def test_duplicate_alert_returns_existing_incident(env):
    first = started(env)
    second = started(env)
    assert second.deduplicated and second.thread_id == first.thread_id
    assert len(env.persistence.incidents.list("acme")) == 1


def test_resume_in_new_process_from_checkpoint(env):
    r = started(env)
    card = r.pending["card"]
    other = env.new_process()  # fresh graph object, same checkpointer and stores
    done = other.submit_approval(
        r.thread_id, principal(env, "bob"), decision="approve", action_hash=card["action_hash"]
    )
    assert done.finished and done.state["outcome"] == "resolved"
    assert len(env.world.effects.rollbacks) == 1


@pytest.mark.parametrize(
    ("who", "kw", "message"),
    [
        ("alice", {}, "approver role"),
        ("carol", {}, "not found"),  # another tenant: indistinguishable from a missing incident
        ("bob", {"action_hash": "0" * 64}, "action_hash"),
        ("bob", {"decision": "yolo"}, "approve or reject"),
    ],
)
def test_submit_approval_rejects_bad_input(env, who, kw, message):
    r = started(env)
    args = {"decision": "approve", "action_hash": r.pending["card"]["action_hash"], **kw}
    with pytest.raises(InputRejected, match=message):
        env.runtime.submit_approval(r.thread_id, principal(env, who), **args)
    assert env.runtime.inspect(r.thread_id).pending["kind"] == "approval"  # still waiting, nothing executed
    assert not env.world.effects.rollbacks


def test_cannot_approve_twice(env):
    r = started(env)
    h = r.pending["card"]["action_hash"]
    env.runtime.submit_approval(r.thread_id, principal(env, "bob"), decision="approve", action_hash=h)
    with pytest.raises(InputRejected, match="no approval pending"):
        env.runtime.submit_approval(r.thread_id, principal(env, "bob"), decision="approve", action_hash=h)
    assert len(env.world.effects.rollbacks) == 1


def test_missing_info_round_trip(make_env):
    env = make_env("bad_deploy", omit_alert_service=True)
    r = env.runtime.start("acme", env.world.alert())
    assert r.pending["kind"] == "missing_info"
    with pytest.raises(InputRejected):
        env.runtime.submit_approval(r.thread_id, principal(env, "bob"), decision="approve", action_hash="x")
    r = env.runtime.submit_info(r.thread_id, principal(env, "bob"), {"service": "checkout-api", "ignored": "x"})
    assert r.state["supplied_info"] == {"service": "checkout-api"} and r.pending["kind"] == "approval"


def test_unknown_tenant_rejected(env):
    from agentops_commander.errors import ConfigError

    with pytest.raises(ConfigError):
        env.runtime.start("initech", env.world.alert())
