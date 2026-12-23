"""Pure, provider-independent translation helpers for hosted-model adapters.

Extracted from ``chaosagent_provider_openai.adapter`` (Stage 1, S1.4). Behaviour and
exception messages are byte-identical for the OpenAI Responses v0 adapter, which passes
``label="OpenAI"``; this is enforced by ``tests/python/test_v0_golden_contracts.py``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import cast

from chaosagent_agent_runtime import (
    AgentContext,
    AgentOutputValidationError,
    AgentProviderError,
)

STRICT_SCHEMA_DROPPED_KEYWORDS = frozenset({"$schema", "$id", "title", "minLength", "maxLength"})
STRICT_SCHEMA_SUPPORTED_KEYWORDS = frozenset(
    {
        "$defs",
        "$ref",
        "additionalProperties",
        "anyOf",
        "description",
        "enum",
        "exclusiveMaximum",
        "exclusiveMinimum",
        "format",
        "items",
        "maximum",
        "maxItems",
        "minimum",
        "minItems",
        "multipleOf",
        "pattern",
        "properties",
        "required",
        "type",
    }
)


# Provider-supplied identifiers that look like URLs, credentials or credential names must never
# reach evidence (F03). Mirrors the Agent Configuration v1 document rule.
SECRET_LIKE = re.compile(
    r"://|@"
    r"|^(sk-|sk_live_|sk_test_|rk_live_|gsk_|AIza|xai-|hf_|ghp_|github_pat_|glpat-|xox[abpr]-"
    r"|AKIA|ASIA|eyJ|pplx-|r8_|nvapi-|Bearer\s)"
    r"|^[A-Z][A-Z0-9]*_[A-Z0-9_]+$"  # environment-variable-shaped credential names
    r"|(?i:_(?:api_)?(?:key|token|secret|password))$",  # credential-name suffixes
)


def is_secret_like(value: str) -> bool:
    return SECRET_LIKE.search(value) is not None


def safe_provider_label(value: object, pattern: re.Pattern[str]) -> str | None:
    """Return a provider label only if it fully matches ``pattern`` and is not secret-like."""
    if isinstance(value, str) and pattern.fullmatch(value) and not is_secret_like(value):
        return value
    return None


def plain_json(value: object) -> object:
    """Convert mappings/sequences to plain dict/list recursively, keeping scalars."""
    if isinstance(value, Mapping):
        return {str(key): plain_json(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [plain_json(item) for item in value]
    return value


def compact_json(value: object) -> str:
    """Deterministic compact JSON of a plain-ified value (sorted keys)."""
    return json.dumps(plain_json(value), sort_keys=True, separators=(",", ":"))


def tool_alias(tool_id: str) -> str:
    return "chaosagent_" + tool_id.replace(".", "__").replace("-", "_")


def _reject_duplicate_argument_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def parse_tool_arguments(raw_arguments: str, *, max_chars: int, label: str) -> dict[str, object]:
    """Strictly parse model-produced function arguments (model content, not protocol)."""
    if len(raw_arguments) > max_chars:
        raise AgentOutputValidationError(f"{label} function arguments exceed the supported limit")
    try:
        arguments = json.loads(
            raw_arguments,
            object_pairs_hook=_reject_duplicate_argument_keys,
            parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)),
        )
    except (json.JSONDecodeError, RecursionError, TypeError, ValueError):
        raise AgentOutputValidationError(f"{label} function arguments are malformed JSON") from None
    if not isinstance(arguments, dict):
        raise AgentOutputValidationError(f"{label} function arguments must be an object")
    return cast(dict[str, object], arguments)


def compile_strict_tool_schema(value: object, *, label: str) -> dict[str, object]:
    """Compile the authoritative Tool schema to the strict function-schema subset."""
    compiled = _compile_schema_node(value, path="$", label=label)
    if not isinstance(compiled, dict):
        raise AgentProviderError("authorized tool schema root is invalid")
    if compiled.get("type") != "object" or "anyOf" in compiled:
        raise AgentProviderError("authorized tool schema root must be an object")
    return compiled


def _compile_schema_node(value: object, *, path: str, label: str) -> object:
    if isinstance(value, Mapping):
        source = dict(value)
        unsupported = (
            set(source) - STRICT_SCHEMA_SUPPORTED_KEYWORDS - STRICT_SCHEMA_DROPPED_KEYWORDS
        )
        if unsupported:
            raise AgentProviderError(f"authorized tool schema is not {label} strict-compatible")
        compiled: dict[str, object] = {}
        for key, item in source.items():
            if key in STRICT_SCHEMA_DROPPED_KEYWORDS:
                continue
            if key in {"properties", "$defs"}:
                if not isinstance(item, Mapping):
                    raise AgentProviderError("authorized tool schema is malformed")
                compiled[key] = {
                    str(name): _compile_schema_node(child, path=f"{path}.{key}.{name}", label=label)
                    for name, child in item.items()
                }
            elif key in {"items"}:
                compiled[key] = _compile_schema_node(item, path=f"{path}.{key}", label=label)
            elif key == "anyOf":
                if not isinstance(item, list) or not item:
                    raise AgentProviderError("authorized tool schema is malformed")
                compiled[key] = [
                    _compile_schema_node(child, path=f"{path}.anyOf", label=label) for child in item
                ]
            else:
                compiled[key] = plain_json(item)
        if "enum" in compiled and "type" not in compiled:
            enum_values = compiled["enum"]
            if (
                isinstance(enum_values, list)
                and enum_values
                and all(isinstance(item, str) for item in enum_values)
            ):
                compiled["type"] = "string"
            else:
                raise AgentProviderError("authorized tool enum has no representable strict type")
        if compiled.get("type") == "object":
            properties = compiled.get("properties")
            required = compiled.get("required")
            if (
                not isinstance(properties, dict)
                or not isinstance(required, list)
                or set(required) != set(properties)
                or compiled.get("additionalProperties") is not False
            ):
                raise AgentProviderError(f"authorized tool object is not {label} strict-compatible")
        reference = compiled.get("$ref")
        if reference is not None and (
            not isinstance(reference, str) or not reference.startswith("#/$defs/")
        ):
            raise AgentProviderError("authorized tool schema reference is unsupported")
        return compiled
    if isinstance(value, list):
        return [_compile_schema_node(item, path=path, label=label) for item in value]
    return value


# --------------------------------------------------------------------------- trajectory


@dataclass(frozen=True, slots=True)
class TrajectoryToolCall:
    call_id: str
    tool_id: str
    arguments_json: str


@dataclass(frozen=True, slots=True)
class AssistantTurn:
    """One durable assistant turn: text (may be empty) followed by its tool calls."""

    text: str | None
    calls: tuple[TrajectoryToolCall, ...]


@dataclass(frozen=True, slots=True)
class ToolOutcomeTurn:
    """One durable tool outcome; ``repeat`` > 0 marks a retry/approval re-delivery."""

    call_id: str
    encoded: str
    repeat: int


def iter_trajectory(context: AgentContext) -> Iterator[AssistantTurn | ToolOutcomeTurn]:
    """Validate and walk the provider-neutral durable trajectory in order.

    Raises the same sanitized ``AgentProviderError("durable trajectory is malformed")`` at the
    same points as the original Responses v0 translation.
    """
    call_ids: dict[str, str] = {}
    result_counts: dict[str, int] = {}
    for turn in context.trajectory:
        kind = turn.get("kind")
        if kind == "assistant":
            raw_text = turn.get("text")
            text = raw_text if isinstance(raw_text, str) else None
            calls = turn.get("tool_calls")
            if not isinstance(calls, list | tuple):
                raise AgentProviderError("durable trajectory is malformed")
            translated: list[TrajectoryToolCall] = []
            for call in calls:
                if not isinstance(call, Mapping):
                    raise AgentProviderError("durable trajectory is malformed")
                logical_id = call.get("logical_call_id")
                call_id = call.get("call_id")
                tool_id = call.get("tool_id")
                arguments = call.get("arguments")
                if not all(isinstance(value, str) for value in (logical_id, call_id, tool_id)):
                    raise AgentProviderError("durable trajectory is malformed")
                assert isinstance(logical_id, str)
                assert isinstance(call_id, str)
                assert isinstance(tool_id, str)
                call_ids[logical_id] = call_id
                translated.append(TrajectoryToolCall(call_id, tool_id, compact_json(arguments)))
            yield AssistantTurn(text, tuple(translated))
            continue
        if kind != "tool":
            raise AgentProviderError("durable trajectory is malformed")
        logical = turn.get("logical_call_id")
        if not isinstance(logical, str) or logical not in call_ids:
            raise AgentProviderError("durable trajectory is malformed")
        count = result_counts.get(logical, 0)
        result_counts[logical] = count + 1
        outcome = {
            "outcome": turn.get("outcome"),
            "output": turn.get("output"),
            "error": turn.get("error"),
            "approval_id": turn.get("approval_id"),
        }
        yield ToolOutcomeTurn(call_ids[logical], compact_json(outcome), count)
