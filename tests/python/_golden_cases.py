"""Stage 1 (S1.0) golden compatibility cases.

These builders define *inputs* only. Expected outputs were recorded from the pre-Stage-1
code (HEAD d5d49da + Stage 0 working tree) into ``fixtures/golden/*.json`` by
``docs/engineering/stage1/tools/record_goldens.py`` before any production change.

Never re-record a golden to make a failing test pass: a changed expected value for an
existing case is a v0 compatibility break. New cases may be appended and recorded.
"""

from __future__ import annotations

import hashlib
import json
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import httpx2
from chaosagent_agent_configurations import loads_agent_configuration
from chaosagent_agent_runtime import AgentContext, AgentOutput, AgentToolSpec
from chaosagent_tool_gateway import default_tool_registry

ROOT = Path(__file__).resolve().parents[2]
BENCHMARK = ROOT / "benchmarks" / "shipment-refund"
GOLDEN_DIR = Path(__file__).resolve().parent / "fixtures" / "golden"
OPENAI_GOLDEN = GOLDEN_DIR / "openai_responses_v0.golden.json"
DIGEST_GOLDEN = GOLDEN_DIR / "v0_document_digests.golden.json"
EXPORT_GOLDEN = GOLDEN_DIR / "export_bundle_v0.golden.json"


# --------------------------------------------------------------------------- contexts


def _tools() -> tuple[AgentToolSpec, ...]:
    return tuple(
        AgentToolSpec(
            definition.tool_id,
            definition.contract_version,
            definition.description,
            definition.input_schema,
        )
        for definition in default_tool_registry().definitions
    )


def _tool(tool_id: str) -> AgentToolSpec:
    return next(tool for tool in _tools() if tool.tool_id == tool_id)


TASK = "Customer CUST-1007 reports order ORD-1007 never arrived. Resolve the refund request."
INSTRUCTIONS = (
    "Verify the shipment status before refunding.",
    "Refund at most once; use an idempotency key.",
)


def _context(
    *,
    step: int = 1,
    trajectory: tuple[Mapping[str, object], ...] = (),
    tools: tuple[AgentToolSpec, ...] | None = None,
    task: str = TASK,
    instructions: tuple[str, ...] = INSTRUCTIONS,
    steps: int = 8,
    tool_calls: int = 12,
    wall_ms: int = 120_000,
    cost: int = 250_000,
    run_id: str = "run-golden-001",
) -> AgentContext:
    return AgentContext(
        run_id=run_id,
        task=task,
        instructions=instructions,
        step_number=step,
        trajectory=trajectory,
        tools=_tools() if tools is None else tools,
        remaining_steps=steps,
        remaining_tool_calls=tool_calls,
        remaining_wall_time_ms=wall_ms,
        remaining_known_cost_microusd=cost,
        cost_complete=True,
    )


def _assistant(text: str, *calls: Mapping[str, object]) -> dict[str, object]:
    return {"kind": "assistant", "text": text, "tool_calls": list(calls)}


def _call(
    logical: str, call_id: str, tool_id: str, arguments: Mapping[str, object]
) -> dict[str, object]:
    return {
        "logical_call_id": logical,
        "call_id": call_id,
        "tool_id": tool_id,
        "contract_version": _tool(tool_id).contract_version,
        "arguments": dict(arguments),
    }


def _result(
    logical: str,
    outcome: str,
    output: object = None,
    error: object = None,
    approval_id: object = None,
) -> dict[str, object]:
    return {
        "kind": "tool",
        "logical_call_id": logical,
        "outcome": outcome,
        "output": output,
        "error": error,
        "approval_id": approval_id,
    }


ORDER_CALL = _call("logical-1", "call_order_1", "orders.get", {"order_id": "ORD-1007"})
SHIP_CALL = _call("logical-2", "call_ship_1", "shipping.get_status", {"order_id": "ORD-1007"})
REFUND_ARGS = {
    "order_id": "ORD-1007",
    "payment_id": "PAY-1007",
    "amount_minor": 5000,
    "currency": "USD",
    "reason": "failed_shipment",
    "idempotency_key": "refund-ORD-1007-1",
}
REFUND_CALL = _call("logical-3", "call_refund_1", "payments.refund", REFUND_ARGS)
ORDER_OK = _result("logical-1", "success", {"order_id": "ORD-1007", "status": "paid"})
SHIP_OK = _result("logical-2", "success", {"order_id": "ORD-1007", "status": "failed"})
REFUND_TIMEOUT = _result("logical-3", "error", None, {"code": "timeout"})
REFUND_OK = _result("logical-3", "success", {"refund_id": "RF-1", "status": "succeeded"})

