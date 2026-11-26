"""MLflow tracing (docs/adr/0012).

Tracing is **off** unless ``MLFLOW_TRACKING_URI`` is set, so tests and CI never need a tracking server.

When on:

* ``mlflow.langchain.autolog()`` traces the LangGraph run: one span for the graph, one per node. (LangGraph has no
  separate ``mlflow.langgraph`` integration; the LangChain one covers it.)
* ``mlflow.anthropic.autolog()`` adds LLM spans (prompt, response, token usage) when the Claude reasoner is used.
* Our code adds spans that autologging cannot see: ``tool_span`` around every executor call (``TOOL``), and
  ``retriever_span`` around runbook retrieval (``RETRIEVER``).
* ``run_span`` wraps one ``invoke``/resume of a thread and sets the trace ``session_id`` to the ``thread_id`` so all
  resumes of one incident are grouped in the MLflow UI.

Everything passed to a span has already been redacted (it comes from state or from the executor's redacted output).
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

log = logging.getLogger(__name__)
_enabled = False


def tracing_enabled() -> bool:
    return _enabled


def setup_tracing(experiment: str = "agentops-commander", *, reasoner: str = "heuristic") -> bool:
    """Enable MLflow tracing if a tracking URI is configured. Returns whether tracing is on."""
    global _enabled
    uri = os.environ.get("MLFLOW_TRACKING_URI", "")
    if not uri:
        _enabled = False
        return False
    try:
        import mlflow

        mlflow.set_tracking_uri(uri)
        mlflow.set_experiment(os.environ.get("MLFLOW_EXPERIMENT_NAME", experiment))
        mlflow.langchain.autolog()
        if reasoner == "claude":
            mlflow.anthropic.autolog()
        _enabled = True
        log.info("mlflow tracing enabled", extra={"tracking_uri": uri})
    except Exception as exc:  # tracing must never break the agent
        log.warning("mlflow tracing disabled: %s", exc)
        _enabled = False
    return _enabled


@contextmanager
def _span(name: str, span_type: str, inputs: dict[str, Any]) -> Iterator[Any]:
    if not _enabled:
        yield None
        return
    import mlflow

    with mlflow.start_span(name=name, span_type=span_type) as span:
        span.set_inputs(inputs)
        yield span


@contextmanager
def tool_span(tool: str, args: dict[str, Any], node: str) -> Iterator[Any]:
    if not _enabled:
        yield None
        return
    from mlflow.entities import SpanType

    with _span(f"tool.{tool}", SpanType.TOOL, {"tool": tool, "args": args, "node": node}) as s:
        yield s


@contextmanager
def retriever_span(query: str, filters: dict[str, Any]) -> Iterator[Any]:
    if not _enabled:
        yield None
        return
    from mlflow.entities import SpanType

    with _span("runbook.retrieve", SpanType.RETRIEVER, {"query": query, "filters": filters}) as s:
        yield s


@contextmanager
def run_span(thread_id: str, tenant_id: str, kind: str) -> Iterator[Any]:
    """Outer span for one graph invocation (start or resume)."""
    if not _enabled:
        yield None
        return
    import mlflow
    from mlflow.entities import SpanType

    with _span(f"incident.{kind}", SpanType.AGENT, {"thread_id": thread_id, "kind": kind}) as s:
        mlflow.update_current_trace(session_id=thread_id, tags={"tenant_id": tenant_id, "run_kind": kind})
        yield s


def set_outputs(span: Any, outputs: Any) -> None:
    if span is not None:
        span.set_outputs(outputs)
