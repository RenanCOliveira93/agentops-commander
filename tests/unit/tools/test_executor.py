"""ToolExecutor: every branch of the pipeline, against a scripted backend (no simulator world)."""

from __future__ import annotations

import threading
from datetime import timedelta
from typing import Any

import pytest

from agentops_commander.clock import SimClock, iso
from agentops_commander.domain import RunLimits
from agentops_commander.errors import PermissionDenied, RateLimited, ToolTimeout, TransientError
from agentops_commander.persistence.audit import InMemoryAuditLog, verify_chain
from agentops_commander.persistence.idempotency import InMemoryIdempotencyStore
from agentops_commander.tools.executor import ToolContext, ToolExecutor
from agentops_commander.tools.redaction import Redactor

METRIC_OK = {
    "service": "checkout-api",
    "metric": "http_5xx_rate",
    "unit": "ratio",
    "points": [],
    "current": 0.2,
    "baseline": 0.01,
    "warn_threshold": 0.02,
    "critical_threshold": 0.05,
}
RESTART_OK = {
    "restart_id": "rst-1",
    "service": "order-worker",
    "instance": None,
    "status": "completed",
    "started_at": "2026-11-02T09:00:00Z",
    "completed_at": "2026-11-02T09:00:05Z",
}
METRIC_ARGS = {"service": "checkout-api", "metric": "http_5xx_rate"}
RESTART_ARGS = {"service": "order-worker", "reason": "consumer stuck for ten minutes"}


class ScriptedBackend:
    """Each invocation pops the next scripted step: an exception to raise, ``"hang"``, or a dict to return."""

    def __init__(self, *steps: Any, default: dict[str, Any] | None = None) -> None:
        self.steps = list(steps)
        self.default = default
        self.calls: list[tuple[str, dict[str, Any], str | None]] = []

    def invoke(self, tool, tenant_id, args, *, idempotency_key, cancel: threading.Event):  # type: ignore[no-untyped-def]
        self.calls.append((tool, args, idempotency_key))
        step = self.steps.pop(0) if self.steps else self.default
        if step == "hang":
            cancel.wait(2)
            return {}
        if isinstance(step, BaseException):
            raise step
        return step


@pytest.fixture
def clock():
    return SimClock()


def make(backend, clock, **limit_kw):  # type: ignore[no-untyped-def]
    audit, idem = InMemoryAuditLog(), InMemoryIdempotencyStore()
    executor = ToolExecutor(
        backend, clock=clock, audit=audit, idempotency=idem, redactor=Redactor(["s3cr3t-token"]), timeout_scale=0.01
    )
    limits = RunLimits(deadline_at=iso(clock.now() + timedelta(minutes=15)), **limit_kw)
    ctx = ToolContext("acme", "inc-1", "collect_metrics", ["metrics:read", "service:restart"], limits)
    return executor, ctx, audit, idem


def test_success_records_result_and_audits(clock):
    ex, ctx, audit, _ = make(ScriptedBackend(METRIC_OK), clock)
    out = ex.call("query_metrics", METRIC_ARGS, ctx)
    assert out.ok and out.output["current"] == 0.2
    assert ctx.new_calls[0]["call_id"] == "inc-1:c001" and ctx.new_calls[0]["attempts"] == 1
    assert ctx.state_update()["tool_call_count"] == 1
    events = audit.events("acme", "inc-1")
    assert [e.event_type for e in events] == ["tool.called"] and verify_chain(events)[0]


def test_unknown_tool_denied_without_contacting_target(clock):
    backend = ScriptedBackend()
    ex, ctx, _, _ = make(backend, clock)
    out = ex.call("delete_database", {}, ctx)
    assert out.status == "denied" and not backend.calls


def test_invalid_arguments_never_reach_target(clock):
    backend = ScriptedBackend()
    ex, ctx, _, _ = make(backend, clock)
    out = ex.call("query_metrics", {"service": "checkout-api", "metric": "cpu"}, ctx)
    assert out.status == "invalid_arguments" and not backend.calls