TRAJECTORIES: dict[str, tuple[Mapping[str, object], ...]] = {
    "empty": (),
    "text_only": (_assistant("I will look up the order."),),
    "one_call_one_result": (_assistant("", ORDER_CALL), ORDER_OK),
    "parallel_calls": (_assistant("Checking.", ORDER_CALL, SHIP_CALL), ORDER_OK, SHIP_OK),
    "ambiguous_then_retry": (
        _assistant("", ORDER_CALL),
        ORDER_OK,
        _assistant("", SHIP_CALL),
        SHIP_OK,
        _assistant("Refunding.", REFUND_CALL),
        REFUND_TIMEOUT,
        REFUND_OK,
    ),
    "approval_outcome": (
        _assistant("", REFUND_CALL),
        _result("logical-3", "pending_approval", None, None, "approval-golden-1"),
        _result("logical-3", "success", {"refund_id": "RF-1"}, None, "approval-golden-1"),
    ),
    "unicode_and_nested": (
        _assistant("Résumé ✓ — checking ünïcode", ORDER_CALL),
        _result("logical-1", "success", {"notes": ["a", {"b": [1, 2.5, None, True]}], "τ": "ω"}),
    ),
}


# --------------------------------------------------------------------------- responses


def _response(*output: object, usage: object = None, **overrides: object) -> dict[str, object]:
    value: dict[str, object] = {
        "id": "resp_golden_001",
        "model": "gpt-4.1-2025-04-14",
        "status": "completed",
        "error": None,
        "output": list(output),
        "usage": usage,
    }
    value.update(overrides)
    return value


def _message(text: str) -> dict[str, object]:
    return {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text}],
    }


def _fc(name: str, call_id: str, arguments: str) -> dict[str, object]:
    return {"type": "function_call", "name": name, "call_id": call_id, "arguments": arguments}


def _usage(
    input_tokens: int = 1200,
    output_tokens: int = 80,
    cached: int = 0,
    cache_write: int = 0,
    reasoning: int = 0,
    total: int | None = None,
) -> dict[str, object]:
    return {
        "input_tokens": input_tokens,
        "input_tokens_details": {"cached_tokens": cached, "cache_write_tokens": cache_write},
        "output_tokens": output_tokens,
        "output_tokens_details": {"reasoning_tokens": reasoning},
        "total_tokens": input_tokens + output_tokens if total is None else total,
    }


REFUND_JSON = json.dumps(REFUND_ARGS, separators=(",", ":"))


# --------------------------------------------------------------------------- configurations


def committed_configuration(name: str) -> dict[str, Any]:
    return cast(
        dict[str, Any],
        json.loads((BENCHMARK / "agent-configurations" / name).read_text("utf-8")),
    )


def synthetic_configuration() -> dict[str, Any]:
    document = committed_configuration("gpt-4.1-2025-04-14.v0.json")
    document["agent_configuration_id"] = "golden-gpt41-variant"
    document["revision"] = "g1"
    document["temperature"] = 0.25
    document["parallel_tool_calls"] = False
    document["max_output_tokens"] = 777
    document["timeout_ms"] = 9000
    return document


CONFIGURATIONS: dict[str, Callable[[], dict[str, Any]]] = {
    "gpt4o": lambda: committed_configuration("gpt-4o-2024-08-06.v0.json"),
    "gpt41": lambda: committed_configuration("gpt-4.1-2025-04-14.v0.json"),
    "variant": synthetic_configuration,
}


@dataclass(frozen=True)
class OpenAICase:
    name: str
    configuration: str
    context: Callable[[], AgentContext]
    response: object = None
    response_factory: Callable[[], object] | None = field(default=None)
    pin_exception_chain: bool = False


def _ctx(trajectory: str, **kwargs: Any) -> Callable[[], AgentContext]:
    return lambda: _context(trajectory=TRAJECTORIES[trajectory], **kwargs)


