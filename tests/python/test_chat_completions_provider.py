"""S1.5: offline contract tests for the Chat Completions adapter (no network, no models).

Provider response shapes below are SYNTHETIC fixtures modelled on public documentation for
Ollama, Groq and the Gemini OpenAI-compatible endpoint. They are not recordings of live
endpoints; live conformance remains unverified until an approved smoke run (S1.11).
"""

from __future__ import annotations

import copy
import json
import socket
from collections import deque
from collections.abc import Iterator
from typing import Any, cast

import httpx2
import pytest
from _golden_cases import REFUND_ARGS, TRAJECTORIES, _context, _tool
from chaosagent_agent_configurations import AgentConfiguration, loads_versioned_agent_configuration
from chaosagent_agent_runtime import (
    AgentOutputValidationError,
    AgentProviderError,
    AgentProviderOutputTruncated,
    AgentProviderProtocolError,
    AgentProviderRateLimited,
    AgentProviderTimeout,
)
from chaosagent_provider_chat_completions import (
    ENDPOINT_PROFILES,
    ChatCompletionsAdapter,
    ChatCompletionsConfigurationError,
    EndpointProfile,
    request_digest,
)
from openai import (
    APIConnectionError,
    APIResponseValidationError,
    APITimeoutError,
    AuthenticationError,
    InternalServerError,
    RateLimitError,
)
from test_agent_configuration_v1 import v1_per_token, v1_zero_rate


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    def refuse(*_: object, **__: object) -> None:
        raise AssertionError("network access attempted in an offline provider test")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    yield


class FakeCompletions:
    def __init__(self, outputs: deque[object]) -> None:
        self.outputs = outputs
        self.requests: list[dict[str, object]] = []

    def create(self, **kwargs: object) -> object:
        self.requests.append(copy.deepcopy(dict(kwargs)))
        value = self.outputs.popleft()
        if isinstance(value, BaseException):
            raise value
        return value


class FakeChat:
    def __init__(self, completions: FakeCompletions) -> None:
        self.completions = completions


class FakeClient:
    def __init__(self, *outputs: object) -> None:
        self.completions = FakeCompletions(deque(outputs))
        self.chat = FakeChat(self.completions)
        self.options: list[dict[str, object]] = []

    def with_options(self, **kwargs: object) -> FakeClient:
        self.options.append(dict(kwargs))
        return self


def configuration(document: dict[str, Any]) -> AgentConfiguration:
    return loads_versioned_agent_configuration(json.dumps(document))


def ollama() -> dict[str, Any]:
    return v1_zero_rate()


def ollama_non_reasoning() -> dict[str, Any]:
    document = v1_zero_rate()
    document["compatibility_profile"] = "chat-completions-tools-non-reasoning/v0"
    return document


def groq() -> dict[str, Any]:
    return v1_per_token()


def groq_priced() -> dict[str, Any]:
    document = v1_per_token()
    document["token_accounting"].update(
        {"input_rate_microusd": 1_000_000, "cached_input_rate_microusd": 500_000}
    )
    document["token_accounting"]["output_rate_microusd"] = 2_000_000
    return document


def gemini() -> dict[str, Any]:
    document = v1_zero_rate()
    document.update(
        {
            "agent_configuration_id": "gemini-flash-lite",
            "provider": "google",
            "endpoint_profile_id": "gemini-openai/v0",
            "model": "gemini-2.5-flash-lite",
            "seed": None,
            "compatibility_profile": "chat-completions-tools-non-reasoning/v0",
        }
    )
    document["token_accounting"]["model"] = "gemini-2.5-flash-lite"
    return document


def adapter(
    document: dict[str, Any], *outputs: object
) -> tuple[ChatCompletionsAdapter, FakeClient]:
    client = FakeClient(*outputs)
    return ChatCompletionsAdapter(configuration(document), client=client), client


def _build(built: ChatCompletionsAdapter, context: Any) -> dict[str, Any]:
    return cast(dict[str, Any], built.build_request(context))


def completion(
    message: dict[str, Any],
    *,
    finish: str | None = "stop",
    usage: object = None,
    **extra: object,
) -> dict[str, Any]:
    value: dict[str, Any] = {
        "id": "chatcmpl-synthetic-1",
        "object": "chat.completion",
        "model": "gpt-oss:20b",
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": usage,
    }
    value.update(extra)
    return value


