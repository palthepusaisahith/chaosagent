"""Strict Agent Configuration v0/v1 validation and RFC 8785 identity.

The v0 entry points (``canonicalize_agent_configuration``, ``digest_agent_configuration``,
``loads_agent_configuration``) accept only v0 and are unchanged. Consumers that may handle
provider-neutral v1 documents must opt in through the ``*_versioned_*`` entry points.
"""

from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files
from typing import Any, cast

import rfc8785
from jsonschema import Draft202012Validator  # type: ignore[import-untyped]

AGENT_CONFIGURATION_V0_SCHEMA_VERSION = "chaosagent.agent-configuration/v0"
AGENT_CONFIGURATION_V1_SCHEMA_VERSION = "chaosagent.agent-configuration/v1"
SUPPORTED_AGENT_CONFIGURATION_SCHEMA_VERSIONS = (
    AGENT_CONFIGURATION_V0_SCHEMA_VERSION,
    AGENT_CONFIGURATION_V1_SCHEMA_VERSION,
)


class AgentConfigurationValidationError(ValueError):
    """The configuration is malformed, unsupported, or non-canonicalizable."""


@dataclass(frozen=True, slots=True, init=False)
class AgentConfiguration:
    canonical_bytes: bytes
    digest: str

    def __init__(self) -> None:
        raise TypeError("AgentConfiguration instances require validated loading")

    def to_dict(self) -> dict[str, object]:
        value = json.loads(self.canonical_bytes)
        if not isinstance(value, dict):
            raise AssertionError("validated Agent Configuration root is not an object")
        return cast(dict[str, object], value)

    @property
    def schema_version(self) -> str:
        return cast(str, self.to_dict()["schema_version"])


@lru_cache(maxsize=1)
def _schema() -> dict[str, object]:
    parsed = json.loads(
        files("chaosagent_agent_configurations.schema")
        .joinpath("agent-configuration-v0.schema.json")
        .read_text("utf-8")
    )
    if not isinstance(parsed, dict):
        raise RuntimeError("Agent Configuration v0 schema is not an object")
    schema = cast(dict[str, object], parsed)
    Draft202012Validator.check_schema(schema)
    return schema


def agent_configuration_schema_v0() -> dict[str, object]:
    return deepcopy(_schema())


def canonicalize_agent_configuration(document: object) -> bytes:
    try:
        snapshot = deepcopy(document)
    except Exception as error:
        raise AgentConfigurationValidationError("configuration cannot be snapshotted") from error
    if not isinstance(snapshot, dict):
        raise AgentConfigurationValidationError("configuration must be an object")
    version = snapshot.get("schema_version")
    if version != AGENT_CONFIGURATION_V0_SCHEMA_VERSION:
        raise AgentConfigurationValidationError(f"unsupported schema_version {version!r}")
    errors = sorted(
        Draft202012Validator(_schema()).iter_errors(snapshot),
        key=lambda error: tuple(str(part) for part in error.absolute_path),
    )
    if errors:
        validation_error = errors[0]
        path = "$" + "".join(f"[{part!r}]" for part in validation_error.absolute_path)
        raise AgentConfigurationValidationError(
            f"invalid configuration at {path}: {validation_error.message}"
        )
    accounting = cast(dict[str, object], snapshot["token_accounting"])
    if accounting["model"] != snapshot["model"]:
        raise AgentConfigurationValidationError(
            "token_accounting model must equal the configured model snapshot"
        )
    try:
        return rfc8785.dumps(snapshot)
    except rfc8785.CanonicalizationError as error:
        raise AgentConfigurationValidationError("configuration is not RFC 8785 JSON") from error


def digest_agent_configuration(document: object) -> str:
    return "sha256:" + hashlib.sha256(canonicalize_agent_configuration(document)).hexdigest()


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise AgentConfigurationValidationError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def loads_agent_configuration(data: str | bytes) -> AgentConfiguration:
    try:
        document = json.loads(data, object_pairs_hook=_reject_duplicate_keys)
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise AgentConfigurationValidationError("malformed Agent Configuration JSON") from error
    canonical = canonicalize_agent_configuration(document)
    configuration = object.__new__(AgentConfiguration)
    object.__setattr__(configuration, "canonical_bytes", canonical)
    object.__setattr__(configuration, "digest", "sha256:" + hashlib.sha256(canonical).hexdigest())
    return configuration