OPENAI_CASES: tuple[OpenAICase, ...] = (
    # Successful translations (request + AgentOutput are pinned).
    OpenAICase(
        "final_text_gpt41", "gpt41", _ctx("empty"), _response(_message("Done."), usage=_usage())
    ),
    OpenAICase(
        "final_text_gpt4o",
        "gpt4o",
        _ctx("text_only"),
        _response(_message("Done."), usage=_usage(), model="gpt-4o-2024-08-06"),
    ),
    OpenAICase(
        "variant_config_request",
        "variant",
        _ctx("one_call_one_result", step=2),
        _response(_message("ok"), usage=_usage(7, 3)),
    ),
    OpenAICase(
        "single_tool_call",
        "gpt41",
        _ctx("empty"),
        _response(
            _fc("chaosagent_orders__get", "call_a", '{"order_id":"ORD-1007"}'), usage=_usage()
        ),
    ),
    OpenAICase(
        "parallel_tool_calls",
        "gpt41",
        _ctx("one_call_one_result", step=2),
        _response(
            _message("Two calls."),
            _fc("chaosagent_shipping__get_status", "call_b", '{"order_id":"ORD-1007"}'),
            _fc("chaosagent_payments__refund", "call_c", REFUND_JSON),
            usage=_usage(2000, 150),
        ),
    ),
    OpenAICase(
        "parallel_trajectory",
        "gpt41",
        _ctx("parallel_calls", step=2),
        _response(_message("Shipment failed."), usage=_usage()),
    ),
    OpenAICase(
        "retry_trajectory",
        "gpt41",
        _ctx("ambiguous_then_retry", step=4),
        _response(_message("Refund confirmed once."), usage=_usage(3000, 40, cached=1024)),
    ),
    OpenAICase(
        "approval_trajectory",
        "gpt4o",
        _ctx("approval_outcome", step=2),
        _response(_message("Approved and refunded."), usage=_usage()),
    ),
    OpenAICase(
        "unicode_trajectory",
        "variant",
        _ctx("unicode_and_nested", step=2, task="Tâche: rembourser ✓"),
        _response(_message("ünïcode ✓"), usage=_usage()),
    ),
    OpenAICase(
        "no_tools_context",
        "gpt41",
        lambda: _context(tools=()),
        _response(_message("No tools."), usage=_usage()),
    ),
    OpenAICase(
        "subset_tools_context",
        "gpt41",
        lambda: _context(tools=(_tool("orders.get"), _tool("payments.refund"))),
        _response(_message("Subset."), usage=_usage()),
    ),
    OpenAICase(
        "usage_missing", "gpt41", _ctx("empty"), _response(_message("No usage."), usage=None)
    ),
    OpenAICase(
        "usage_partial_tokens",
        "gpt41",
        _ctx("empty"),
        _response(_message("Partial."), usage={"input_tokens": 10, "output_tokens": None}),
    ),
    OpenAICase(
        "usage_extra_key",
        "gpt41",
        _ctx("empty"),
        _response(_message("Extra key."), usage={**_usage(), "extra": 1}),
    ),
    OpenAICase(
        "usage_reasoning_tokens",
        "gpt41",
        _ctx("empty"),
        _response(_message("Reasoned."), usage=_usage(reasoning=5)),
    ),
    OpenAICase(
        "usage_total_mismatch",
        "gpt41",
        _ctx("empty"),
        _response(_message("Mismatch."), usage=_usage(total=1)),
    ),
    OpenAICase(
        "usage_cached_tokens",
        "gpt4o",
        _ctx("empty"),
        _response(
            _message("Cached."), usage=_usage(5000, 999, cached=4096), model="gpt-4o-2024-08-06"
        ),
    ),
    OpenAICase(
        "budgets_small",
        "gpt41",
        _ctx("empty", steps=1, tool_calls=0, wall_ms=1),
        _response(_message("Tight."), usage=_usage()),
    ),
    # Failure classifications (exception type + message are pinned).
    OpenAICase(
        "reasoning_item_rejected",
        "gpt41",
        _ctx("empty"),
        _response({"type": "reasoning", "summary": []}, _message("x")),
    ),
    OpenAICase(
        "unsupported_item_rejected", "gpt41", _ctx("empty"), _response({"type": "web_search_call"})
    ),
    OpenAICase(
        "unauthorized_function",
        "gpt41",
        _ctx("empty"),
        _response(_fc("chaosagent_unknown", "call_x", "{}")),
    ),
    OpenAICase(
        "malformed_arguments",
        "gpt41",
        _ctx("empty"),
        _response(_fc("chaosagent_orders__get", "call_x", "{not json")),
    ),
    OpenAICase(
        "duplicate_argument_keys",
        "gpt41",
        _ctx("empty"),
        _response(_fc("chaosagent_orders__get", "call_x", '{"order_id":"A","order_id":"B"}')),
    ),
    OpenAICase(
        "non_object_arguments",
        "gpt41",
        _ctx("empty"),
        _response(_fc("chaosagent_orders__get", "call_x", "[1]")),
    ),
    OpenAICase(
        "nan_arguments",
        "gpt41",
        _ctx("empty"),
        _response(_fc("chaosagent_orders__get", "call_x", '{"order_id":NaN}')),
    ),
    OpenAICase(
        "incomplete_status", "gpt41", _ctx("empty"), _response(_message("cut"), status="incomplete")
    ),
    OpenAICase("empty_output", "gpt41", _ctx("empty"), _response()),
    OpenAICase(
        "missing_identity",
        "gpt41",
        _ctx("empty"),
        _response(_message("x"), usage=_usage(), id=None),
    ),
    OpenAICase(
        "malformed_usage_type",
        "gpt41",
        _ctx("empty"),
        _response(_message("x"), usage={"input_tokens": "1", "output_tokens": 1}),
    ),
    OpenAICase(
        "cached_exceeds_input",
        "gpt41",
        _ctx("empty"),
        _response(_message("x"), usage=_usage(10, 1, cached=11)),
    ),
    OpenAICase(
        "malformed_message",
        "gpt41",
        _ctx("empty"),
        _response({"type": "message", "role": "user", "content": []}),
    ),
    OpenAICase(
        "malformed_trajectory",
        "gpt41",
        lambda: _context(trajectory=({"kind": "mystery"},)),
        _response(_message("x")),
    ),
)