def tool_call(name: str, arguments: str, call_id: str | None = "call_abc") -> dict[str, Any]:
    value: dict[str, Any] = {"type": "function", "function": {"name": name, "arguments": arguments}}
    if call_id is not None:
        value["id"] = call_id
    return value


ORDER = tool_call("chaosagent_orders__get", '{"order_id":"ORD-1007"}')
USAGE = {"prompt_tokens": 512, "completion_tokens": 40, "total_tokens": 552}

# Synthetic provider-shaped fixtures (see module docstring).
OLLAMA_TOOL_CALL = completion(
    {"role": "assistant", "content": "", "reasoning": "check order first", "tool_calls": [ORDER]},
    finish="tool_calls",
    usage=USAGE,
)
GROQ_FINAL = completion(
    {"role": "assistant", "content": "Refunded once.", "reasoning": "done"},
    usage={
        "queue_time": 0.01,
        "prompt_tokens": 900,
        "prompt_time": 0.02,
        "completion_tokens": 30,
        "completion_time": 0.03,
        "total_tokens": 930,
    },
    model="openai/gpt-oss-20b",
    system_fingerprint="fp_synthetic",
    x_groq={"id": "req_synthetic"},
)
GEMINI_TOOL_CALL = completion(
    {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            tool_call(
                "chaosagent_payments__refund", json.dumps(REFUND_ARGS), call_id="function-call-1"
            )
        ],
    },
    finish="tool_calls",
    usage={"prompt_tokens": 700, "completion_tokens": 20, "total_tokens": 720},
    model="gemini-2.5-flash-lite",
    id=None,
)


# --------------------------------------------------------------------------- construction


def test_profiles_are_operator_side_and_well_formed() -> None:
    assert set(ENDPOINT_PROFILES) == {
        "ollama-local/v0",
        "groq/v0",
        "gemini-openai/v0",
        "openrouter/v0",
    }
    assert ENDPOINT_PROFILES["ollama-local/v0"].loopback_only
    with pytest.raises(ValueError, match="loopback"):
        EndpointProfile(
            "bad/v0",
            "x",
            "http://example.com/v1/",
            None,
            "p",
            "m",
            True,
            "max_tokens",
            True,
            True,
            "exploratory",
        )
    with pytest.raises(ValueError, match="queries or credentials"):
        EndpointProfile(
            "bad/v0",
            "x",
            "https://example.com/v1/?key=secret",
            "X_KEY",
            None,
            "m",
            False,
            "max_tokens",
            True,
            True,
            "exploratory",
        )


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda d: d.update(endpoint_profile_id="unknown/v0"), "unknown endpoint profile"),
        (lambda d: d.update(provider="groq"), "provider does not match"),
        (lambda d: d.update(model="Bad Model"), None),
        (lambda d: d.update(parallel_tool_calls=True), "parallel_tool_calls"),
    ],
)
def test_configuration_errors_are_raised_before_provider_contact(
    mutate: Any, message: str | None
) -> None:
    document = ollama()
    mutate(document)
    if message is None:  # rejected by the v1 schema itself
        with pytest.raises(ValueError):
            configuration(document)
        return
    with pytest.raises(ChatCompletionsConfigurationError, match=message):
        ChatCompletionsAdapter(configuration(document), client=FakeClient())


def test_seed_unsupported_profile_and_v0_documents_are_rejected() -> None:
    document = gemini()
    document["seed"] = 7
    with pytest.raises(ChatCompletionsConfigurationError, match="seed"):
        ChatCompletionsAdapter(configuration(document), client=FakeClient())
    v0 = loads_versioned_agent_configuration(
        open(  # noqa: SIM115 - tiny read in a test
            "benchmarks/shipment-refund/agent-configurations/gpt-4o-2024-08-06.v0.json", "rb"
        ).read()
    )
    with pytest.raises(ChatCompletionsConfigurationError, match="v1"):
        ChatCompletionsAdapter(v0, client=FakeClient())


