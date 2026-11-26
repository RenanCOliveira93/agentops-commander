"""``ToolExecutor``: the only path from the graph to a tool implementation (docs/adr/0004).

One call goes through these steps, each a small method below so it can be read and tested on its own:

    1. _lookup          unknown tool                         → status "denied"
    2. _prepare_args    inject derived idempotency key; validate input model → "invalid_arguments"
    3. _authorize       RBAC on the agent's permissions      → "denied"            (never sent to the target)
    4. _check_repeat    identical read already done          → "deduplicated" / "blocked_loop"
    5. _check_budget    tool-call budget / deadline          → "blocked_budget"
    6. _claim           (writes) idempotency store           → "idempotent_replay" when already completed
    7. _attempt_loop    attempt with timeout, classify the failure, retry per error class with back-off
    8. _validate_output output model, then redaction         → "failed" (output_contract)
    9. _finish          store idempotent result, audit, metrics, build the ToolCallRecord

The executor never raises for tool failures: it always returns a :class:`ToolOutcome` whose ``record.status`` tells
the node what happened. Only ``BaseException``s that are not ``Exception`` (process death, ``SimulatedCrash``)
propagate, by design.
"""

from __future__ import annotations

import concurrent.futures as cf
import contextvars
import logging
import random
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from agentops_commander.clock import Clock, iso, parse_iso
from agentops_commander.domain import RunLimits, ToolCallRecord, ToolResultRecord, dump
from agentops_commander.errors import ToolError, ToolTimeout
from agentops_commander.observability import metrics, tracing
from agentops_commander.persistence.audit import AuditLog
from agentops_commander.persistence.idempotency import IdempotencyStore
from agentops_commander.tools.base import (
    ToolBackend,
    ToolSpec,
    call_fingerprint,
    derive_idempotency_key,
    has_permission,
)
from agentops_commander.tools.catalog import TOOL_SPECS
from agentops_commander.tools.redaction import Redactor
from agentops_commander.tools.retry import backoff_delay, rule_for

log = logging.getLogger(__name__)

# Shared worker pool for attempts. A timed-out attempt cannot be killed (Python threads), so the pool is sized for
# a few stragglers; backends receive a ``cancel`` event and should stop early when it is set.
_POOL = cf.ThreadPoolExecutor(max_workers=16, thread_name_prefix="tool")

OK_STATUSES = frozenset({"succeeded", "deduplicated", "idempotent_replay"})


# ------------------------------------------------------------------------------------------------------ context


@dataclass
class ToolContext:
    """Everything the executor needs to know about the incident, built from state by the node.

    The executor also *accumulates* into this object (new records, results, loop signals) so that several calls in
    the same node see each other, and so the node can return them all with :meth:`state_update`.
    """

    tenant_id: str
    incident_id: str
    node: str
    permissions: list[str]
    limits: RunLimits
    prior_calls: list[dict[str, Any]] = field(default_factory=list)
    prior_results: list[dict[str, Any]] = field(default_factory=list)
    prior_tool_call_count: int = 0
    prior_retry_count: int = 0
    new_calls: list[dict[str, Any]] = field(default_factory=list)
    new_results: list[dict[str, Any]] = field(default_factory=list)
    loop_signals: list[dict[str, Any]] = field(default_factory=list)
    executed: int = 0
    retries: int = 0
    loop_detected: bool = False

    @classmethod
    def from_state(cls, state: dict[str, Any], node: str, permissions: list[str]) -> ToolContext:
        return cls(
            tenant_id=state["tenant_id"],
            incident_id=state["incident_id"],
            node=node,
            permissions=permissions,
            limits=RunLimits.model_validate(state["limits"]),
            prior_calls=list(state.get("tool_calls", [])),
            prior_results=list(state.get("tool_results", [])),
            prior_tool_call_count=int(state.get("tool_call_count", 0)),
            prior_retry_count=int(state.get("retry_count", 0)),
        )

    def all_calls(self) -> list[dict[str, Any]]:
        return self.prior_calls + self.new_calls

    def result_of(self, call_id: str) -> dict[str, Any] | None:
        for r in self.prior_results + self.new_results:
            if r["call_id"] == call_id:
                return r["output"]
        return None

    def next_call_id(self) -> str:
        # Deterministic: a node re-executed after a crash produces the same ids, so audit events deduplicate.
        return f"{self.incident_id}:c{len(self.all_calls()) + 1:03d}"

    def state_update(self) -> dict[str, Any]:
        """The partial state update a node returns after making its calls."""
        update: dict[str, Any] = {
            "tool_calls": self.new_calls,
            "tool_results": self.new_results,
            "tool_call_count": self.executed,
            "retry_count": self.retries,
            "loop_signals": self.loop_signals,
        }
        if self.loop_detected:
            update["loop_detected"] = True
        return update