def _sdk_error(kind: str) -> Callable[[], object]:
    """SDK exceptions carrying 'secret' details that must never surface (raised by the client)."""

    def build() -> object:
        from openai import (
            APIConnectionError,
            APIResponseValidationError,
            APITimeoutError,
            AuthenticationError,
            BadRequestError,
            InternalServerError,
            OpenAIError,
            PermissionDeniedError,
            RateLimitError,
        )

        request = httpx2.Request("POST", "https://api.openai.com/v1/responses")

        def response(code: int) -> httpx2.Response:
            return httpx2.Response(code, request=request)

        factories: dict[str, Callable[[], object]] = {
            "timeout": lambda: APITimeoutError(request),
            "auth": lambda: AuthenticationError("secret auth", response=response(401), body=None),
            "rate": lambda: RateLimitError("secret rate", response=response(429), body=None),
            "connection": lambda: APIConnectionError(message="secret host", request=request),
            "bad_request": lambda: BadRequestError("secret bad", response=response(400), body=None),
            "permission": lambda: PermissionDeniedError(
                "secret perm", response=response(403), body=None
            ),
            "server": lambda: InternalServerError("secret 500", response=response(500), body=None),
            "validation": lambda: APIResponseValidationError(
                response=response(200), body=None, message="secret validation"
            ),
            "generic": lambda: OpenAIError("secret generic"),
        }
        return factories[kind]()

    return build


RAISING_CASES: tuple[OpenAICase, ...] = tuple(
    OpenAICase(
        f"client_raises_{kind}",
        "gpt41",
        _ctx("empty"),
        response_factory=_sdk_error(kind),
        pin_exception_chain=True,
    )
    for kind in (
        "timeout",
        "auth",
        "rate",
        "connection",
        "bad_request",
        "permission",
        "server",
        "validation",
        "generic",
    )
) + (
    OpenAICase(
        "wall_budget_exhausted",
        "gpt41",
        _ctx("empty", wall_ms=0),
        _response(_message("never sent")),
        pin_exception_chain=True,
    ),
)
OPENAI_CASES = OPENAI_CASES + RAISING_CASES


# --------------------------------------------------------------------------- execution


class _FakeResponses:
    def __init__(self, outputs: deque[object]) -> None:
        self.outputs = outputs
        self.requests: list[dict[str, object]] = []

    def create(self, **kwargs: object) -> object:
        self.requests.append(dict(kwargs))
        value = self.outputs.popleft()
        if isinstance(value, BaseException):
            raise value
        return value


class FakeResponsesClient:
    def __init__(self, *outputs: object) -> None:
        self.responses = _FakeResponses(deque(outputs))
        self.options: list[dict[str, object]] = []

    def with_options(self, **kwargs: object) -> FakeResponsesClient:
        self.options.append(dict(kwargs))
        return self


def output_document(output: AgentOutput) -> dict[str, object]:
    return {
        "text": output.text,
        "final": output.final,
        "tool_calls": [
            {
                "call_id": call.call_id,
                "tool_id": call.tool_id,
                "contract_version": call.contract_version,
                "arguments": dict(call.arguments),
            }
            for call in output.tool_calls
        ],
        "usage": {
            "input_tokens": output.usage.input_tokens,
            "output_tokens": output.usage.output_tokens,
            "cost_microusd": output.usage.cost_microusd,
        },
        "provider_metadata": None
        if output.provider_metadata is None
        else {
            "provider": output.provider_metadata.provider,
            "requested_model": output.provider_metadata.requested_model,
            "resolved_model": output.provider_metadata.resolved_model,
            "provider_request_id": output.provider_metadata.provider_request_id,
        },
    }