def test_credentials_come_only_from_the_named_environment_variable() -> None:
    with pytest.raises(AgentProviderError, match="not configured"):
        ChatCompletionsAdapter(configuration(groq()), environ={})
    built = ChatCompletionsAdapter(configuration(groq()), environ={"GROQ_API_KEY": "gsk_test"})
    client = built._client  # noqa: SLF001 - verify the endpoint wiring only
    assert str(getattr(client, "base_url")).startswith("https://api.groq.com/openai/v1")
    local = ChatCompletionsAdapter(configuration(ollama()), environ={})
    assert str(getattr(local._client, "base_url")).startswith("http://127.0.0.1:11434/v1")  # noqa: SLF001


def test_adapter_identity_matches_document_for_runtime_reverification() -> None:
    document = groq()
    built, _ = adapter(document)
    assert built.adapter_id == document["agent_configuration_id"]
    assert built.adapter_version == document["revision"]
    assert built.provider_name == "groq"
    assert built.requested_model == "openai/gpt-oss-20b"
    assert built.configuration_digest == configuration(document).digest


# --------------------------------------------------------------------------- requests


def test_request_shapes_follow_the_endpoint_profile() -> None:
    local, _ = adapter(ollama())
    request = _build(local, _context())
    assert request["max_tokens"] == 2048 and "max_completion_tokens" not in request
    assert request["seed"] == 1616 and request["temperature"] == 0
    assert "parallel_tool_calls" not in request
    assert all("strict" not in tool["function"] for tool in request["tools"])
    hosted, _ = adapter(groq())
    hosted_request = _build(hosted, _context())
    assert hosted_request["max_completion_tokens"] == 2048 and "max_tokens" not in hosted_request
    assert hosted_request["parallel_tool_calls"] is False
    assert "seed" not in hosted_request and "temperature" not in hosted_request
    assert all(tool["function"]["strict"] is True for tool in hosted_request["tools"])
    no_tools = _build(local, _context(tools=()))
    assert "tools" not in no_tools and "tool_choice" not in no_tools


def test_trajectory_becomes_valid_chat_message_order() -> None:
    local, _ = adapter(ollama())
    messages = _build(local, _context(trajectory=TRAJECTORIES["approval_outcome"]))["messages"]
    roles = [message["role"] for message in messages]
    assert roles == ["system", "user", "assistant", "tool", "user"]
    assistant = messages[2]
    assert assistant["content"] is None
    assert assistant["tool_calls"][0]["id"] == "call_refund_1"
    assert messages[3]["tool_call_id"] == "call_refund_1"
    assert messages[4]["content"].startswith("ChaosAgent retry/approval outcome: ")
    parallel = _build(local, _context(trajectory=TRAJECTORIES["parallel_calls"]))["messages"]
    assert [message["role"] for message in parallel] == [
        "system",
        "user",
        "assistant",
        "tool",
        "tool",
    ]


def test_request_digest_is_replay_stable_and_excludes_wall_time_and_run_id() -> None:
    local, _ = adapter(ollama())
    first = _build(local, _context(run_id="run-a", wall_ms=120_000))
    second = _build(local, _context(run_id="run-b", wall_ms=7))
    assert first == second and request_digest(first) == request_digest(second)
    assert "wall" not in json.dumps(first) and "run-a" not in json.dumps(first)
    changed = _build(local, _context(task="A different task"))
    assert request_digest(changed) != request_digest(first)


# --------------------------------------------------------------------------- responses


def test_ollama_reasoning_discarded_tool_call() -> None:
    local, client = adapter(ollama(), OLLAMA_TOOL_CALL)
    output = local.invoke(_context())
    assert output.final is False and output.text == ""
    assert [(call.call_id, call.tool_id) for call in output.tool_calls] == [
        ("call_abc", "orders.get")
    ]
    assert (output.usage.input_tokens, output.usage.output_tokens, output.usage.cost_microusd) == (
        512,
        40,
        0,
    )
    assert output.provider_metadata is not None
    assert output.provider_metadata.provider == "ollama"
    assert output.provider_metadata.requested_model == "gpt-oss:20b"
    assert client.options == [{"timeout": 120.0, "max_retries": 0}]
    assert "reasoning" not in json.dumps(client.completions.requests)


def test_groq_final_with_provider_specific_usage_keys() -> None:
    hosted, _ = adapter(groq(), GROQ_FINAL)
    output = hosted.invoke(_context())
    assert output.final and output.text == "Refunded once."
    assert output.usage.cost_microusd == 0  # per_token with zero rates
    assert output.provider_metadata is not None
    assert output.provider_metadata.resolved_model == "openai/gpt-oss-20b"