@dataclass
class ToolOutcome:
    record: dict[str, Any]
    output: dict[str, Any] | None

    @property
    def ok(self) -> bool:
        return self.record["status"] in OK_STATUSES

    @property
    def status(self) -> str:
        return str(self.record["status"])

    @property
    def error_class(self) -> str | None:
        return self.record.get("error_class")


class _Stop(Exception):
    def __init__(self, outcome: ToolOutcome) -> None:
        self.outcome = outcome


# ------------------------------------------------------------------------------------------------------ executor


class ToolExecutor:
    def __init__(
        self,
        backend: ToolBackend,
        *,
        clock: Clock,
        audit: AuditLog,
        idempotency: IdempotencyStore,
        redactor: Redactor,
        timeout_scale: float = 1.0,
        specs: dict[str, ToolSpec] | None = None,
    ) -> None:
        self.backend = backend
        self.clock = clock
        self.audit = audit
        self.idempotency = idempotency
        self.redactor = redactor
        self.timeout_scale = timeout_scale
        self.specs = specs or TOOL_SPECS

    # -------------------------------------------------------------------------------------------------- public

    def call(self, tool: str, args: dict[str, Any], ctx: ToolContext, *, fresh: bool = False) -> ToolOutcome:
        """Execute one logical call. ``fresh=True`` skips duplicate detection (step 4).

        Use ``fresh`` only to *observe the system after a change* (``verify``): a cached pre-change answer would be
        wrong there. During investigation, identical reads must be deduplicated.
        """
        started = self.clock.now()
        wall0 = time.perf_counter()
        call_id = ctx.next_call_id()
        # The pipeline below raises _Stop with a finished outcome whenever a step decides the call ends there.
        with tracing.tool_span(tool, args, ctx.node) as span:
            try:
                spec = self._lookup(tool, args, ctx, call_id, started)
                clean_args, key = self._prepare_args(spec, args, ctx, call_id, started)
                fingerprint = call_fingerprint(tool, clean_args)
                self._authorize(spec, clean_args, ctx, call_id, fingerprint, started)
                if not fresh:
                    self._check_repeat(spec, clean_args, ctx, call_id, fingerprint, started)
                self._check_budget(spec, clean_args, ctx, call_id, fingerprint, key, started)
                self._claim(spec, clean_args, ctx, call_id, fingerprint, key, started)
                raw, attempts, retries = self._attempt_loop(spec, clean_args, ctx, call_id, fingerprint, key, started)
                output = self._validate_output(spec, raw, ctx, call_id, fingerprint, key, started, attempts, retries)
                outcome = self._finish_success(
                    spec, clean_args, ctx, call_id, fingerprint, key, started, output, attempts, retries
                )
            except _Stop as stop:
                outcome = stop.outcome
            tracing.set_outputs(span, {"status": outcome.status, "output": outcome.output})
        metrics.TOOL_CALLS.labels(tool, outcome.status).inc()
        metrics.TOOL_LATENCY.labels(tool).observe(time.perf_counter() - wall0)
        return outcome

    # -------------------------------------------------------------------------------------------------- steps

    def _lookup(self, tool: str, args: dict[str, Any], ctx: ToolContext, call_id: str, started: datetime) -> ToolSpec:
        spec = self.specs.get(tool)
        if spec is None:
            self._audit(ctx, f"{call_id}:denied", "tool.denied", {"tool": tool, "reason": "unknown tool"})
            raise _Stop(
                self._record(
                    ctx,
                    call_id,
                    tool,
                    "read",
                    args,
                    "-",
                    None,
                    "denied",
                    started,
                    error_class="not_allowed",
                    error_message=f"unknown tool {tool!r}",
                )
            )
        return spec

    def _prepare_args(
        self, spec: ToolSpec, args: dict[str, Any], ctx: ToolContext, call_id: str, started: datetime
    ) -> tuple[dict[str, Any], str | None]:
        """Inject the derived idempotency key (writes) and validate against the input model."""
        prepared = dict(args)
        key = None
        if spec.requires_idempotency_key:
            key = derive_idempotency_key(ctx.tenant_id, ctx.incident_id, spec.name, prepared)
            prepared["idempotency_key"] = key  # a caller-supplied key is ignored: keys are always derived
        try:
            validated = spec.input_model.model_validate(prepared)
        except ValidationError as exc:
            message = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()[:5])
            raise _Stop(
                self._record(
                    ctx,
                    call_id,
                    spec.name,
                    spec.access,
                    args,
                    call_fingerprint(spec.name, args),
                    key,
                    "invalid_arguments",
                    started,
                    error_class="invalid_arguments",
                    error_message=message,
                )
            ) from None
        return validated.model_dump(mode="json"), key

    def _authorize(
        self, spec: ToolSpec, args: dict[str, Any], ctx: ToolContext, call_id: str, fp: str, started: datetime
    ) -> None:
        target = args.get(spec.target_service_arg) if spec.target_service_arg else None
        if has_permission(ctx.permissions, spec.permission, target):
            return
        self._audit(
            ctx,
            f"{call_id}:denied",
            "tool.denied",
            {"tool": spec.name, "permission": spec.permission, "target": target},
        )
        raise _Stop(
            self._record(
                ctx,
                call_id,
                spec.name,
                spec.access,
                args,
                fp,
                args.get("idempotency_key"),
                "denied",
                started,
                error_class="not_allowed",
                error_message=f"agent lacks permission {spec.permission}" + (f" on {target}" if target else ""),
            )
        )

    def _check_repeat(
        self, spec: ToolSpec, args: dict[str, Any], ctx: ToolContext, call_id: str, fp: str, started: datetime
    ) -> None:
        """Duplicate-call and loop detection for reads (docs/adr/0009).

        * ``n`` earlier calls with this fingerprint and ``n + 1 >= loop_repeat_threshold`` → block, loop detected.
        * otherwise, if one of them succeeded → return its result without contacting the target.
        Writes are protected by idempotency instead (step 6).
        """
        if spec.access != "read":
            return
        previous = [c for c in ctx.all_calls() if c["fingerprint"] == fp]
        if not previous:
            return
        signal = {
            "kind": "duplicate_call",
            "tool": spec.name,
            "fingerprint": fp,
            "count": len(previous) + 1,
            "node": ctx.node,
        }
        ctx.loop_signals.append(signal)
        if len(previous) + 1 >= ctx.limits.loop_repeat_threshold:
            ctx.loop_detected = True
            metrics.LOOPS.labels("duplicate_call").inc()
            self._audit(ctx, f"{call_id}:loop", "loop.detected", signal)
            raise _Stop(
                self._record(
                    ctx,
                    call_id,
                    spec.name,
                    spec.access,
                    args,
                    fp,
                    None,
                    "blocked_loop",
                    started,
                    error_class="loop_detected",
                    error_message=f"{spec.name} requested {len(previous) + 1} times with same args",
                )
            )
        original = next((c for c in previous if c["status"] in OK_STATUSES), None)
        if original is None:
            return  # earlier attempts failed: executing again is legitimate (it still counts toward the loop limit)
        source_id = original.get("replay_of") or original["call_id"]
        output = ctx.result_of(source_id)
        self._audit(ctx, f"{call_id}:dedup", "tool.deduplicated", {"tool": spec.name, "replay_of": source_id})
        raise _Stop(
            self._record(
                ctx,
                call_id,
                spec.name,
                spec.access,
                args,
                fp,
                None,
                "deduplicated",
                started,
                replay_of=source_id,
                output=output,
            )
        )

    def _check_budget(
        self,
        spec: ToolSpec,
        args: dict[str, Any],
        ctx: ToolContext,
        call_id: str,
        fp: str,
        key: str | None,
        started: datetime,
    ) -> None:
        used = ctx.prior_tool_call_count + ctx.executed
        reason = None
        if used >= ctx.limits.max_tool_calls:
            reason = f"max_tool_calls ({ctx.limits.max_tool_calls}) reached"
        elif self.clock.now() >= parse_iso(ctx.limits.deadline_at):
            reason = "run deadline reached"
        if reason:
            self._audit(ctx, f"{call_id}:budget", "budget.exhausted", {"tool": spec.name, "reason": reason})
            raise _Stop(
                self._record(
                    ctx,
                    call_id,
                    spec.name,
                    spec.access,
                    args,
                    fp,
                    key,
                    "blocked_budget",
                    started,
                    error_class="budget_exhausted",
                    error_message=reason,
                )
            )

    def _claim(
        self,
        spec: ToolSpec,
        args: dict[str, Any],
        ctx: ToolContext,
        call_id: str,
        fp: str,
        key: str | None,
        started: datetime,
    ) -> None:
        if key is None:
            return
        status, stored = self.idempotency.claim(
            key, tenant_id=ctx.tenant_id, incident_id=ctx.incident_id, tool=spec.name
        )
        if status == "completed":
            self._audit(ctx, f"{call_id}:replay", "tool.idempotent_replay", {"tool": spec.name, "key": key})
            raise _Stop(
                self._record(
                    ctx, call_id, spec.name, spec.access, args, fp, key, "idempotent_replay", started, output=stored
                )
            )
        if status == "in_progress":
            log.info("re-sending %s with existing idempotency key (previous attempt unfinished)", spec.name)

    def _attempt_loop(
        self,
        spec: ToolSpec,
        args: dict[str, Any],
        ctx: ToolContext,
        call_id: str,
        fp: str,
        key: str | None,
        started: datetime,
    ) -> tuple[dict[str, Any], int, int]:
        """Attempt → on failure classify → consult the retry rule → back off → attempt again.

        The jitter generator is seeded from the fingerprint so replaying a scenario gives identical delays.
        """
        rng = random.Random(int(fp[:8], 16))  # noqa: S311 - jitter, not a secret
        attempt = 0
        retries = 0
        ctx.executed += 1  # counts against max_tool_calls once per logical call, not per attempt
        while True:
            attempt += 1
            try:
                return self._attempt(spec, ctx.tenant_id, args, key), attempt, retries
            except ToolError as exc:
                error: ToolError = exc
            except Exception as exc:  # anything untyped is "unknown" and never retried
                error = ToolError(f"{type(exc).__name__}: {exc}")
            self._audit(
                ctx,
                f"{call_id}:a{attempt}",
                "tool.attempt_failed",
                {
                    "tool": spec.name,
                    "attempt": attempt,
                    "error_class": error.error_class,
                    "message": self.redactor.text(str(error))[:300],
                },
            )
            rule = rule_for(spec.retry_profile, error.error_class)
            stop_reason = None
            if attempt >= rule.max_attempts:
                stop_reason = "max attempts" if rule.max_attempts > 1 else "not retryable"
            else:
                delay = backoff_delay(attempt, rng, error.retry_after_s, rule)
                if ctx.prior_retry_count + ctx.retries + 1 > ctx.limits.max_total_retries:
                    stop_reason = "retry budget exhausted"
                elif (self.clock.now().timestamp() + delay) > parse_iso(ctx.limits.deadline_at).timestamp():
                    stop_reason = "retry would cross the run deadline"
            if stop_reason:
                raise _Stop(
                    self._failure(spec, args, ctx, call_id, fp, key, started, error, attempt, retries, stop_reason)
                )
            metrics.TOOL_RETRIES.labels(spec.name, error.error_class).inc()
            self.clock.sleep(delay)
            retries += 1
            ctx.retries += 1

    def _attempt(self, spec: ToolSpec, tenant_id: str, args: dict[str, Any], key: str | None) -> dict[str, Any]:
        """One attempt with a hard timeout enforced from the outside (a worker thread + ``future.result(timeout)``)."""
        timeout = spec.timeout_s * self.timeout_scale
        cancel = threading.Event()
        # Run the attempt in a copy of the caller's context so tracing spans opened by the backend (e.g. the runbook
        # retriever) attach to the current trace instead of starting a new one on the worker thread.
        context = contextvars.copy_context()
        future = _POOL.submit(
            context.run, self.backend.invoke, spec.name, tenant_id, args, idempotency_key=key, cancel=cancel
        )
        try:
            return future.result(timeout=timeout)
        except cf.TimeoutError:
            cancel.set()
            self.clock.advance(timeout)  # on the virtual clock, waiting for the timeout took ``timeout`` seconds
            raise ToolTimeout(f"{spec.name} exceeded {timeout:.2f}s") from None

    def _validate_output(
        self,
        spec: ToolSpec,
        raw: dict[str, Any],
        ctx: ToolContext,
        call_id: str,
        fp: str,
        key: str | None,
        started: datetime,
        attempts: int,
        retries: int,
    ) -> dict[str, Any]:
        try:
            output = spec.output_model.model_validate(raw).model_dump(mode="json")
        except ValidationError as exc:
            error = ToolError(f"output does not match {spec.output_model.__name__}: {exc.error_count()} errors")
            error.error_class = "output_contract"
            raise _Stop(
                self._failure(spec, raw, ctx, call_id, fp, key, started, error, attempts, retries, "invalid output")
            ) from None
        return self.redactor.value(output)

    def _finish_success(
        self,
        spec: ToolSpec,
        args: dict[str, Any],
        ctx: ToolContext,
        call_id: str,
        fp: str,
        key: str | None,
        started: datetime,
        output: dict[str, Any],
        attempts: int,
        retries: int,
    ) -> ToolOutcome:
        if key is not None:
            self.idempotency.complete(key, output)
        self._audit(
            ctx,
            f"{call_id}:ok",
            "tool.called",
            {
                "tool": spec.name,
                "access": spec.access,
                "args": self._audit_args(args),
                "attempts": attempts,
                "status": "succeeded",
            },
        )
        return self._record(
            ctx,
            call_id,
            spec.name,
            spec.access,
            args,
            fp,
            key,
            "succeeded",
            started,
            attempts=attempts,
            retries=retries,
            output=output,
        )

    # -------------------------------------------------------------------------------------------------- helpers

    def _failure(
        self,
        spec: ToolSpec,
        args: dict[str, Any],
        ctx: ToolContext,
        call_id: str,
        fp: str,
        key: str | None,
        started: datetime,
        error: ToolError,
        attempts: int,
        retries: int,
        stop_reason: str,
    ) -> ToolOutcome:
        # A write that timed out (or hit a transient error) may have been applied: its outcome is *unknown*. Its
        # idempotency record stays "in_progress" so a later call re-sends the same key. Definite failures release it.
        ambiguous = spec.access == "write" and error.error_class in {"timeout", "transient"}
        if key is not None and not ambiguous:
            self.idempotency.fail(key)
        status = "unknown" if ambiguous else "failed"
        message = f"{self.redactor.text(str(error))[:300]} ({stop_reason})"
        self._audit(
            ctx,
            f"{call_id}:fail",
            "tool.called",
            {
                "tool": spec.name,
                "access": spec.access,
                "args": self._audit_args(args),
                "attempts": attempts,
                "status": status,
                "error_class": error.error_class,
                "stop_reason": stop_reason,
            },
        )
        if stop_reason in {"retry budget exhausted", "retry would cross the run deadline"}:
            self._audit(ctx, f"{call_id}:budget", "budget.exhausted", {"tool": spec.name, "reason": stop_reason})
        return self._record(
            ctx,
            call_id,
            spec.name,
            spec.access,
            args,
            fp,
            key,
            status,
            started,
            attempts=attempts,
            retries=retries,
            error_class=error.error_class,
            error_message=message,
        )

    def _record(
        self,
        ctx: ToolContext,
        call_id: str,
        tool: str,
        access: str,
        args: dict[str, Any],
        fp: str,
        key: str | None,
        status: str,
        started: datetime,
        *,
        attempts: int = 0,
        retries: int = 0,
        error_class: str | None = None,
        error_message: str | None = None,
        replay_of: str | None = None,
        output: dict[str, Any] | None = None,
    ) -> ToolOutcome:
        finished = self.clock.now()
        record = dump(
            ToolCallRecord(
                call_id=call_id,
                node=ctx.node,
                tool=tool,
                access="write" if access == "write" else "read",
                args=self.redactor.value(args),
                fingerprint=fp,
                idempotency_key=key,
                status=status,  # type: ignore[arg-type]
                attempts=attempts,
                retries=retries,
                error_class=error_class,
                error_message=error_message,
                latency_ms=round((finished - started).total_seconds() * 1000, 1),
                started_at=iso(started),
                finished_at=iso(finished),
                replay_of=replay_of,
            )
        )
        ctx.new_calls.append(record)
        if output is not None and status in OK_STATUSES:
            ctx.new_results.append(dump(ToolResultRecord(call_id=call_id, tool=tool, output=output)))
        return ToolOutcome(record=record, output=output if status in OK_STATUSES else None)

    @staticmethod
    def _audit_args(args: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in args.items() if k not in {"description"}}

    def _audit(self, ctx: ToolContext, event_id: str, event_type: str, payload: dict[str, Any]) -> None:
        self.audit.append(
            tenant_id=ctx.tenant_id,
            incident_id=ctx.incident_id,
            event_id=event_id,
            event_type=event_type,
            actor=f"agent:{ctx.node}",
            at=self.clock.now(),
            payload=self.redactor.value(payload),
        )
