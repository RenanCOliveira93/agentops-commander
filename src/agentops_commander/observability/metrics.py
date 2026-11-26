"""Prometheus metrics, exposed by the API on ``/metrics``.

Counters are process-local (one registry per process). Label values are bounded sets (tool names, statuses, error
classes, outcomes) — never incident ids — to keep cardinality low.
"""

from __future__ import annotations

from prometheus_client import Counter, Histogram

INCIDENTS = Counter("agentops_incidents_total", "Incidents finished, by outcome", ["outcome", "reason"])
TOOL_CALLS = Counter("agentops_tool_calls_total", "Tool executor calls, by tool and final status", ["tool", "status"])
TOOL_RETRIES = Counter(
    "agentops_tool_retries_total", "Retries performed, by tool and error class", ["tool", "error_class"]
)
TOOL_LATENCY = Histogram(
    "agentops_tool_latency_seconds",
    "Executor wall time per call (including retries)",
    ["tool"],
    buckets=(0.005, 0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30),
)
NODE_LATENCY = Histogram(
    "agentops_node_latency_seconds",
    "Wall time per node execution",
    ["node"],
    buckets=(0.001, 0.005, 0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)
APPROVALS = Counter("agentops_approvals_total", "Approval decisions", ["status"])
POLICY_DECISIONS = Counter("agentops_policy_decisions_total", "Policy gate decisions", ["decision"])
LLM_TOKENS = Counter("agentops_llm_tokens_total", "Reasoner tokens", ["reasoner", "direction"])
LOOPS = Counter("agentops_loops_detected_total", "Loop detections", ["kind"])