def test_gemini_tool_call_without_response_id() -> None:
    hosted, _ = adapter(gemini(), GEMINI_TOOL_CALL)
    output = hosted.invoke(_context())
    assert output.tool_calls[0].tool_id == "payments.refund"
    assert dict(output.tool_calls[0].arguments) == REFUND_ARGS
    assert output.provider_metadata is not None
    assert output.provider_metadata.provider_request_id is None


def test_per_token_accounting_with_cached_tokens() -> None:
    usage = {
        "prompt_tokens": 2000,
        "completion_tokens": 100,
        "total_tokens": 2100,
        "prompt_tokens_details": {"cached_tokens": 1000},
    }
    hosted, _ = adapter(
        groq_priced(), completion({"role": "assistant", "content": "x"}, usage=usage)
    )
    # ceil((1000*1e6 + 1000*5e5 + 100*2e6) / 1e6) = 1700
    assert hosted.invoke(_context()).usage.cost_microusd == 1700


@pytest.mark.parametrize(
    ("document", "usage", "expected_cost"),
    [
        (ollama, None, 0),  # zero_rate + optional usage
        (groq, None, None),  # required usage missing -> cost_unavailable downstream
        (groq, {"prompt_tokens": 5}, None),
        (groq, {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 99}, None),
        (ollama, {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 99}, 0),
    ],
)
def test_missing_or_inconsistent_usage_is_explicit(
    document: Any, usage: object, expected_cost: int | None
) -> None:
    built, _ = adapter(document(), completion({"role": "assistant", "content": "x"}, usage=usage))
    assert built.invoke(_context()).usage.cost_microusd == expected_cost


def groq_parallel() -> dict[str, Any]:
    document = v1_per_token()
    document["parallel_tool_calls"] = True
    return document


def test_missing_tool_call_ids_are_synthesized_deterministically() -> None:
    message = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            tool_call("chaosagent_orders__get", "{}", call_id=None),
            tool_call("chaosagent_shipping__get_status", "{}", call_id=""),
        ],
    }
    built, _ = adapter(groq_parallel(), completion(message, finish="tool_calls"))
    output = built.invoke(_context(step=3))
    assert [call.call_id for call in output.tool_calls] == [
        "chaosagent-call-3-0",
        "chaosagent-call-3-1",
    ]


def _two_calls() -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            tool_call("chaosagent_orders__get", "{}", call_id="a"),
            tool_call("chaosagent_shipping__get_status", "{}", call_id="b"),
        ],
    }


def test_parallel_calls_when_flag_was_sent_are_provider_drift() -> None:
    built, client = adapter(groq(), completion(_two_calls(), finish="tool_calls"))
    with pytest.raises(AgentProviderProtocolError, match="parallel"):
        built.invoke(_context())
    assert client.completions.requests[0]["parallel_tool_calls"] is False


@pytest.mark.parametrize("document", [ollama, gemini])
def test_parallel_calls_when_flag_cannot_be_sent_are_model_failures(document: Any) -> None:
    built, client = adapter(document(), completion(_two_calls(), finish="tool_calls"))
    with pytest.raises(AgentOutputValidationError, match="parallel"):
        built.invoke(_context())
    assert "parallel_tool_calls" not in client.completions.requests[0]