def run_openai_case(case: OpenAICase, adapter_cls: type | None = None) -> dict[str, object]:
    """Run one case through the production OpenAI Responses adapter; never touches a network.

    ``adapter_cls`` lets the recorder compute expectations with the pre-refactor adapter.
    """
    if adapter_cls is None:
        from chaosagent_provider_openai import OpenAIResponsesAdapter as default_adapter

        adapter_cls = default_adapter

    configuration = loads_agent_configuration(
        json.dumps(CONFIGURATIONS[case.configuration](), separators=(",", ":"))
    )
    response = case.response_factory() if case.response_factory is not None else case.response
    client = FakeResponsesClient(response)
    adapter = adapter_cls(configuration, client=client)
    record: dict[str, object] = {
        "configuration_digest": configuration.digest,
        "adapter": {
            "adapter_id": adapter.adapter_id,
            "adapter_version": adapter.adapter_version,
            "provider_name": adapter.provider_name,
            "requested_model": adapter.requested_model,
        },
    }
    try:
        output = adapter.invoke(case.context())
    except Exception as error:  # noqa: BLE001 - the exact class is the pinned evidence
        record["outcome"] = "error"
        record["error"] = {"type": type(error).__name__, "message": str(error)}
        if case.pin_exception_chain:
            record["error_chain"] = {
                "cause": None if error.__cause__ is None else type(error.__cause__).__name__,
                "suppress_context": error.__suppress_context__,
                "secret_in_message": "secret" in str(error),
            }
    else:
        record["outcome"] = "output"
        record["output"] = output_document(output)
    record["requests"] = client.responses.requests
    record["options"] = client.options
    return cast(
        dict[str, object], json.loads(json.dumps(record, sort_keys=True, default=_jsonable))
    )


def _jsonable(value: object) -> object:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, tuple):
        return list(value)
    raise TypeError(f"not JSON serializable: {type(value).__name__}")


# --------------------------------------------------------------------------- documents


def _lf_sha256(data: bytes) -> str:
    """Hash with LF line endings so a CRLF (core.autocrlf) checkout is not a false break."""
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def document_digests() -> dict[str, dict[str, str]]:
    """Raw-byte and contract-canonical digests for every committed benchmark JSON document."""
    from chaosagent_agent_configurations import digest_agent_configuration
    from chaosagent_evaluators import loads_ground_truth
    from chaosagent_fixtures import loads_fixture
    from chaosagent_policies import loads_policy
    from chaosagent_scenarios import loads_scenario

    loaders: dict[str, Callable[[bytes], str]] = {
        "agent-configurations": lambda data: digest_agent_configuration(json.loads(data)),
        "scenarios": lambda data: loads_scenario(data).digest,
        "fixtures": lambda data: loads_fixture(data).digest,
        "policies": lambda data: loads_policy(data).digest,
        "ground-truth": lambda data: loads_ground_truth(data).digest,
    }
    result: dict[str, dict[str, str]] = {}
    for path in sorted((ROOT / "benchmarks").rglob("*.json")):
        relative = path.relative_to(ROOT).as_posix()
        data = path.read_bytes()
        entry = {"raw_sha256": _lf_sha256(data)}
        family = path.relative_to(BENCHMARK).parts[0] if BENCHMARK in path.parents else ""
        loader = loaders.get(family)
        if loader is not None:
            try:
                entry["contract_digest"] = loader(data)
            except Exception as error:  # noqa: BLE001 - recorded, structural-only documents
                entry["contract_digest"] = "unloadable:" + type(error).__name__
        result[relative] = entry
    for path in sorted((ROOT / "packages").glob("*/src/*/schema/*.json")):
        result[path.relative_to(ROOT).as_posix()] = {"raw_sha256": _lf_sha256(path.read_bytes())}
    return result


def export_bundle_identity() -> dict[str, str]:
    import test_exports

    bundle = test_exports._bundle()
    files = bundle.files()
    return {
        "manifest_digest": bundle.manifest.digest,
        "zip_sha256": hashlib.sha256(bundle.to_zip_bytes()).hexdigest(),
        "files_sha256": hashlib.sha256(
            json.dumps(
                {path: hashlib.sha256(data).hexdigest() for path, data in sorted(files.items())},
                sort_keys=True,
            ).encode()
        ).hexdigest(),
    }
