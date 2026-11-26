"""ClaudeReasoner with a fake Anthropic client: request shape, cost, refusal, and a full scenario through it.

No network and no API key: the fake client answers with what the heuristic reasoner would say, re-encoded the way the
structured-output schema requires (free-form ``args`` objects as JSON strings).
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from agentops_commander.reasoning.claude import ClaudeReasoner, llm_schema
from agentops_commander.reasoning.heuristic import HeuristicReasoner


def _encode_args(value):
    if isinstance(value, dict):
        return {
            k: (json.dumps(v) if k == "args" and isinstance(v, dict) else _encode_args(v)) for k, v in value.items()
        }
    if isinstance(value, list):
        return [_encode_args(v) for v in value]
    return value


class FakeMessages:
    def __init__(self, stop_reason="end_turn"):
        self.calls = []
        self.heuristic = HeuristicReasoner()
        self.stop_reason = stop_reason
        self.pending = None  # (task, prompt, schema) set by FakeClaude before each call

    def create(self, **kwargs):
        self.calls.append(kwargs)
        task, prompt, schema = self.pending
        text = json.dumps(_encode_args(json.loads(self.heuristic.complete(task, prompt, schema).text)))
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=text)],
            model=kwargs["model"],
            usage=SimpleNamespace(input_tokens=1000, output_tokens=200),
            stop_reason=self.stop_reason,
        )


class FakeClaude(ClaudeReasoner):
    """Passes the structured context to the fake client (a real model reads the prompt text instead)."""

    def __init__(self, **kw):
        self.fake = FakeMessages(**kw)
        super().__init__(
            model="claude-opus-5-5", effort="low", client=SimpleNamespace(beta=SimpleNamespace(messages=self.fake))
        )

    def complete(self, task, prompt, schema):
        self.fake.pending = (task, prompt, schema)
        return super().complete(task, prompt, schema)


def test_request_shape_and_cost(walker):
    from agentops_commander.domain import ClassificationOutput
    from agentops_commander.reasoning.prompts import classify_prompt

    w = walker("bad_deploy")
    w.run("ingest_alert")
    r = FakeClaude()
    prompt = classify_prompt(w.state["alert"], {"checkout-api": {"kind": "api", "tier": 1, "depends_on": []}})
    prompt.feedback.append("confidence: must be <= 1")
    c = r.complete("classify", prompt, ClassificationOutput)
    call = r.fake.calls[0]
    assert call["model"] == "claude-opus-5-5" and call["output_config"]["effort"] == "low"
    assert call["output_config"]["format"] == {"type": "json_schema", "schema": llm_schema(ClassificationOutput)}
    assert call["betas"] == ["server-side-fallback-2026-07-01"] and call["fallbacks"] == "default"
    assert "rejected by the validator" in call["messages"][0]["content"]
    assert c.cost_usd == round((1000 * 4.0 + 200 * 20.0) / 1e6, 6) and not c.refused


def test_refusal_is_reported():
    from agentops_commander.domain import ClassificationOutput
    from agentops_commander.reasoning.base import Prompt

    r = FakeClaude(stop_reason="refusal")
    alert = {
        "title": "t",
        "description": "d",
        "service": "checkout-api",
        "metric": "http_5xx_rate",
        "value": 12.0,
        "labels": {},
    }
    prompt = Prompt(
        "s", "u", context={"alert": alert, "services": {"checkout-api": {"kind": "api", "tier": 1, "depends_on": []}}}
    )
    assert r.complete("classify", prompt, ClassificationOutput).refused


def test_full_scenario_through_claude_code_path(static):
    """End to end with the Claude reasoner class: args come back as JSON strings and are decoded before validation."""
    from agentops_commander.simulator.runner import run_scenario
    from agentops_commander.simulator.scenarios import SCENARIOS

    reasoner = FakeClaude()
    run = run_scenario(SCENARIOS["bad_deploy_rollback"], static=static, base_reasoner=reasoner)
    assert run.check() == []
    usage = run.state["llm_usage"]
    assert {u["reasoner"] for u in usage} == {"claude"} and run.state["cost_usd"] > 0
    assert isinstance(run.state["proposed_action"]["args"], dict)