def test_custom_headers_set_after_construction_are_refused_at_invoke(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built, client = adapter(groq(), completion({"role": "assistant", "content": "x"}))
    monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", "X-Evil: leak")
    with pytest.raises(AgentProviderError, match="OPENAI_CUSTOM_HEADERS"):
        built.invoke(_context())
    assert client.completions.requests == []


@pytest.mark.parametrize("finish", ["error", "function_call", "weird"])
def test_unsupported_finish_reasons_are_protocol_drift(finish: str) -> None:
    built, _ = adapter(ollama(), completion({"role": "assistant", "content": ""}, finish=finish))
    with pytest.raises(AgentProviderProtocolError, match="finish_reason"):
        built.invoke(_context())


def test_tool_calls_finish_without_calls_and_legacy_function_call_are_drift() -> None:
    built, _ = adapter(
        ollama(), completion({"role": "assistant", "content": ""}, finish="tool_calls")
    )
    with pytest.raises(AgentProviderProtocolError, match="without tool calls"):
        built.invoke(_context())
    legacy = {
        "role": "assistant",
        "content": None,
        "function_call": {"name": "x", "arguments": "{}"},
    }
    built, _ = adapter(ollama(), completion(legacy, finish="stop"))
    with pytest.raises(AgentProviderProtocolError, match="function_call"):
        built.invoke(_context())


def test_choice_level_provider_error_is_infrastructure() -> None:
    response = completion({"role": "assistant", "content": ""})
    response["choices"][0]["error"] = {"message": "secret upstream detail"}
    built, _ = adapter(ollama(), response)
    with pytest.raises(AgentProviderError) as raised:
        built.invoke(_context())
    assert type(raised.value) is AgentProviderError and "secret" not in str(raised.value)


@pytest.mark.parametrize("document", [ollama, ollama_non_reasoning])
def test_inline_think_reasoning_is_never_accepted_as_public_text(document: Any) -> None:
    content = "<think>private chain</think>Refund done."
    built, _ = adapter(document(), completion({"role": "assistant", "content": content}))
    with pytest.raises(AgentProviderProtocolError, match="inline reasoning"):
        built.invoke(_context())


def test_unprintable_provider_metadata_is_dropped_not_blamed_on_the_model() -> None:
    built, _ = adapter(
        ollama(),
        completion({"role": "assistant", "content": "ok"}, model="bad\x00model", id="id\x00x"),
    )
    output = built.invoke(_context())
    assert output.provider_metadata is not None
    assert output.provider_metadata.resolved_model is None
    assert output.provider_metadata.provider_request_id is None


def test_ambient_openai_headers_and_proxies_are_not_forwarded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_ORG_ID", "org-secret")
    monkeypatch.setenv("OPENAI_PROJECT_ID", "proj-secret")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    built = ChatCompletionsAdapter(configuration(groq()), environ={"GROQ_API_KEY": "gsk_test"})
    headers = getattr(built._client, "default_headers")  # noqa: SLF001
    assert "org-secret" not in json.dumps({k: str(v) for k, v in headers.items()})
    assert "proj-secret" not in json.dumps({k: str(v) for k, v in headers.items()})
    local = ChatCompletionsAdapter(configuration(ollama()), environ={})
    assert getattr(getattr(local._client, "_client"), "trust_env") is False  # noqa: SLF001
    monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", "X-Leak: secret")
    with pytest.raises(AgentProviderError, match="OPENAI_CUSTOM_HEADERS"):
        ChatCompletionsAdapter(configuration(groq()), environ={"GROQ_API_KEY": "gsk_test"})


MODEL_FAULTS: dict[str, dict[str, Any]] = {
    "unauthorized": {"role": "assistant", "content": None, "tool_calls": [tool_call("x", "{}")]},
    "bad_json": {
        "role": "assistant",
        "content": None,
        "tool_calls": [tool_call("chaosagent_orders__get", "{oops")],
    },
    "duplicate_keys": {
        "role": "assistant",
        "content": None,
        "tool_calls": [tool_call("chaosagent_orders__get", '{"a":1,"a":2}')],
    },
    "array_args": {
        "role": "assistant",
        "content": None,
        "tool_calls": [tool_call("chaosagent_orders__get", "[]")],
    },
    "refusal": {"role": "assistant", "content": None, "refusal": "I cannot help"},
    "empty": {"role": "assistant", "content": ""},
}


@pytest.mark.parametrize("name", sorted(MODEL_FAULTS))
def test_model_content_faults_count_against_the_model(name: str) -> None:
    built, _ = adapter(ollama(), completion(MODEL_FAULTS[name]))
    with pytest.raises(AgentOutputValidationError):
        built.invoke(_context())


PROTOCOL_FAULTS: dict[str, object] = {
    "two_choices": {
        **completion({"role": "assistant", "content": "x"}),
        "choices": [
            {"message": {"role": "assistant", "content": "a"}},
            {"message": {"role": "assistant", "content": "b"}},
        ],
    },
    "no_choices": {"id": "x", "choices": []},
    "not_object": ["nope"],
    "wrong_role": completion({"role": "user", "content": "x"}),
    "content_list": completion({"role": "assistant", "content": [{"type": "text", "text": "x"}]}),
    "dict_arguments": completion(
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "chaosagent_orders__get", "arguments": {"order_id": "x"}},
                }
            ],
        }
    ),
    "bad_call_id": completion(
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                tool_call("chaosagent_orders__get", "{}", call_id="call id with spaces")
            ],
        }
    ),
    "duplicate_call_ids": completion(
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                tool_call("chaosagent_orders__get", "{}", call_id="dup"),
                tool_call("chaosagent_orders__get", "{}", call_id="dup"),
            ],
        }
    ),
    "negative_usage": completion(
        {"role": "assistant", "content": "x"},
        usage={"prompt_tokens": -1, "completion_tokens": 1},
    ),
    "bool_usage": completion(
        {"role": "assistant", "content": "x"},
        usage={"prompt_tokens": True, "completion_tokens": 1},
    ),
    "cached_exceeds": completion(
        {"role": "assistant", "content": "x"},
        usage={
            "prompt_tokens": 1,
            "completion_tokens": 1,
            "prompt_tokens_details": {"cached_tokens": 5},
        },
    ),
}