@lru_cache(maxsize=1)
def _schema_v1() -> dict[str, object]:
    parsed = json.loads(
        files("chaosagent_agent_configurations.schema")
        .joinpath("agent-configuration-v1.schema.json")
        .read_text("utf-8")
    )
    if not isinstance(parsed, dict):
        raise RuntimeError("Agent Configuration v1 schema is not an object")
    schema = cast(dict[str, object], parsed)
    Draft202012Validator.check_schema(schema)
    return schema


def agent_configuration_schema_v1() -> dict[str, object]:
    return deepcopy(_schema_v1())


# v1 documents must never carry endpoints, credentials or credential names (evidence privacy).
_SECRET_LIKE_V1 = re.compile(
    r"://"  # any URL
    r"|^(sk-|sk_live_|sk_test_|rk_live_|gsk_|AIza|xai-|hf_|ghp_|github_pat_|glpat-|xox[abpr]-"
    r"|AKIA|ASIA|eyJ|pplx-|r8_|nvapi-|Bearer\s)"  # common provider key / token prefixes
    r"|^[A-Z][A-Z0-9]*_[A-Z0-9_]+$"  # environment-variable-shaped credential names
    r"|(?i:_(?:api_)?(?:key|token|secret|password))$",  # credential-name suffixes
)


# Only free-form strings can carry a credential: every other v1 field is an enum/const pinned by
# the schema, and every key is schema-defined (unknown keys are rejected before this check).
_FREE_FORM_V1_FIELDS = (
    ("agent_configuration_id",),
    ("revision",),
    ("provider",),
    ("endpoint_profile_id",),
    ("model",),
    ("token_accounting", "schedule_id"),
    ("token_accounting", "revision"),
    ("token_accounting", "model"),
)


# Runtime component-name contract (chaosagent_agent_runtime.runtime._NAME_RE, used with
# fullmatch for adapter_id and evidence model.provider). Parity is enforced by a test.
COMPONENT_NAME_PATTERN = r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$"
_COMPONENT_NAME = re.compile(COMPONENT_NAME_PATTERN)
_COMPONENT_NAME_V1_FIELDS = (("agent_configuration_id",), ("provider",))
_WHITESPACE_OR_CONTROL = re.compile(r"[\s\x00-\x1f\x7f]")


def _field_value(document: dict[str, object], field: tuple[str, ...]) -> object:
    value: object = document
    for part in field:
        value = value.get(part) if isinstance(value, dict) else None
    return value


def _field_path(field: tuple[str, ...]) -> str:
    return "$" + "".join(f"[{part!r}]" for part in field)


def _require_exact_identifiers_v1(document: dict[str, object]) -> None:
    """R1-01/F08: JSON Schema patterns run with re.search, where ``$`` also matches before a
    trailing newline. Free-form fields therefore must contain no whitespace/control characters
    (making every v1 pattern a full match), and runtime-bound names must fullmatch the runtime
    component-name contract. Messages never echo values (F02)."""
    for field in _FREE_FORM_V1_FIELDS:
        value = _field_value(document, field)
        if isinstance(value, str) and _WHITESPACE_OR_CONTROL.search(value):
            raise AgentConfigurationValidationError(
                f"invalid configuration at {_field_path(field)}: whitespace or control "
                "characters are not permitted"
            )
    for field in _COMPONENT_NAME_V1_FIELDS:
        value = _field_value(document, field)
        if not isinstance(value, str) or _COMPONENT_NAME.fullmatch(value) is None:
            raise AgentConfigurationValidationError(
                f"invalid configuration at {_field_path(field)}: violates the runtime "
                "component-name contract"
            )


def _reject_secret_like_v1(document: dict[str, object]) -> None:
    for field in _FREE_FORM_V1_FIELDS:
        value: object = document
        for part in field:
            value = value.get(part) if isinstance(value, dict) else None
        if isinstance(value, str) and (_SECRET_LIKE_V1.search(value) or "@" in value):
            path = "$" + "".join(f"[{part!r}]" for part in field)
            raise AgentConfigurationValidationError(
                f"invalid configuration at {path}: URLs, credentials and credential names are "
                "not permitted in Agent Configuration v1"
            )


