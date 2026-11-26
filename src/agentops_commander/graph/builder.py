"""Wire nodes and edges into a LangGraph ``StateGraph`` (diagram: docs/architecture.md §3).

Reading guide:

* ``add_node(name, fn)`` registers a node. ``fn`` is the node function with ``deps`` bound by ``functools.partial``
  and wrapped by ``node_guard`` (step counting + safe handling of unexpected errors).
* ``add_edge(a, b)`` is an unconditional edge.
* ``add_conditional_edges(a, router, [targets])`` calls ``router(state)`` after ``a`` and follows the returned name.
* ``compile(checkpointer=...)`` produces the runnable graph. With a checkpointer, every step is persisted under the
  ``thread_id`` passed in ``config["configurable"]``.
"""

from __future__ import annotations

from functools import partial
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph

from agentops_commander.graph import routing
from agentops_commander.graph.deps import AgentDeps
from agentops_commander.graph.guards import node_guard
from agentops_commander.graph.nodes import action, analyze, closing, decision, intake, runbook, telemetry
from agentops_commander.graph.state import IncidentState

NODES: dict[str, Any] = {
    "ingest_alert": intake.ingest_alert,
    "request_info": intake.request_info,
    "classify": intake.classify,
    "collect_metrics": telemetry.collect_metrics,
    "search_logs": telemetry.search_logs,
    "investigate_dependencies": telemetry.investigate_dependencies,
    "retrieve_runbook": runbook.retrieve_runbook,
    "analyze": analyze.analyze,
    "follow_up": telemetry.follow_up,
    "policy_gate": decision.policy_gate,
    "request_approval": decision.request_approval,
    "await_approval": decision.await_approval,
    "execute_action": action.execute_action,
    "verify": action.verify,
    "compensate": action.compensate,
    "escalate": closing.escalate,
    "report": closing.report,
}

# Linear steps of the investigation: each goes to the next one unless the guard says escalate.
LINEAR = [
    ("classify", "collect_metrics"),
    ("collect_metrics", "search_logs"),
    ("search_logs", "investigate_dependencies"),
    ("investigate_dependencies", "retrieve_runbook"),
    ("retrieve_runbook", "analyze"),
    ("follow_up", "analyze"),
]


def build_graph(deps: AgentDeps, checkpointer: BaseCheckpointSaver | None = None):  # type: ignore[no-untyped-def]
    g: StateGraph = StateGraph(IncidentState)
    for name, fn in NODES.items():
        # LangGraph's overloads cannot express a partial-wrapped callable; the runtime contract is state → update.
        g.add_node(name, node_guard(name, partial(fn, deps=deps), deps.clock))  # type: ignore[call-overload]

    clock = deps.clock

    def bind(router):  # type: ignore[no-untyped-def]
        """Give a router access to the clock (deadline checks) while keeping the ``router(state)`` signature."""
        return partial(router, clock=clock)

    g.add_edge(START, "ingest_alert")
    g.add_conditional_edges("ingest_alert", bind(routing.after_ingest), ["request_info", "classify", "escalate"])
    g.add_edge("request_info", "ingest_alert")
    for src, dst in LINEAR:
        g.add_conditional_edges(src, bind(routing.guarded(dst)), [dst, "escalate"])
    g.add_conditional_edges("analyze", bind(routing.after_analyze), ["follow_up", "policy_gate", "escalate"])
    g.add_conditional_edges(
        "policy_gate", bind(routing.after_policy), ["execute_action", "request_approval", "escalate"]
    )
    g.add_edge("request_approval", "await_approval")
    g.add_conditional_edges("await_approval", bind(routing.after_approval), ["execute_action", "escalate"])
    g.add_conditional_edges("execute_action", bind(routing.after_execute), ["verify", "escalate"])
    g.add_conditional_edges("verify", bind(routing.after_verify), ["report", "compensate", "escalate"])
    g.add_edge("compensate", "escalate")
    g.add_edge("escalate", "report")
    g.add_edge("report", END)
    return g.compile(checkpointer=checkpointer)