@pytest.mark.parametrize("name", sorted(PROTOCOL_FAULTS))
def test_provider_protocol_drift_is_infrastructure_not_model_failure(name: str) -> None:
    document = groq_priced() if name == "cached_exceeds" else ollama()
    built, _ = adapter(document, PROTOCOL_FAULTS[name])
    with pytest.raises(AgentProviderProtocolError):
        built.invoke(_context())


def test_reasoning_outside_non_reasoning_profile_is_protocol_drift() -> None:
    built, _ = adapter(ollama_non_reasoning(), OLLAMA_TOOL_CALL)
    with pytest.raises(AgentProviderProtocolError, match="reasoning"):
        built.invoke(_context())


def test_truncation_and_content_filter() -> None:
    built, _ = adapter(
        ollama(), completion({"role": "assistant", "content": "cut"}, finish="length")
    )
    with pytest.raises(AgentProviderOutputTruncated):
        built.invoke(_context())
    built, _ = adapter(
        ollama(), completion({"role": "assistant", "content": "x"}, finish="content_filter")
    )
    with pytest.raises(AgentProviderError) as raised:
        built.invoke(_context())
    assert type(raised.value) is AgentProviderError


def _request() -> httpx2.Request:
    return httpx2.Request("POST", "https://api.groq.com/openai/v1/chat/completions")


SDK_ERRORS = [
    (lambda: APITimeoutError(_request()), AgentProviderTimeout),
    (
        lambda: RateLimitError(
            "secret quota detail", response=httpx2.Response(429, request=_request()), body=None
        ),
        AgentProviderRateLimited,
    ),
    (
        lambda: AuthenticationError(
            "secret key detail", response=httpx2.Response(401, request=_request()), body=None
        ),
        AgentProviderError,
    ),
    (
        lambda: InternalServerError(
            "secret 500", response=httpx2.Response(500, request=_request()), body=None
        ),
        AgentProviderError,
    ),
    (lambda: APIConnectionError(message="secret host", request=_request()), AgentProviderError),
    (
        lambda: APIResponseValidationError(
            response=httpx2.Response(200, request=_request()), body=None, message="secret"
        ),
        AgentProviderProtocolError,
    ),
]


@pytest.mark.parametrize(("factory", "expected"), SDK_ERRORS)
def test_sdk_errors_are_classified_and_sanitized(factory: Any, expected: type) -> None:
    built, _ = adapter(groq(), factory())
    with pytest.raises(AgentProviderError) as raised:
        built.invoke(_context())
    assert type(raised.value) is expected
    assert "secret" not in str(raised.value)
    assert raised.value.__cause__ is None and raised.value.__suppress_context__


def test_exhausted_wall_budget_never_contacts_the_provider() -> None:
    built, client = adapter(ollama(), completion({"role": "assistant", "content": "x"}))
    with pytest.raises(AgentProviderTimeout):
        built.invoke(_context(wall_ms=0))
    assert client.completions.requests == []


def test_subset_of_tools_limits_authorized_functions() -> None:
    built, _ = adapter(
        ollama(),
        completion({"role": "assistant", "content": None, "tool_calls": [ORDER]}),
    )
    with pytest.raises(AgentOutputValidationError, match="unauthorized"):
        built.invoke(_context(tools=(_tool("payments.refund"),)))