def _value_free_schema_error(schema: dict[str, object], document: object) -> str | None:
    """First schema violation as JSON path + violated keyword; never echoes values (F02).

    Paths only contain schema-declared property names or array indexes: every object in the
    v0/v1 schemas forbids additional properties, so a violation is reported at its parent.
    """
    errors = sorted(
        Draft202012Validator(schema).iter_errors(document),
        key=lambda error: tuple(str(part) for part in error.absolute_path),
    )
    if not errors:
        return None
    error = errors[0]
    path = "$" + "".join(
        f"[{part}]" if isinstance(part, int) else f"[{part!r}]" for part in error.absolute_path
    )
    return f"invalid configuration at {path}: violates {error.validator!r}"


def _canonicalize_v1(snapshot: dict[str, object]) -> bytes:
    message = _value_free_schema_error(_schema_v1(), snapshot)
    if message is not None:
        raise AgentConfigurationValidationError(message)
    accounting = cast(dict[str, object], snapshot["token_accounting"])
    if accounting["model"] != snapshot["model"]:
        raise AgentConfigurationValidationError(
            "token_accounting model must equal the configured model snapshot"
        )
    _require_exact_identifiers_v1(snapshot)
    _reject_secret_like_v1(snapshot)
    if snapshot["usage_requirement"] == "optional" and accounting["pricing"] != "zero_rate":
        raise AgentConfigurationValidationError(
            "optional provider usage is only permitted with zero_rate accounting"
        )
    canonical: bytes | None = None
    try:
        canonical = rfc8785.dumps(cast(Any, snapshot))
    except rfc8785.CanonicalizationError:
        canonical = None
    if canonical is None:  # raised outside the except block (F02: no __context__)
        raise AgentConfigurationValidationError("configuration is not RFC 8785 JSON")
    return canonical


_V0_VALUE_FREE_MESSAGES = frozenset(
    {"token_accounting model must equal the configured model snapshot"}
)


def canonicalize_versioned_agent_configuration(document: object) -> bytes:
    """Canonicalize a v0 or v1 document; v0 uses the unchanged v0 path byte-for-byte.

    Errors raised here never contain document values (F02): v0 errors are re-raised in a
    value-free form without exception chaining; the v0-only entry points are unchanged.
    """
    # Every error below is raised outside any ``except`` block, so neither __cause__ nor
    # __context__ can carry a value-bearing original exception (F02).
    snapshotted = True
    try:
        snapshot = deepcopy(document)
    except Exception:
        snapshotted = False
    if not snapshotted:
        raise AgentConfigurationValidationError("configuration cannot be snapshotted")
    if not isinstance(snapshot, dict):
        raise AgentConfigurationValidationError("configuration must be an object")
    version = snapshot.get("schema_version")
    if version == AGENT_CONFIGURATION_V0_SCHEMA_VERSION:
        detail: str | None = None
        try:
            return canonicalize_agent_configuration(snapshot)
        except AgentConfigurationValidationError as error:
            detail = str(error)
            if detail not in _V0_VALUE_FREE_MESSAGES:
                detail = (
                    _value_free_schema_error(_schema(), snapshot)
                    or "configuration is not valid Agent Configuration v0"
                )
        raise AgentConfigurationValidationError(detail)
    if version == AGENT_CONFIGURATION_V1_SCHEMA_VERSION:
        return _canonicalize_v1(snapshot)
    raise AgentConfigurationValidationError("unsupported schema_version")


def digest_versioned_agent_configuration(document: object) -> str:
    return (
        "sha256:" + hashlib.sha256(canonicalize_versioned_agent_configuration(document)).hexdigest()
    )


def _reject_duplicate_keys_value_free(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise AgentConfigurationValidationError("duplicate JSON key")
        result[key] = value
    return result


def loads_versioned_agent_configuration(data: str | bytes) -> AgentConfiguration:
    """Load a v0 or v1 document. Only consumers that support v1 may call this.

    Error messages never contain document content (F02).
    """
    parsed = True
    document: object = None
    try:
        document = json.loads(data, object_pairs_hook=_reject_duplicate_keys_value_free)
    except AgentConfigurationValidationError:
        raise  # duplicate key: already value-free and raised without a context
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError, ValueError):
        # ValueError also covers oversized integer literals (int max-str-digits).
        parsed = False
    if not parsed:
        raise AgentConfigurationValidationError("malformed Agent Configuration JSON")
    canonical = canonicalize_versioned_agent_configuration(document)
    configuration = object.__new__(AgentConfiguration)
    object.__setattr__(configuration, "canonical_bytes", canonical)
    object.__setattr__(configuration, "digest", "sha256:" + hashlib.sha256(canonical).hexdigest())
    return configuration