def test_rbac_denies_missing_permission(clock):
    backend = ScriptedBackend()
    ex, ctx, _, _ = make(backend, clock)
    out = ex.call(
        "rollback_deployment",
        {"service": "checkout-api", "to_version": "v2.13.2", "reason": "bad release v2.14.0"},
        ctx,
    )
    assert out.status == "denied" and out.error_class == "not_allowed" and not backend.calls


def test_rate_limit_retried_honouring_retry_after(clock):
    ex, ctx, _, _ = make(
        ScriptedBackend(RateLimited(retry_after_s=2.0), RateLimited(retry_after_s=2.0), METRIC_OK), clock
    )
    t0 = clock.now()
    out = ex.call("query_metrics", METRIC_ARGS, ctx)
    assert out.ok and out.record["attempts"] == 3 and out.record["retries"] == 2
    assert (clock.now() - t0).total_seconds() >= 4.0  # two Retry-After waits on the virtual clock


def test_timeout_is_enforced_from_outside_and_retried(clock):
    ex, ctx, _, _ = make(ScriptedBackend("hang", METRIC_OK), clock)
    out = ex.call("query_metrics", METRIC_ARGS, ctx)
    assert out.ok and out.record["attempts"] == 2


def test_permission_denied_from_target_not_retried(clock):
    backend = ScriptedBackend(PermissionDenied("403"), default=METRIC_OK)
    ex, ctx, _, _ = make(backend, clock)
    out = ex.call("query_metrics", METRIC_ARGS, ctx)
    assert out.status == "failed" and out.error_class == "permission_denied" and len(backend.calls) == 1


def test_untyped_exception_is_unknown_and_not_retried(clock):
    backend = ScriptedBackend(KeyError("boom"), default=METRIC_OK)
    ex, ctx, _, _ = make(backend, clock)
    out = ex.call("query_metrics", METRIC_ARGS, ctx)
    assert out.error_class == "unknown" and len(backend.calls) == 1


def test_transient_exhausts_attempts(clock):
    backend = ScriptedBackend(default=None)
    backend.steps = [TransientError("503")] * 10
    ex, ctx, _, _ = make(backend, clock)
    out = ex.call("query_metrics", METRIC_ARGS, ctx)
    assert out.status == "failed" and out.record["attempts"] == 4 and "max attempts" in out.record["error_message"]


def test_retry_budget_stops_retries(clock):
    backend = ScriptedBackend(TransientError(), TransientError(), METRIC_OK)
    ex, ctx, audit, _ = make(backend, clock, max_total_retries=1)
    out = ex.call("query_metrics", METRIC_ARGS, ctx)
    assert out.status == "failed" and "retry budget exhausted" in out.record["error_message"]
    assert "budget.exhausted" in [e.event_type for e in audit.events("acme", "inc-1")]


def test_retry_that_would_cross_deadline_is_skipped(clock):
    backend = ScriptedBackend(RateLimited(retry_after_s=30), METRIC_OK)
    ex, ctx, _, _ = make(backend, clock)
    ctx.limits = ctx.limits.model_copy(update={"deadline_at": iso(clock.now() + timedelta(seconds=10))})
    out = ex.call("query_metrics", METRIC_ARGS, ctx)
    assert out.status == "failed" and "deadline" in out.record["error_message"] and len(backend.calls) == 1


def test_bad_output_is_contract_error(clock):
    ex, ctx, _, _ = make(ScriptedBackend({"service": "checkout-api"}), clock)
    out = ex.call("query_metrics", METRIC_ARGS, ctx)
    assert out.status == "failed" and out.error_class == "output_contract"


def test_output_is_redacted(clock):
    payload = {
        "service": "checkout-api",
        "total": 1,
        "truncated": False,
        "lines": [{"ts": "t", "level": "error", "message": "auth failed for token s3cr3t-token"}],
    }
    ex, ctx, _, _ = make(ScriptedBackend(payload), clock)
    out = ex.call("search_logs", {"service": "checkout-api"}, ctx)
    assert "s3cr3t-token" not in str(out.output) and "s3cr3t-token" not in str(ctx.new_results)