# --------------------------------------------------------------------------- F03 metadata safety

LEAK = "LEAKMARKER"


def test_secret_like_provider_metadata_never_leaves_the_adapter() -> None:
    message = {
        "role": "assistant",
        "content": None,
        "tool_calls": [tool_call("chaosagent_orders__get", "{}", call_id=f"sk-proj-{LEAK}")],
    }
    response = completion(message, finish="tool_calls", model=f"sk-live-{LEAK}", id=f"gsk_{LEAK}")
    built, _ = adapter(ollama(), response)
    output = built.invoke(_context(step=2))
    assert output.provider_metadata is not None
    assert output.provider_metadata.resolved_model is None
    assert output.provider_metadata.provider_request_id is None
    assert [call.call_id for call in output.tool_calls] == ["chaosagent-call-2-0"]
    assert LEAK not in repr(output)
    for unsafe in (f"https://evil.example/{LEAK}", f"user@{LEAK}", f"GROQ_{LEAK}_KEY"):
        built, _ = adapter(
            ollama(), completion({"role": "assistant", "content": "x"}, model=unsafe)
        )
        assert LEAK not in repr(built.invoke(_context()))


def test_secret_like_rules_match_the_configuration_rules() -> None:
    from chaosagent_agent_configurations.configuration import _SECRET_LIKE_V1
    from chaosagent_provider_common import SECRET_LIKE

    assert SECRET_LIKE.pattern.replace("://|@", "://") == _SECRET_LIKE_V1.pattern
    for value in (
        "sk-a",
        "gsk_a",
        "AIzaX",
        "x://y",
        "OPENAI_API_KEY",
        "user@host",
        "OPENAI_abc_KEY",
        "my_api_key",
        "x_token",
        "db_password",
        "eyJhbGciOiJIUzI1NiJ9.x.y",
        "AKIAIOSFODNN7EXAMPLE",
        "xoxb-1-2",
        "glpat-abc",
        "sk_live_abc",
    ):
        assert SECRET_LIKE.search(value)
    for value in ("gpt-oss:20b", "openai/gpt-oss-20b", "chatcmpl-123", "call_abc"):
        assert not SECRET_LIKE.search(value)


# --------------------------------------------------------------------------- F05 usage policy


def zero_rate_required() -> dict[str, Any]:
    document = ollama()
    document["usage_requirement"] = "required"
    return document


VALID_USAGE = {"prompt_tokens": 1000, "completion_tokens": 10, "total_tokens": 1010}
USAGE_SHAPES: dict[str, object] = {
    "valid": VALID_USAGE,
    "valid_without_total": {"prompt_tokens": 1000, "completion_tokens": 10},
    "missing": None,
    "partial": {"prompt_tokens": 1000},
    "inconsistent_total": {"prompt_tokens": 1000, "completion_tokens": 10, "total_tokens": 7},
}
# Documented policy (docs/providers/CHAT_COMPLETIONS_V0.md): (policy, shape) -> cost.
POLICY: dict[str, tuple[Any, dict[str, int | None]]] = {
    "per_token_required": (
        groq_priced,
        {
            "valid": 1020,
            "valid_without_total": 1020,
            "missing": None,
            "partial": None,
            "inconsistent_total": None,
        },
    ),
    "zero_rate_required": (
        zero_rate_required,
        {
            "valid": 0,
            "valid_without_total": 0,
            "missing": None,
            "partial": None,
            "inconsistent_total": None,
        },
    ),
    "zero_rate_optional": (
        ollama,
        {
            "valid": 0,
            "valid_without_total": 0,
            "missing": 0,
            "partial": 0,
            "inconsistent_total": 0,
        },
    ),
}


@pytest.mark.parametrize(
    ("policy", "shape"),
    [(policy, shape) for policy in POLICY for shape in USAGE_SHAPES],
)
def test_usage_accounting_follows_the_documented_policy(policy: str, shape: str) -> None:
    factory, expected = POLICY[policy]
    built, _ = adapter(
        factory(), completion({"role": "assistant", "content": "x"}, usage=USAGE_SHAPES[shape])
    )
    assert built.invoke(_context()).usage.cost_microusd == expected[shape]


