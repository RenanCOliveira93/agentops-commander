"""Structured-output validation with bounded re-generation.

``generate_structured`` is the only way nodes obtain reasoner output:

    attempt 1: complete → extract JSON → decode JSON-string fields → validate with Pydantic
    invalid?   append the validation error to ``prompt.feedback`` and try again
    after 1 + max_retries attempts: raise StructuredOutputError (the node escalates)

Usage of every attempt (tokens, cost, latency) is summed: failed attempts are not free.
"""

from __future__ import annotations

import contextlib
import json
import re
import time
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from agentops_commander.domain import LLMUsage
from agentops_commander.errors import StructuredOutputError
from agentops_commander.observability import metrics
from agentops_commander.reasoning.base import Prompt, Reasoner, Task

T = TypeVar("T", bound=BaseModel)
_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


def extract_json(text: str) -> Any:
    """Parse the JSON object in ``text``; tolerate code fences and leading/trailing prose."""
    cleaned = _FENCE.sub("", text.strip())
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start == -1 or end <= start:
            raise
        return json.loads(cleaned[start : end + 1])


def decode_string_objects(value: Any) -> Any:
    """Turn ``"args": "{...}"`` back into a dict.

    JSON-schema structured outputs require every object to declare its properties, so free-form argument objects are
    sent to the model as JSON-encoded strings (see claude.py::llm_schema). Here we reverse that.
    """
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if k == "args" and isinstance(v, str):
                # If it is not valid JSON, leave the string: Pydantic will report a precise error.
                with contextlib.suppress(json.JSONDecodeError):
                    v = json.loads(v) if v.strip() else {}
            out[k] = decode_string_objects(v)
        return out
    if isinstance(value, list):
        return [decode_string_objects(v) for v in value]
    return value


def generate_structured(
    reasoner: Reasoner, task: Task, prompt: Prompt, schema: type[T], *, node: str, max_retries: int
) -> tuple[T, LLMUsage]:
    attempts = 0
    usage = LLMUsage(node=node, reasoner=reasoner.name, model="", attempts=0)
    last_text = ""
    while True:
        attempts += 1
        t0 = time.perf_counter()
        completion = reasoner.complete(task, prompt, schema)
        usage.model = completion.model
        usage.input_tokens += completion.input_tokens
        usage.output_tokens += completion.output_tokens
        usage.cost_usd = round(usage.cost_usd + completion.cost_usd, 6)
        usage.latency_ms = round(usage.latency_ms + (completion.latency_ms or (time.perf_counter() - t0) * 1000), 1)
        usage.attempts = attempts
        last_text = completion.text
        metrics.LLM_TOKENS.labels(reasoner.name, "input").inc(completion.input_tokens)
        metrics.LLM_TOKENS.labels(reasoner.name, "output").inc(completion.output_tokens)
        try:
            if completion.refused:
                raise ValueError("the model declined to answer")
            parsed = schema.model_validate(decode_string_objects(extract_json(completion.text)))
            return parsed, usage
        except (ValueError, ValidationError, json.JSONDecodeError) as exc:
            problem = _describe(exc)
            if attempts > max_retries:
                raise StructuredOutputError(
                    f"{task}: output invalid after {attempts} attempts: {problem}",
                    attempts=attempts,
                    last_output=last_text,
                ) from None
            prompt.feedback.append(problem)


def _describe(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return "; ".join(f"{'.'.join(map(str, e['loc'])) or '<root>'}: {e['msg']}" for e in exc.errors()[:6])
    return f"{type(exc).__name__}: {str(exc)[:200]}"