def test_duplicate_read_deduplicated_then_loop_blocked(clock):
    backend = ScriptedBackend(default=METRIC_OK)
    ex, ctx, audit, _ = make(backend, clock)
    first = ex.call("query_metrics", METRIC_ARGS, ctx)
    second = ex.call("query_metrics", METRIC_ARGS, ctx)
    third = ex.call("query_metrics", METRIC_ARGS, ctx)
    assert first.status == "succeeded" and second.status == "deduplicated" and third.status == "blocked_loop"
    assert second.output == first.output and second.record["replay_of"] == first.record["call_id"]
    assert len(backend.calls) == 1 and ctx.loop_detected
    assert "loop.detected" in [e.event_type for e in audit.events("acme", "inc-1")]


def test_fresh_read_bypasses_dedup(clock):
    backend = ScriptedBackend(METRIC_OK, {**METRIC_OK, "current": 0.0})
    ex, ctx, _, _ = make(backend, clock)
    ex.call("query_metrics", METRIC_ARGS, ctx)
    after = ex.call("query_metrics", METRIC_ARGS, ctx, fresh=True)
    assert after.status == "succeeded" and after.output["current"] == 0.0 and len(backend.calls) == 2


def test_tool_call_budget(clock):
    ex, ctx, _, _ = make(ScriptedBackend(default=METRIC_OK), clock, max_tool_calls=1)
    ex.call("query_metrics", METRIC_ARGS, ctx)
    out = ex.call("query_metrics", {**METRIC_ARGS, "metric": "latency_p99_ms"}, ctx)
    assert out.status == "blocked_budget" and out.error_class == "budget_exhausted"


def test_deadline_blocks_new_calls(clock):
    backend = ScriptedBackend(default=METRIC_OK)
    ex, ctx, _, _ = make(backend, clock)
    clock.advance(16 * 60)
    assert ex.call("query_metrics", METRIC_ARGS, ctx).status == "blocked_budget" and not backend.calls


def test_write_gets_derived_key_and_replays(clock):
    backend = ScriptedBackend(default=RESTART_OK)
    ex, ctx, _, idem = make(backend, clock)
    first = ex.call("restart_service", {**RESTART_ARGS, "idempotency_key": "idk-" + "f" * 40}, ctx)
    key = first.record["idempotency_key"]
    assert key != "idk-" + "f" * 40 and backend.calls[0][2] == key  # caller-supplied key ignored
    ctx2 = ToolContext("acme", "inc-1", "execute_action", ctx.permissions, ctx.limits, prior_calls=ctx.all_calls())
    second = ex.call("restart_service", RESTART_ARGS, ctx2)
    assert second.status == "idempotent_replay" and second.output == first.output and len(backend.calls) == 1
    assert idem.status(key) == "completed"


def test_ambiguous_write_is_unknown_and_keeps_claim(clock):
    backend = ScriptedBackend(ToolTimeout(), ToolTimeout(), default=RESTART_OK)
    ex, ctx, _, idem = make(backend, clock)
    out = ex.call("restart_service", RESTART_ARGS, ctx)
    assert out.status == "unknown" and idem.status(out.record["idempotency_key"]) == "in_progress"
    # a later call re-sends the same key (the target deduplicates on its side)
    again = ex.call("restart_service", RESTART_ARGS, ctx)
    assert again.ok and backend.calls[-1][2] == out.record["idempotency_key"]


def test_definite_write_failure_releases_claim(clock):
    ex, ctx, _, idem = make(ScriptedBackend(PermissionDenied()), clock)
    out = ex.call("restart_service", RESTART_ARGS, ctx)
    assert out.status == "failed" and idem.status(out.record["idempotency_key"]) == "failed"


def test_call_ids_are_deterministic(clock):
    ex1, ctx1, _, _ = make(ScriptedBackend(default=METRIC_OK), clock)
    ex2, ctx2, _, _ = make(ScriptedBackend(default=METRIC_OK), clock)
    a = ex1.call("query_metrics", METRIC_ARGS, ctx1).record
    b = ex2.call("query_metrics", METRIC_ARGS, ctx2).record
    assert (a["call_id"], a["fingerprint"]) == (b["call_id"], b["fingerprint"])
