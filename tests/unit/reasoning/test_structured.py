from __future__ import annotations

import json

import pytest

from agentops_commander.domain import AnalysisOutput, ClassificationOutput
from agentops_commander.errors import StructuredOutputError
from agentops_commander.reasoning.base import Completion, Prompt
from agentops_commander.reasoning.structured import decode_string_objects, extract_json, generate_structured

GOOD = {"incident_type": "api_error_rate", "affected_services": ["checkout-api"], "confidence": 0.9, "summary": "5xx"}


class Script:
    name = "script"

    def __init__(self, *texts, refused=False):
        self.texts = list(texts)
        self.refused = refused
        self.prompts = []

    def complete(self, task, prompt, schema):
        self.prompts.append(list(prompt.feedback))
        return Completion(
            self.texts.pop(0), "m", input_tokens=10, output_tokens=5, cost_usd=0.001, refused=self.refused
        )


def test_extract_json_tolerates_fences_and_prose():
    assert extract_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert extract_json('Here you go: {"a": {"b": 2}} done.') == {"a": {"b": 2}}
    with pytest.raises(json.JSONDecodeError):
        extract_json("no json here")


def test_decode_string_objects_only_touches_args():
    v = {"proposed_action": {"args": '{"service": "x"}', "rationale": '{"keep": 1}'}, "list": [{"args": ""}]}
    out = decode_string_objects(v)
    assert out["proposed_action"]["args"] == {"service": "x"}
    assert out["proposed_action"]["rationale"] == '{"keep": 1}'
    assert out["list"][0]["args"] == {}


def test_valid_first_time():
    model, usage = generate_structured(
        Script(json.dumps(GOOD)), "classify", Prompt("s", "u"), ClassificationOutput, node="classify", max_retries=2
    )
    assert model.incident_type == "api_error_rate" and usage.attempts == 1


def test_regenerates_with_feedback_and_sums_usage():
    r = Script("not json", json.dumps({**GOOD, "confidence": 3}), json.dumps(GOOD))
    model, usage = generate_structured(
        r, "classify", Prompt("s", "u"), ClassificationOutput, node="classify", max_retries=2
    )
    assert usage.attempts == 3 and usage.input_tokens == 30 and usage.cost_usd == pytest.approx(0.003)
    assert r.prompts[0] == [] and len(r.prompts[2]) == 2 and "confidence" in r.prompts[2][1]


def test_gives_up_after_max_retries():
    with pytest.raises(StructuredOutputError) as exc:
        generate_structured(
            Script("x", "y", "z"), "classify", Prompt("s", "u"), ClassificationOutput, node="classify", max_retries=2
        )
    assert exc.value.attempts == 3 and exc.value.last_output == "z"


def test_refusal_is_invalid():
    with pytest.raises(StructuredOutputError):
        generate_structured(
            Script(json.dumps(GOOD), refused=True),
            "classify",
            Prompt("s", "u"),
            ClassificationOutput,
            node="classify",
            max_retries=0,
        )


def test_extra_fields_rejected():
    bad = {"hypotheses": [], "proposed_action": None, "escalate": False, "summary": "s", "execute_now": True}
    with pytest.raises(StructuredOutputError):
        generate_structured(
            Script(json.dumps(bad)), "analyze", Prompt("s", "u"), AnalysisOutput, node="analyze", max_retries=0
        )
