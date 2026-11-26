"""Guards: what every node and every conditional edge checks besides its own job.

* :func:`node_guard` wraps each node: counts the step, times it, and turns an *unexpected* exception into
  ``fatal_error`` so the run ends safely (escalate → report) instead of crashing.
* :func:`budget_exhausted` and :func:`guard_route` are called first by every router (routing.py): a fatal error, a
  detected loop or an exhausted budget sends the run to ``escalate`` whatever the node wanted.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

from langgraph.errors import GraphBubbleUp

from agentops_commander.clock import Clock, iso, parse_iso
from agentops_commander.domain import ErrorRecord, dump
from agentops_commander.errors import StructuredOutputError
from agentops_commander.observability import metrics

log = logging.getLogger(__name__)

NodeFn = Callable[[dict[str, Any]], dict[str, Any]]


def node_guard(name: str, fn: NodeFn, clock: Clock) -> NodeFn:
    """Wrap a node function.

    What passes through untouched:
      * ``GraphBubbleUp`` (includes ``GraphInterrupt``) — this is how ``interrupt()`` pauses the graph;
      * ``BaseException`` that is not ``Exception`` — e.g. ``KeyboardInterrupt`` and the simulator's
        ``SimulatedCrash``: the process really "dies" and must be resumed from the last checkpoint.

    What is converted:
      * ``StructuredOutputError`` → ``fatal_error`` with class ``structured_output_invalid``;
      * any other ``Exception`` → ``fatal_error`` with class ``unknown_error``.

    The wrapper also adds ``step_count: 1`` to every update — this is the counter ``max_steps`` is compared with.
    """

    def wrapped(state: dict[str, Any]) -> dict[str, Any]:
        t0 = time.perf_counter()
        try:
            update = fn(state) or {}
        except GraphBubbleUp:
            raise
        except StructuredOutputError as exc:
            update = _fatal(name, "structured_output_invalid", str(exc), clock)
        except Exception as exc:
            log.exception("node %s failed", name)
            update = _fatal(name, "unknown_error", f"{type(exc).__name__}: {str(exc)[:300]}", clock)
        finally:
            metrics.NODE_LATENCY.labels(name).observe(time.perf_counter() - t0)
        update["step_count"] = update.get("step_count", 0) + 1
        return update

    wrapped.__name__ = name
    wrapped.__doc__ = fn.__doc__
    return wrapped


def _fatal(node: str, error_class: str, message: str, clock: Clock) -> dict[str, Any]:
    record = dump(ErrorRecord(node=node, error_class=error_class, message=message, at=iso(clock.now())))
    return {"fatal_error": record, "errors": [record]}


def budget_exhausted(state: dict[str, Any], clock: Clock) -> str | None:
    """Return why the run is out of budget, or ``None``. Limits come from ``state["limits"]`` (frozen at start)."""
    limits = state.get("limits") or {}
    if not limits:
        return None
    if state.get("step_count", 0) >= limits["max_steps"]:
        return f"max_steps ({limits['max_steps']}) reached"
    if state.get("tool_call_count", 0) >= limits["max_tool_calls"]:
        return f"max_tool_calls ({limits['max_tool_calls']}) reached"
    if state.get("retry_count", 0) > limits["max_total_retries"]:
        return f"max_total_retries ({limits['max_total_retries']}) exceeded"
    if state.get("cost_usd", 0.0) >= limits["max_cost_usd"]:
        return f"max_cost_usd ({limits['max_cost_usd']}) reached"
    if clock.now() >= parse_iso(limits["deadline_at"]):
        return "run deadline reached"
    return None


def guard_route(state: dict[str, Any], clock: Clock) -> str | None:
    """``"escalate"`` if the run must stop investigating/acting, else ``None`` (the router decides)."""
    if state.get("fatal_error"):
        return "escalate"
    if state.get("loop_detected"):
        return "escalate"
    if budget_exhausted(state, clock):
        return "escalate"
    return None
