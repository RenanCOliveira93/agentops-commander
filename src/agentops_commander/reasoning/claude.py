"""``ClaudeReasoner``: Anthropic Messages API with JSON-schema structured outputs.

* Model: ``AGENTOPS_CLAUDE_MODEL`` (default ``claude-opus-5-5``); effort: ``AGENTOPS_CLAUDE_EFFORT`` (default medium).
* ``output_config.format`` constrains the response to the schema. Free-form ``args`` objects are sent as
  JSON-encoded strings because the schema must declare every object's properties (see :func:`llm_schema`).
* Server-side refusal fallback is enabled (``fallbacks="default"``): if the model declines, the API re-runs the
  request on a fallback model inside the same call.
* The SDK retries 429/5xx/connection errors itself (``max_retries=3``, 120 s timeout). An error that survives those
  retries propagates out of the node and ``node_guard`` turns it into ``fatal_error`` → escalation. An *invalid*
  answer is handled one level up, by bounded re-generation in ``structured.generate_structured``.
* Cost = tokens × the price table below (USD per million tokens). Update it when prices change.

Credentials: the SDK reads ``ANTHROPIC_API_KEY`` (or an ``ant auth login`` profile) from the environment; the key
never enters graph state.
"""

from __future__ import annotations

import copy
import time
from typing import Any

from pydantic import BaseModel

from agentops_commander.reasoning.base import Completion, Prompt, Task

PRICES_PER_MTOK: dict[str, tuple[float, float]] = {
    "claude-opus-5-5": (4.00, 20.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-fable-5-2": (8.00, 40.00),
}
_UNSUPPORTED = {
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "minLength",
    "maxLength",
    "minItems",
    "maxItems",
    "pattern",
    "default",
    "title",
}


def llm_schema(model: type[BaseModel]) -> dict[str, Any]:
    """Pydantic JSON schema → strict structured-output schema.

    * inline ``$defs`` references;
    * every object: ``additionalProperties: false`` and all properties required;
    * free-form objects (``dict[str, Any]``) become JSON-encoded strings;
    * drop numeric/length constraints the structured-output grammar does not enforce — Pydantic still enforces them
      when the answer comes back.
    """
    raw = model.model_json_schema()
    defs = raw.pop("$defs", {})

    def walk(node: Any) -> Any:
        if isinstance(node, list):
            return [walk(n) for n in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            return walk(copy.deepcopy(defs[node["$ref"].split("/")[-1]]))
        node = {k: v for k, v in node.items() if k not in _UNSUPPORTED}
        if node.get("type") == "object" and "properties" not in node:
            return {"type": "string", "description": 'JSON-encoded object, e.g. {"service": "checkout-api"}'}
        if node.get("type") == "object":
            node["properties"] = {k: walk(v) for k, v in node["properties"].items()}
            node["required"] = list(node["properties"])
            node["additionalProperties"] = False
        for key in ("items", "anyOf", "allOf", "oneOf"):
            if key in node:
                node[key] = walk(node[key])
        return node

    return walk(raw)


class ClaudeReasoner:
    name = "claude"

    def __init__(self, model: str = "claude-opus-5-5", effort: str = "medium", client: Any = None) -> None:
        if client is None:
            import anthropic

            client = anthropic.Anthropic(max_retries=3, timeout=120.0)
        self.client = client
        self.model = model
        self.effort = effort

    def complete(self, task: Task, prompt: Prompt, schema: type[BaseModel]) -> Completion:
        user = prompt.user
        if prompt.feedback:
            user += "\n\nYour previous answer was rejected by the validator: " + " | ".join(prompt.feedback[-2:])
            user += "\nReturn a corrected JSON object."
        t0 = time.perf_counter()
        response = self.client.beta.messages.create(
            model=self.model,
            max_tokens=8000,
            system=prompt.system,
            messages=[{"role": "user", "content": user}],
            output_config={"effort": self.effort, "format": {"type": "json_schema", "schema": llm_schema(schema)}},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        latency_ms = (time.perf_counter() - t0) * 1000
        text = "".join(block.text for block in response.content if getattr(block, "type", "") == "text")
        usage = response.usage
        in_tok, out_tok = int(usage.input_tokens or 0), int(usage.output_tokens or 0)
        price_in, price_out = PRICES_PER_MTOK.get(response.model, PRICES_PER_MTOK.get(self.model, (0.0, 0.0)))
        return Completion(
            text=text,
            model=response.model,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=round((in_tok * price_in + out_tok * price_out) / 1_000_000, 6),
            latency_ms=round(latency_ms, 1),
            refused=response.stop_reason == "refusal",
        )
