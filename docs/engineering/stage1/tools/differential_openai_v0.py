"""One-off differential check (S1.4): pre-refactor vs refactored OpenAI Responses v0 adapter.

Usage: python differential_openai_v0.py <path to pre-refactor adapter.py> [iterations]
Extract the old adapter with:
  git show "a0525e9b0d50f23c586d9526f8de18626a1a7fa9:./packages/providers-openai/src/\
    chaosagent_provider_openai/adapter.py"   (one line)
Compares request JSON, client options, AgentOutput and exception class/message.
"""

from __future__ import annotations

import importlib.util
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "tests" / "python"))

import _golden_cases as g  # noqa: E402
from chaosagent_agent_configurations import loads_agent_configuration  # noqa: E402
from chaosagent_agent_runtime import AgentToolSpec  # noqa: E402
from chaosagent_provider_openai import OpenAIResponsesAdapter as NewAdapter  # noqa: E402


def load_old(path: str) -> type:
    spec = importlib.util.spec_from_file_location("old_openai_adapter", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.OpenAIResponsesAdapter


def run(adapter_cls: type, config: object, context: object, response: object) -> object:
    client = g.FakeResponsesClient(response)
    try:
        output = adapter_cls(config, client=client).invoke(context)
        result: object = ("output", g.output_document(output))
    except Exception as error:  # noqa: BLE001
        result = ("error", type(error).__name__, str(error))
    return json.loads(
        json.dumps(
            [result, client.responses.requests, client.options], sort_keys=True, default=g._jsonable
        )
    )


SCHEMAS = [
    {
        "type": "object",
        "properties": {"a": {"type": "string"}},
        "required": ["a"],
        "additionalProperties": False,
    },
    {
        "type": "object",
        "properties": {"a": {"type": "string", "oneOf": []}},
        "required": ["a"],
        "additionalProperties": False,
    },
    {
        "type": "object",
        "properties": {"a": {"type": "string"}},
        "required": [],
        "additionalProperties": False,
    },
    {
        "type": "object",
        "properties": {"a": {"enum": ["x", "y"]}},
        "required": ["a"],
        "additionalProperties": False,
    },
    {
        "type": "object",
        "properties": {"a": {"enum": [1, 2]}},
        "required": ["a"],
        "additionalProperties": False,
    },
    {
        "type": "object",
        "properties": {"a": {"$ref": "http://evil/x"}},
        "required": ["a"],
        "additionalProperties": False,
    },
    {
        "type": "object",
        "properties": {"a": {"anyOf": []}},
        "required": ["a"],
        "additionalProperties": False,
    },
    {"type": "array", "items": {"type": "string"}},
    {"anyOf": [{"type": "object"}]},
    {"type": "object", "properties": [], "required": [], "additionalProperties": False},
    {
        "$schema": "x",
        "title": "t",
        "type": "object",
        "properties": {"a": {"type": "string", "minLength": 1}},
        "required": ["a"],
        "additionalProperties": False,
    },
]


def main() -> int:
    old_cls = load_old(sys.argv[1])
    iterations = int(sys.argv[2]) if len(sys.argv) > 2 else 400
    rng = random.Random(20261218)
    configs = [loads_agent_configuration(json.dumps(f())) for f in g.CONFIGURATIONS.values()]
    trajectories = list(g.TRAJECTORIES.values()) + [
        ({"kind": "tool", "logical_call_id": "nope"},),
        ({"kind": "assistant", "text": "x", "tool_calls": "bad"},),
        ({"kind": "assistant", "tool_calls": [{"call_id": 1}]},),
    ]
    responses = [case.response for case in g.OPENAI_CASES]
    real_tools = list(g._tools())
    mismatches = 0
    checked = 0
    for index in range(iterations):
        tools = rng.sample(real_tools, rng.randint(0, len(real_tools)))
        if rng.random() < 0.3:
            tools.append(
                AgentToolSpec(
                    "custom.tool-x",
                    "chaosagent.tool/custom.tool-x/v0",
                    "custom",
                    rng.choice(SCHEMAS),
                )
            )
        if rng.random() < 0.05:
            tools.append(
                AgentToolSpec(
                    "custom.tool_x", "chaosagent.tool/custom.tool_x/v0", "collide", SCHEMAS[0]
                )
            )
        context = g._context(
            trajectory=rng.choice(trajectories),
            tools=tuple(tools),
            step=rng.randint(1, 9),
            wall_ms=rng.choice([0, 1, 5000, 120000]),
            steps=rng.randint(0, 9),
        )
        config = rng.choice(configs)
        response = rng.choice(responses)
        old = run(old_cls, config, context, response)
        new = run(NewAdapter, config, context, response)
        checked += 1
        if old != new:
            mismatches += 1
            print(f"MISMATCH at iteration {index}:\nOLD={old}\nNEW={new}")
            if mismatches > 3:
                break
    print(f"checked={checked} mismatches={mismatches}")
    return 1 if mismatches else 0


if __name__ == "__main__":
    raise SystemExit(main())