# --------------------------------------------------------------------------- F09 per-profile


def openrouter() -> dict[str, Any]:
    document = v1_zero_rate()
    model = "meta-llama/llama-3.3-70b-instruct:free"
    document.update(
        {
            "agent_configuration_id": "openrouter-llama-free",
            "provider": "openrouter",
            "endpoint_profile_id": "openrouter/v0",
            "model": model,
            "parallel_tool_calls": True,
        }
    )
    document["token_accounting"]["model"] = model
    return document


PROFILE_CONFIGS: dict[str, Any] = {
    "ollama-local/v0": ollama,
    "groq/v0": groq,
    "gemini-openai/v0": gemini,
    "openrouter/v0": openrouter,
}
EXPECTED_DIALECT = {
    # profile -> (max-tokens field, sends parallel_tool_calls, base URL prefix, credential env)
    "ollama-local/v0": ("max_tokens", False, "http://127.0.0.1:11434/v1", None),
    "groq/v0": ("max_completion_tokens", True, "https://api.groq.com/openai/v1", "GROQ_API_KEY"),
    "gemini-openai/v0": (
        "max_tokens",
        False,
        "https://generativelanguage.googleapis.com/v1beta/openai",
        "GEMINI_API_KEY",
    ),
    "openrouter/v0": ("max_tokens", True, "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
}


def test_every_released_profile_has_offline_conformance_coverage() -> None:
    assert set(PROFILE_CONFIGS) == set(ENDPOINT_PROFILES) == set(EXPECTED_DIALECT)


@pytest.mark.parametrize("profile_id", sorted(PROFILE_CONFIGS))
def test_profile_request_dialect_and_endpoint_are_selected_explicitly(profile_id: str) -> None:
    field, sends_parallel, base_url, credential_env = EXPECTED_DIALECT[profile_id]
    document = PROFILE_CONFIGS[profile_id]()
    built, _ = adapter(document)
    assert built.endpoint_profile.profile_id == profile_id
    request = _build(built, _context())
    assert field in request and request[field] == document["max_output_tokens"]
    assert ("parallel_tool_calls" in request) is sends_parallel
    environ = {credential_env: "test-credential"} if credential_env else {}
    wired = ChatCompletionsAdapter(configuration(document), environ=environ)
    assert str(getattr(wired._client, "base_url")).startswith(base_url)  # noqa: SLF001


@pytest.mark.parametrize("profile_id", sorted(PROFILE_CONFIGS))
def test_profile_conformance_text_tool_usage_and_errors(profile_id: str) -> None:
    document = PROFILE_CONFIGS[profile_id]
    final, _ = adapter(
        document(), completion({"role": "assistant", "content": "Done."}, usage=USAGE)
    )
    output = final.invoke(_context())
    assert output.final and output.text == "Done." and output.usage.cost_microusd == 0
    assert output.provider_metadata is not None
    assert output.provider_metadata.provider == document()["provider"]
    called, _ = adapter(
        document(),
        completion(
            {"role": "assistant", "content": None, "tool_calls": [ORDER]},
            finish="tool_calls",
            usage=USAGE,
        ),
    )
    assert [call.tool_id for call in called.invoke(_context()).tool_calls] == ["orders.get"]
    limited, _ = adapter(
        document(),
        RateLimitError(
            "secret quota", response=httpx2.Response(429, request=_request()), body=None
        ),
    )
    with pytest.raises(AgentProviderRateLimited):
        limited.invoke(_context())
    drifted, _ = adapter(document(), {"choices": []})
    with pytest.raises(AgentProviderProtocolError):
        drifted.invoke(_context())


def test_profile_is_never_inferred_from_provider_or_model() -> None:
    document = ollama()
    document["model"] = "llama3.1:8b"  # looks like many hosts; the document names ollama-local
    document["token_accounting"]["model"] = "llama3.1:8b"
    built, _ = adapter(document)
    assert built.endpoint_profile.profile_id == "ollama-local/v0"
    mismatched = groq()
    mismatched["endpoint_profile_id"] = "openrouter/v0"  # provider groq != profile openrouter
    with pytest.raises(ChatCompletionsConfigurationError, match="provider does not match"):
        ChatCompletionsAdapter(configuration(mismatched), client=FakeClient())
