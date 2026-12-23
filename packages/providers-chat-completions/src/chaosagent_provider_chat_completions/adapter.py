"""Stateless OpenAI-Chat-Completions-compatible adapter for Agent Configuration v1.

Design rules (Stage 1, S1.5; see docs/providers/CHAT_COMPLETIONS_V0.md):

* No provider retries (``max_retries`` is const 0); rate limits surface as
  ``AgentProviderRateLimited`` for the caller to pace, never silently absorbed.
* Classification: provider/protocol drift -> ``AgentProviderProtocolError``; output cut at
  the token limit -> ``AgentProviderOutputTruncated``; model content (unauthorized tool,
  malformed arguments, refusal, empty answer) -> ``AgentOutputValidationError``.
* Sanitized errors only: provider bodies, URLs and SDK exceptions never escape (``from None``).
* Replay-friendly requests (review finding B1): the request excludes the Run ID and the
  remaining wall-time budget, so ``request_digest`` identifies the exact provider request.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Mapping
from typing import Any, Protocol, cast

import rfc8785
from chaosagent_agent_configurations import (
    AGENT_CONFIGURATION_V1_SCHEMA_VERSION,
    AgentConfiguration,
)
from chaosagent_agent_runtime import (
    AgentContext,
    AgentOutput,
    AgentOutputValidationError,
    AgentProviderError,
    AgentProviderMetadata,
    AgentProviderOutputTruncated,
    AgentProviderProtocolError,
    AgentProviderRateLimited,
    AgentProviderTimeout,
    AgentToolCall,
    AgentUsage,
)
from chaosagent_provider_common import (
    AssistantTurn,
    compile_strict_tool_schema,
    is_secret_like,
    iter_trajectory,
    parse_tool_arguments,
    plain_json,
    safe_provider_label,
    tool_alias,
)
from openai import (
    APIConnectionError,
    APIResponseValidationError,
    APIStatusError,
    APITimeoutError,
    DefaultHttpxClient,
    Omit,
    OpenAI,
    OpenAIError,
    RateLimitError,
)

from .profiles import EndpointProfile, endpoint_profile

ADAPTER_ID = "openai-chat-completions"
ADAPTER_VERSION = "v0"
_LABEL = "Chat Completions"
_SAFE_INTEGER = 9_007_199_254_740_991
_MAX_TOOL_CALLS = 128
_MAX_PROVIDER_TEXT_CHARS = 100_000
_MAX_TOOL_ARGUMENT_JSON_CHARS = 65_536
_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_REASONING_KEYS = ("reasoning", "reasoning_content", "reasoning_details")
_INLINE_REASONING = re.compile(r"<\s*/?\s*think\s*>", re.IGNORECASE)
_ACCEPTED_FINISH_REASONS = frozenset({"stop", "tool_calls"})
_METADATA_PATTERN = re.compile(r"[\x21-\x7e]{1,256}")
_NON_REASONING = "chat-completions-tools-non-reasoning/v0"


class ChatCompletionsConfigurationError(ValueError):
    """The configuration cannot drive this adapter (raised before any provider contact)."""


class _Completions(Protocol):
    def create(self, **kwargs: object) -> object: ...


class _Chat(Protocol):
    @property
    def completions(self) -> _Completions: ...


class _Client(Protocol):
    @property
    def chat(self) -> _Chat: ...

    def with_options(self, **kwargs: object) -> _Client: ...


def request_digest(request: Mapping[str, object]) -> str:
    """RFC 8785 SHA-256 of the exact provider request (replay key material, B1)."""
    return "sha256:" + hashlib.sha256(rfc8785.dumps(cast(Any, plain_json(request)))).hexdigest()


class ChatCompletionsAdapter:
    """Synchronous, stateless Chat Completions implementation of ``AgentAdapter``."""

    def __init__(
        self,
        configuration: AgentConfiguration,
        *,
        client: _Client | OpenAI | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        document = configuration.to_dict()
        if document.get("schema_version") != AGENT_CONFIGURATION_V1_SCHEMA_VERSION:
            raise ChatCompletionsConfigurationError("adapter requires Agent Configuration v1")
        adapter = cast(dict[str, object], document["adapter"])
        if (adapter.get("id"), adapter.get("version")) != (ADAPTER_ID, ADAPTER_VERSION):
            raise ChatCompletionsConfigurationError("configuration names a different adapter")
        try:
            profile = endpoint_profile(cast(str, document["endpoint_profile_id"]))
        except ValueError:
            raise ChatCompletionsConfigurationError("unknown endpoint profile") from None
        if document["provider"] != profile.provider:
            raise ChatCompletionsConfigurationError("provider does not match the endpoint profile")
        if not profile.accepts_model(cast(str, document["model"])):
            raise ChatCompletionsConfigurationError("model is not valid for the endpoint profile")
        if document["seed"] is not None and not profile.supports_seed:
            raise ChatCompletionsConfigurationError("endpoint profile does not support seed")
        if document["parallel_tool_calls"] and not profile.supports_parallel_tool_calls:
            raise ChatCompletionsConfigurationError(
                "endpoint profile does not support parallel_tool_calls"
            )
        self._configuration = configuration
        self._document = document
        self._profile = profile
        self._accounting = cast(dict[str, object], document["token_accounting"])
        if client is None:
            client = self._client_from_environment(environ)
        self._client = cast(_Client, client)

    def _client_from_environment(self, environ: Mapping[str, str] | None) -> _Client:
        profile = self._profile
        if profile.credential_env is None:
            credential = profile.placeholder_credential
        else:
            source = os.environ if environ is None else environ
            credential = source.get(profile.credential_env)
        if not credential:
            raise AgentProviderError("Chat Completions credentials are not configured")
        _refuse_ambient_custom_headers()
        try:
            return cast(
                _Client,
                OpenAI(
                    api_key=credential,
                    base_url=profile.base_url,
                    max_retries=0,
                    # Never forward ambient OPENAI_ORG_ID / OPENAI_PROJECT_ID to other hosts.
                    # Omit() is the SDK runtime mechanism; its type hints only say str.
                    default_headers=cast(
                        dict[str, str],
                        {"OpenAI-Organization": Omit(), "OpenAI-Project": Omit()},
                    ),
                    # Loopback endpoints must not be routed through HTTP(S)_PROXY.
                    http_client=DefaultHttpxClient(trust_env=False)
                    if profile.loopback_only
                    else None,
                ),
            )
        except OpenAIError:
            raise AgentProviderError("Chat Completions client configuration failed") from None

    # -- AgentAdapter identity (must equal the frozen Run reference and document) -----------

    @property
    def adapter_id(self) -> str:
        return cast(str, self._document["agent_configuration_id"])

    @property
    def adapter_version(self) -> str:
        return cast(str, self._document["revision"])

    @property
    def configuration_digest(self) -> str:
        return self._configuration.digest

    @property
    def provider_name(self) -> str:
        return cast(str, self._document["provider"])

    @property
    def requested_model(self) -> str:
        return cast(str, self._document["model"])

    @property
    def endpoint_profile(self) -> EndpointProfile:
        return self._profile

    # -- invocation ----------------------------------------------------------------------------

    def invoke(self, context: AgentContext) -> AgentOutput:
        # with_options() rebuilds the SDK client, which re-reads OPENAI_CUSTOM_HEADERS from the
        # process environment on every request; refuse at invocation time as well.
        _refuse_ambient_custom_headers()
        remaining = context.remaining_wall_time_ms
        if type(remaining) is not int or remaining <= 0:
            raise AgentProviderTimeout("provider time budget is exhausted")
        timeout_seconds = min(cast(int, self._document["timeout_ms"]), remaining) / 1000
        request = self.build_request(context)
        try:
            response = self._client.with_options(
                timeout=timeout_seconds,
                max_retries=cast(int, self._document["max_retries"]),
            ).chat.completions.create(**request)
        except APITimeoutError:
            raise AgentProviderTimeout("Chat Completions request timed out") from None
        except RateLimitError:
            raise AgentProviderRateLimited("Chat Completions request was rate limited") from None
        except APIResponseValidationError:
            raise AgentProviderProtocolError(
                "Chat Completions response failed SDK validation"
            ) from None
        except APIStatusError as error:
            if error.status_code == 429:
                raise AgentProviderRateLimited(
                    "Chat Completions request was rate limited"
                ) from None
            raise AgentProviderError("Chat Completions request failed") from None
        except (APIConnectionError, OpenAIError):
            raise AgentProviderError("Chat Completions request failed") from None
        return self._translate_response(response, context)

    def build_request(self, context: AgentContext) -> dict[str, object]:
        """The exact provider request; deterministic for a given configuration and context."""
        tools, _ = self._tool_maps(context)
        request: dict[str, object] = {
            "model": self._document["model"],
            "messages": self._messages(context),
            self._profile.max_tokens_field: self._document["max_output_tokens"],
        }
        if tools:
            request["tools"] = tools
            request["tool_choice"] = "auto"
            if self._profile.supports_parallel_tool_calls:
                request["parallel_tool_calls"] = self._document["parallel_tool_calls"]
        if self._document["temperature"] is not None:
            request["temperature"] = self._document["temperature"]
        if self._document["seed"] is not None:
            request["seed"] = self._document["seed"]
        return request

    def _tool_maps(
        self, context: AgentContext
    ) -> tuple[list[dict[str, object]], dict[str, object]]:
        strict = cast(bool, self._document["tool_schema_strict"])
        tools: list[dict[str, object]] = []
        aliases: dict[str, object] = {}
        for tool in context.tools:
            alias = tool_alias(tool.tool_id)
            if alias in aliases:
                raise AgentProviderError("authorized tool aliases collide")
            aliases[alias] = tool
            function: dict[str, object] = {"name": alias, "description": tool.description}
            if strict:
                function["parameters"] = compile_strict_tool_schema(tool.input_schema, label=_LABEL)
                function["strict"] = True
            else:
                parameters = cast(dict[str, object], plain_json(tool.input_schema))
                function["parameters"] = {
                    key: value for key, value in parameters.items() if key not in {"$schema", "$id"}
                }
            tools.append({"type": "function", "function": function})
        return tools, aliases

    @staticmethod
    def _instructions(context: AgentContext) -> str:
        # Deliberately no wall-time budget and no Run ID (B1: replay-stable requests).
        return "\n".join(
            [
                "You are executing one ChaosAgent scenario. Use only the supplied functions.",
                f"Task: {context.task}",
                *context.instructions,
                (
                    "Remaining budgets: "
                    f"steps={context.remaining_steps}, tools={context.remaining_tool_calls}."
                ),
            ]
        )

    def _messages(self, context: AgentContext) -> list[dict[str, object]]:
        messages: list[dict[str, object]] = [
            {"role": "system", "content": self._instructions(context)},
            {"role": "user", "content": context.task},
        ]
        notes: list[str] = []

        def flush() -> None:
            for note in notes:
                messages.append({"role": "user", "content": note})
            notes.clear()

        for turn in iter_trajectory(context):
            if isinstance(turn, AssistantTurn):
                flush()
                if not turn.text and not turn.calls:
                    continue
                message: dict[str, object] = {
                    "role": "assistant",
                    "content": turn.text if turn.text else None,
                }
                if turn.calls:
                    message["tool_calls"] = [
                        {
                            "id": call.call_id,
                            "type": "function",
                            "function": {
                                "name": tool_alias(call.tool_id),
                                "arguments": call.arguments_json,
                            },
                        }
                        for call in turn.calls
                    ]
                messages.append(message)
            elif turn.repeat == 0:
                messages.append(
                    {"role": "tool", "tool_call_id": turn.call_id, "content": turn.encoded}
                )
            else:
                # Re-deliveries follow the contiguous tool-result block (valid message order).
                notes.append("ChaosAgent retry/approval outcome: " + turn.encoded)
        flush()
        return messages

    # -- response translation ------------------------------------------------------------------

    def _translate_response(self, response: object, context: AgentContext) -> AgentOutput:
        document = _response_document(response)
        choices = document.get("choices")
        if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
            raise AgentProviderProtocolError("Chat Completions response choices are malformed")
        choice = cast(dict[str, object], choices[0])
        if choice.get("error") is not None:
            raise AgentProviderError("Chat Completions provider reported a generation error")
        finish_reason = choice.get("finish_reason")
        if finish_reason is not None and not isinstance(finish_reason, str):
            raise AgentProviderProtocolError("Chat Completions finish_reason is malformed")
        if finish_reason == "length":
            raise AgentProviderOutputTruncated("Chat Completions output reached the token limit")
        if finish_reason == "content_filter":
            raise AgentProviderError("Chat Completions output was filtered by the provider")
        if finish_reason is not None and finish_reason not in _ACCEPTED_FINISH_REASONS:
            # e.g. OpenRouter "error" or legacy "function_call": provider drift, not the model.
            raise AgentProviderProtocolError("Chat Completions finish_reason is unsupported")
        message = choice.get("message")
        if not isinstance(message, dict) or message.get("role") != "assistant":
            raise AgentProviderProtocolError("Chat Completions message is malformed")
        self._check_reasoning(message)
        if message.get("function_call") is not None:
            raise AgentProviderProtocolError("Chat Completions legacy function_call is unsupported")
        refusal = message.get("refusal")
        if refusal is not None and not isinstance(refusal, str):
            raise AgentProviderProtocolError("Chat Completions refusal is malformed")
        if refusal:
            raise AgentOutputValidationError("model refused to produce a usable response")
        content = message.get("content")
        if content is not None and not isinstance(content, str):
            raise AgentProviderProtocolError("Chat Completions message content is unsupported")
        text = content or ""
        if _INLINE_REASONING.search(text):
            # Profiles require reasoning in dedicated fields; inline reasoning would otherwise be
            # persisted as public text and fed back (breaks both compatibility profiles).
            raise AgentProviderProtocolError("provider returned inline reasoning in content")
        if len(text) > _MAX_PROVIDER_TEXT_CHARS:
            raise AgentOutputValidationError(
                "Chat Completions text output exceeds the supported limit"
            )
        calls = self._tool_calls(message.get("tool_calls"), context)
        if finish_reason == "tool_calls" and not calls:
            raise AgentProviderProtocolError("finish_reason tool_calls without tool calls")
        if len(calls) > 1 and self._document["parallel_tool_calls"] is not True:
            # The frozen configuration forbids parallel calls. If the request carried
            # parallel_tool_calls=false, the provider ignored it (drift); if the profile cannot
            # send the flag, the model itself chose to violate the declared contract.
            if self._profile.supports_parallel_tool_calls:
                raise AgentProviderProtocolError("parallel tool calls violate the configuration")
            raise AgentOutputValidationError(
                "model emitted parallel tool calls the configuration forbids"
            )
        if not text and not calls:
            raise AgentOutputValidationError("model returned no public text or tool calls")
        usage = _chat_usage(
            document.get("usage"),
            self._accounting,
            cast(str, self._document["usage_requirement"]),
        )
        response_id = document.get("id")
        resolved_model = document.get("model")
        metadata = AgentProviderMetadata(
            self.provider_name,
            self.requested_model,
            # F03: provider metadata reaches evidence only if printable, pattern-valid and
            # not secret-like; otherwise it is dropped (never blamed on the model).
            safe_provider_label(resolved_model, _METADATA_PATTERN),
            safe_provider_label(response_id, _ID_PATTERN),
        )
        return AgentOutput(text, tuple(calls), not calls, usage, metadata)

    def _check_reasoning(self, message: dict[str, object]) -> None:
        present = any(message.get(key) for key in _REASONING_KEYS)
        if present and self._document["compatibility_profile"] == _NON_REASONING:
            raise AgentProviderProtocolError(
                "provider returned reasoning outside the configured compatibility profile"
            )
        # The reasoning-discarded profile never feeds reasoning back into the trajectory.

    def _tool_calls(self, value: object, context: AgentContext) -> list[AgentToolCall]:
        if value is None:
            return []
        if not isinstance(value, list) or len(value) > _MAX_TOOL_CALLS:
            raise AgentProviderProtocolError("Chat Completions tool_calls are malformed")
        _, aliases = self._tool_maps(context)
        calls: list[AgentToolCall] = []
        seen: set[str] = set()
        for index, item in enumerate(value):
            if not isinstance(item, dict) or item.get("type", "function") != "function":
                raise AgentProviderProtocolError("Chat Completions tool call is malformed")
            function = item.get("function")
            if not isinstance(function, dict):
                raise AgentProviderProtocolError("Chat Completions tool call is malformed")
            name = function.get("name")
            raw_arguments = function.get("arguments")
            if not isinstance(name, str) or not isinstance(raw_arguments, str):
                raise AgentProviderProtocolError("Chat Completions tool call is malformed")
            call_id = item.get("id")
            if (
                call_id is None
                or call_id == ""
                or (isinstance(call_id, str) and is_secret_like(call_id))
            ):
                # Missing, or secret-like (F03): use a deterministic correlation label instead.
                call_id = f"chaosagent-call-{context.step_number}-{index}"
            if not isinstance(call_id, str) or not _ID_PATTERN.fullmatch(call_id):
                raise AgentProviderProtocolError("Chat Completions tool call ID is malformed")
            if call_id in seen:
                raise AgentProviderProtocolError("Chat Completions tool call IDs are duplicated")
            seen.add(call_id)
            tool = aliases.get(name)
            if tool is None:
                raise AgentOutputValidationError("model requested an unauthorized function")
            arguments = parse_tool_arguments(
                raw_arguments, max_chars=_MAX_TOOL_ARGUMENT_JSON_CHARS, label=_LABEL
            )
            calls.append(
                AgentToolCall(
                    call_id,
                    cast(str, getattr(tool, "tool_id")),
                    cast(str, getattr(tool, "contract_version")),
                    arguments,
                )
            )
        return calls


def _refuse_ambient_custom_headers() -> None:
    # Deliberately os.environ (not an injected mapping): the OpenAI SDK reads os.environ.
    if os.environ.get("OPENAI_CUSTOM_HEADERS"):
        raise AgentProviderError("OPENAI_CUSTOM_HEADERS must be unset for Chat Completions")


def _response_document(response: object) -> dict[str, object]:
    try:
        if isinstance(response, Mapping):
            plain = plain_json(response)
        else:
            model_dump = getattr(response, "model_dump", None)
            if not callable(model_dump):
                raise AgentProviderProtocolError("Chat Completions response object is malformed")
            plain = model_dump(mode="json")
        if not isinstance(plain, dict):
            raise AgentProviderProtocolError("Chat Completions response object is malformed")
        return cast(dict[str, object], plain)
    except AgentProviderProtocolError:
        raise
    except Exception:
        raise AgentProviderProtocolError("Chat Completions response object is malformed") from None


def _token_count(value: object) -> int | None:
    if value is None:
        return None
    if type(value) is not int or not 0 <= value <= _SAFE_INTEGER:
        raise AgentProviderProtocolError("Chat Completions token usage is invalid")
    return value


def _chat_usage(value: object, accounting: dict[str, object], requirement: str) -> AgentUsage:
    """Experiment accounting (never billing), per the documented policy (F05).

    | Policy                    | valid usage | missing / partial / inconsistent |
    | per_token (required)      | computed    | unknown (None)                   |
    | zero_rate + required      | 0           | unknown (None)                   |
    | zero_rate + optional      | 0           | 0                                |

    Unknown cost makes the runtime end the Run as ``timed_out/cost_unavailable`` with
    ``cost_complete=false``. Malformed usage values are provider protocol drift.
    """
    zero_rate = accounting["pricing"] == "zero_rate"
    tolerant = zero_rate and requirement == "optional"
    if value is None:
        return AgentUsage(None, None, 0 if tolerant else None)
    if not isinstance(value, dict):
        raise AgentProviderProtocolError("Chat Completions usage is malformed")
    prompt = _token_count(value.get("prompt_tokens"))
    completion = _token_count(value.get("completion_tokens"))
    if prompt is None or completion is None:
        return AgentUsage(prompt, completion, 0 if tolerant else None)
    total = value.get("total_tokens")
    if total is not None and (type(total) is not int or total != prompt + completion):
        # Inconsistent accounting semantics: never guess a cost.
        return AgentUsage(prompt, completion, 0 if tolerant else None)
    cached = 0
    details = value.get("prompt_tokens_details")
    if details is not None:
        if not isinstance(details, dict):
            raise AgentProviderProtocolError("Chat Completions usage details are malformed")
        cached = _token_count(details.get("cached_tokens")) or 0
    if cached > prompt:
        raise AgentProviderProtocolError("Chat Completions cached usage exceeds prompt usage")
    if zero_rate:
        return AgentUsage(prompt, completion, 0)
    weighted = (
        (prompt - cached) * cast(int, accounting["input_rate_microusd"])
        + cached * cast(int, accounting["cached_input_rate_microusd"])
        + completion * cast(int, accounting["output_rate_microusd"])
    )
    rate_unit = cast(int, accounting["tokens_per_rate_unit"])
    cost = (weighted + rate_unit - 1) // rate_unit
    if cost > _SAFE_INTEGER:
        raise AgentProviderProtocolError("Chat Completions accounted cost exceeds the range")
    return AgentUsage(prompt, completion, cost)
