"""S1.1: provider-neutral Agent Configuration v1 with an unchanged v0 path."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, cast

import pytest
from chaosagent_agent_configurations import (
    AGENT_CONFIGURATION_V0_SCHEMA_VERSION,
    AGENT_CONFIGURATION_V1_SCHEMA_VERSION,
    AgentConfigurationValidationError,
    agent_configuration_schema_v1,
    canonicalize_agent_configuration,
    canonicalize_versioned_agent_configuration,
    digest_agent_configuration,
    digest_versioned_agent_configuration,
    loads_agent_configuration,
    loads_versioned_agent_configuration,
)
from jsonschema import Draft202012Validator  # type: ignore[import-untyped]

ROOT = Path(__file__).resolve().parents[2]
V0_CONFIGURATIONS = sorted(
    (ROOT / "benchmarks/shipment-refund/agent-configurations").glob("*.json")
)


def v1_zero_rate() -> dict[str, Any]:
    return {
        "schema_version": "chaosagent.agent-configuration/v1",
        "agent_configuration_id": "ollama-gpt-oss-20b",
        "revision": "1",
        "provider": "ollama",
        "adapter": {"id": "openai-chat-completions", "version": "v0"},
        "endpoint_profile_id": "ollama-local/v0",
        "model": "gpt-oss:20b",
        "compatibility_profile": "chat-completions-tools-reasoning-discarded/v0",
        "token_accounting": {
            "schema_version": "chaosagent.token-accounting/v1",
            "schedule_id": "local-zero-rate",
            "revision": "2026-12-18",
            "model": "gpt-oss:20b",
            "pricing": "zero_rate",
            "unit": "microusd",
        },
        "usage_requirement": "optional",
        "timeout_ms": 120000,
        "max_output_tokens": 2048,
        "temperature": 0,
        "seed": 1616,
        "parallel_tool_calls": False,
        "tool_schema_strict": False,
        "max_retries": 0,
    }


def v1_per_token() -> dict[str, Any]:
    document = v1_zero_rate()
    document.update(
        {
            "agent_configuration_id": "groq-gpt-oss-20b",
            "provider": "groq",
            "endpoint_profile_id": "groq/v0",
            "model": "openai/gpt-oss-20b",
            "usage_requirement": "required",
            "seed": None,
            "temperature": None,
            "tool_schema_strict": True,
            "token_accounting": {
                "schema_version": "chaosagent.token-accounting/v1",
                "schedule_id": "groq-free-tier",
                "revision": "2026-12-18",
                "model": "openai/gpt-oss-20b",
                "pricing": "per_token",
                "unit": "microusd",
                "tokens_per_rate_unit": 1000000,
                "rounding": "ceiling_per_response",
                "input_rate_microusd": 0,
                "cached_input_rate_microusd": 0,
                "output_rate_microusd": 0,
            },
        }
    )
    return document


def test_v1_schema_is_valid_draft_2020_12() -> None:
    Draft202012Validator.check_schema(agent_configuration_schema_v1())


@pytest.mark.parametrize("factory", [v1_zero_rate, v1_per_token])
def test_valid_v1_documents_load_with_stable_identity(factory: Any) -> None:
    document = factory()
    loaded = loads_versioned_agent_configuration(json.dumps(document))
    assert loaded.schema_version == AGENT_CONFIGURATION_V1_SCHEMA_VERSION
    assert loaded.to_dict() == document
    reordered = json.dumps(dict(reversed(list(document.items()))), indent=2)
    assert loads_versioned_agent_configuration(reordered).digest == loaded.digest
    assert digest_versioned_agent_configuration(document) == loaded.digest


@pytest.mark.parametrize("factory", [v1_zero_rate, v1_per_token])
def test_v0_entry_points_still_reject_v1(factory: Any) -> None:
    """B4: v0-only consumers (export v0, manifest v0, control plane) stay closed to v1."""
    document = factory()
    with pytest.raises(AgentConfigurationValidationError, match="unsupported schema_version"):
        loads_agent_configuration(json.dumps(document))
    with pytest.raises(AgentConfigurationValidationError, match="unsupported schema_version"):
        canonicalize_agent_configuration(document)
    with pytest.raises(AgentConfigurationValidationError, match="unsupported schema_version"):
        digest_agent_configuration(document)


@pytest.mark.parametrize("path", V0_CONFIGURATIONS, ids=lambda path: path.name)
def test_versioned_loader_is_byte_identical_for_committed_v0(path: Path) -> None:
    data = path.read_bytes()
    v0 = loads_agent_configuration(data)
    versioned = loads_versioned_agent_configuration(data)
    assert versioned.canonical_bytes == v0.canonical_bytes
    assert versioned.digest == v0.digest
    assert versioned.schema_version == AGENT_CONFIGURATION_V0_SCHEMA_VERSION
    assert canonicalize_versioned_agent_configuration(json.loads(data)) == v0.canonical_bytes


def _mutate(path: tuple[str, ...], value: object, *, delete: bool = False) -> dict[str, Any]:
    document = v1_zero_rate()
    target: Any = document
    for part in path[:-1]:
        target = target[part]
    if delete:
        del target[path[-1]]
    else:
        target[path[-1]] = value
    return document


INVALID_V1 = {
    "base_url_field": _mutate(("base_url",), "http://127.0.0.1:11434/v1"),
    "api_key_field": _mutate(("api_key",), "sk-not-allowed"),
    "credential_env_field": _mutate(("credential_env",), "GROQ_API_KEY"),
    "store_field": _mutate(("store",), False),
    "uppercase_provider": _mutate(("provider",), "Ollama"),
    "unversioned_profile": _mutate(("endpoint_profile_id",), "ollama-local"),
    "url_as_profile": _mutate(("endpoint_profile_id",), "http://x/v1"),
    "model_whitespace": _mutate(("model",), "gpt oss"),
    "unknown_adapter": _mutate(("adapter", "id"), "openai-responses"),
    "adapter_version": _mutate(("adapter", "version"), "v1"),
    "unknown_profile": _mutate(("compatibility_profile",), "anything/v0"),
    "retries": _mutate(("max_retries",), 1),
    "seed_float": _mutate(("seed",), 1.5),
    "seed_negative": _mutate(("seed",), -1),
    "temperature_high": _mutate(("temperature",), 2.5),
    "missing_seed": _mutate(("seed",), None, delete=True),
    "unknown_usage_requirement": _mutate(("usage_requirement",), "sometimes"),
    "zero_rate_with_rates": _mutate(("token_accounting", "input_rate_microusd"), 0),
    "model_url": _mutate(("model",), "https://attacker.example.com/v1"),
    "model_userinfo": _mutate(("model",), "user:sk-secretpassword@api.example.com"),
    "model_openai_key": _mutate(("model",), "sk-proj-AAAAAAAAAAAAAAAA"),
    "model_groq_key": _mutate(("model",), "gsk_AAAAAAAAAAAAAAAAAAAA"),
    "model_google_key": _mutate(("model",), "AIzaSyAAAAAAAAAAAAAAAAAAAA"),
    "id_env_name": _mutate(("agent_configuration_id",), "OPENAI_API_KEY"),
    "revision_env_name": _mutate(("revision",), "GROQ_API_KEY"),
    "schedule_env_name": _mutate(("token_accounting", "schedule_id"), "GEMINI_API_KEY"),
    "id_mixed_credential_name": _mutate(("agent_configuration_id",), "service_api_key"),
    "schedule_token_suffix": _mutate(("token_accounting", "schedule_id"), "Prod_Token"),
    "accounting_model_url": _mutate(("token_accounting", "model"), "http://x/y"),
    "accounting_v0": _mutate(
        ("token_accounting", "schema_version"), "chaosagent.token-accounting/v0"
    ),
}


@pytest.mark.parametrize("name", sorted(INVALID_V1))
def test_invalid_v1_documents_are_rejected(name: str) -> None:
    with pytest.raises(AgentConfigurationValidationError):
        loads_versioned_agent_configuration(json.dumps(INVALID_V1[name]))


def test_v1_semantic_rules() -> None:
    mismatch = v1_zero_rate()
    mismatch["token_accounting"]["model"] = "other-model"
    with pytest.raises(AgentConfigurationValidationError, match="must equal"):
        loads_versioned_agent_configuration(json.dumps(mismatch))
    optional_billed = v1_per_token()
    optional_billed["usage_requirement"] = "optional"
    with pytest.raises(AgentConfigurationValidationError, match="zero_rate"):
        loads_versioned_agent_configuration(json.dumps(optional_billed))
    negative = v1_per_token()
    negative["token_accounting"]["output_rate_microusd"] = -1
    with pytest.raises(AgentConfigurationValidationError):
        loads_versioned_agent_configuration(json.dumps(negative))


def test_versioned_loader_rejects_unknown_versions_and_duplicates() -> None:
    unknown = copy.deepcopy(v1_zero_rate())
    unknown["schema_version"] = "chaosagent.agent-configuration/v2"
    with pytest.raises(AgentConfigurationValidationError, match="unsupported schema_version"):
        loads_versioned_agent_configuration(json.dumps(unknown))
    with pytest.raises(AgentConfigurationValidationError, match="duplicate"):
        loads_versioned_agent_configuration('{"schema_version":"a","schema_version":"b"}')
    with pytest.raises(AgentConfigurationValidationError, match="must be an object"):
        canonicalize_versioned_agent_configuration([1])


def test_v1_schema_bytes_match_the_s1_1_pin() -> None:
    """S1.1-owned pin, kept separate from the closed pre-S1 v0 golden inventory (F07)."""
    import hashlib

    pin_path = ROOT / "tests/python/fixtures/golden/agent_configuration_v1_schema.pin.json"
    pins = {
        key: value
        for key, value in json.loads(pin_path.read_text("utf-8")).items()
        if not key.startswith("_")
    }
    assert len(pins) == 1
    for relative, recorded in pins.items():
        data = (ROOT / relative).read_bytes().replace(b"\r\n", b"\n")
        assert hashlib.sha256(data).hexdigest() == recorded["raw_sha256"]


# --------------------------------------------------------------------------- F02 confidentiality

SECRET = "sk-test-CONFIDENTIAL-9f8e7d6c5b4a"


def _secret_cases() -> dict[str, str]:
    def dumped(document: dict[str, Any]) -> str:
        return json.dumps(document)

    cases: dict[str, str] = {}
    for path in (
        ("model",),
        ("agent_configuration_id",),
        ("revision",),
        ("provider",),
        ("endpoint_profile_id",),
        ("compatibility_profile",),
        ("usage_requirement",),
        ("adapter", "id"),
        ("token_accounting", "model"),
        ("token_accounting", "schedule_id"),
        ("schema_version",),
    ):
        cases["value:" + ".".join(path)] = dumped(_mutate(path, SECRET))
    cases["unknown_key_name"] = dumped(_mutate((SECRET,), "x"))
    cases["unknown_key_value"] = dumped(_mutate(("notes",), SECRET))
    cases["nested_unknown_key"] = dumped(_mutate(("token_accounting", SECRET), 1))
    cases["duplicate_key"] = '{"' + SECRET + '": 1, "' + SECRET + '": 2}'
    cases["malformed_json"] = '{"model": "' + SECRET + '", '
    v0 = json.loads(V0_CONFIGURATIONS[0].read_text("utf-8"))
    cases["v0_model_enum"] = json.dumps({**v0, "model": SECRET})
    cases["v0_unknown_key"] = json.dumps({**v0, SECRET: True})
    cases["v0_accounting_rate"] = json.dumps(
        {**v0, "token_accounting": {**v0["token_accounting"], "unit": SECRET}}
    )
    return cases


SECRET_CASES = _secret_cases()


@pytest.mark.parametrize("name", sorted(SECRET_CASES))
def test_rejected_values_are_never_disclosed_by_versioned_validation(name: str) -> None:
    import traceback

    with pytest.raises(AgentConfigurationValidationError) as raised:
        loads_versioned_agent_configuration(SECRET_CASES[name])
    rendered = "".join(traceback.format_exception(raised.value))
    assert SECRET not in rendered, rendered
    assert "CONFIDENTIAL" not in rendered
    # Walk the raw chain too: __context__ is retained even when tracebacks suppress it.
    seen: list[BaseException] = []
    error: BaseException | None = raised.value
    while error is not None and error not in seen:
        seen.append(error)
        assert "CONFIDENTIAL" not in repr(error) and "CONFIDENTIAL" not in str(error.args)
        assert "CONFIDENTIAL" not in repr(getattr(error, "doc", ""))
        error = error.__cause__ or error.__context__
    assert raised.value.__cause__ is None and raised.value.__context__ is None


def test_oversized_integer_literal_is_a_validation_error() -> None:
    with pytest.raises(AgentConfigurationValidationError, match="malformed"):
        loads_versioned_agent_configuration('{"seed": 1' + "0" * 5000 + "}")


def test_value_free_errors_still_identify_the_location() -> None:
    with pytest.raises(AgentConfigurationValidationError) as raised:
        loads_versioned_agent_configuration(json.dumps(_mutate(("seed",), "seven")))
    assert str(raised.value) == "invalid configuration at $['seed']: violates 'type'"


# --------------------------------------------------------------------------- F08 identifiers

ACCEPTED_IDS = ["a", "a1", "a.b", "a-b", "a_b", "a1.b2-c3_d4", "a" * 128]
REJECTED_IDS = ["", "A", "aB", "1a", "-a", "a-", "a--b", "a.-b", "a:b", "a b", "a" * 129]


@pytest.mark.parametrize("identifier", ACCEPTED_IDS)
def test_v1_identifier_boundary_accepts_runtime_names(identifier: str) -> None:
    from chaosagent_agent_runtime.runtime import _require_name

    loads_versioned_agent_configuration(
        json.dumps(_mutate(("agent_configuration_id",), identifier))
    )
    _require_name(identifier, "adapter_id")  # the runtime accepts every v1-accepted ID


@pytest.mark.parametrize("identifier", REJECTED_IDS)
def test_v1_identifier_boundary_rejects_runtime_incompatible_ids(identifier: str) -> None:
    with pytest.raises(AgentConfigurationValidationError):
        loads_versioned_agent_configuration(
            json.dumps(_mutate(("agent_configuration_id",), identifier))
        )


@pytest.mark.parametrize("provider", ["a" * 65, "Groq", "groq-", "gr--oq", "1groq", "gr:oq"])
def test_v1_provider_boundary_rejects_runtime_incompatible_names(provider: str) -> None:
    with pytest.raises(AgentConfigurationValidationError):
        loads_versioned_agent_configuration(json.dumps(_mutate(("provider",), provider)))


def test_v1_accepted_ids_and_providers_always_satisfy_the_runtime_contract() -> None:
    import random

    from chaosagent_agent_runtime.runtime import AgentOutputValidationError, _require_name

    rng = random.Random(20261219)
    alphabet = "abcAZ019._-:"
    checked = 0
    for _ in range(3000):
        candidate = "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 8)))
        for field in ("agent_configuration_id", "provider"):
            try:
                loads_versioned_agent_configuration(json.dumps(_mutate((field,), candidate)))
            except AgentConfigurationValidationError:
                continue
            checked += 1
            try:
                _require_name(candidate, field)
            except AgentOutputValidationError:
                pytest.fail(f"v1 accepted {field}={candidate!r} that the runtime rejects")
    assert checked > 50


def test_v0_identifier_contract_is_unchanged() -> None:
    """F08 changes only v1; the v0 schema keeps its broader catalog-ID pattern."""
    v0 = json.loads(V0_CONFIGURATIONS[0].read_text("utf-8"))
    loads_agent_configuration(json.dumps({**v0, "agent_configuration_id": "Agent:Upper-1"}))


# --------------------------------------------------------------------------- R1-01 (F08)


def test_component_name_pattern_is_the_runtime_contract() -> None:
    from chaosagent_agent_configurations.configuration import COMPONENT_NAME_PATTERN
    from chaosagent_agent_runtime.runtime import _NAME_RE

    assert COMPONENT_NAME_PATTERN == _NAME_RE.pattern
    schema = agent_configuration_schema_v1()
    defs = cast(dict[str, Any], schema["$defs"])
    assert defs["componentName"]["pattern"] == _NAME_RE.pattern


FREE_FORM_FIELDS = [
    ("agent_configuration_id",),
    ("revision",),
    ("provider",),
    ("endpoint_profile_id",),
    ("model",),
    ("token_accounting", "schedule_id"),
    ("token_accounting", "revision"),
    ("token_accounting", "model"),
]
WHITESPACE_VARIANTS = [
    "{}\n",
    "{}\r\n",
    " {}",
    "{} ",
    "{}\t",
    "{}\x0b",
    "{}\x00",
    "{}\u00a0",
    "{}\u2028",
]


@pytest.mark.parametrize("field", FREE_FORM_FIELDS, ids=lambda field: ".".join(field))
@pytest.mark.parametrize("variant", WHITESPACE_VARIANTS, ids=repr)
def test_whitespace_and_control_characters_are_rejected_everywhere(
    field: tuple[str, ...], variant: str
) -> None:
    document = v1_zero_rate()
    target: Any = document
    for part in field[:-1]:
        target = target[part]
    target[field[-1]] = variant.format(target[field[-1]])
    if field[-1] == "model":  # keep both model fields equal so only whitespace can fail
        document["model"] = document["token_accounting"]["model"] = variant.format("gpt-oss:20b")
    with pytest.raises(AgentConfigurationValidationError) as raised:
        loads_versioned_agent_configuration(json.dumps(document))
    assert "CONFIDENTIAL" not in str(raised.value)


def _accepts(field: str, value: str) -> bool:
    try:
        loads_versioned_agent_configuration(json.dumps(_mutate((field,), value)))
    except AgentConfigurationValidationError:
        return False
    return True


def _runtime_accepts_name(value: str) -> bool:
    from chaosagent_agent_runtime.runtime import AgentOutputValidationError, _require_name

    try:
        _require_name(value, "name")
    except AgentOutputValidationError:
        return False
    return True


def test_identifier_and_provider_validation_equals_the_runtime_contract() -> None:
    """Bidirectional property test incl. whitespace/newlines: v1 accepts <=> runtime accepts."""
    import random
    import re

    from chaosagent_agent_runtime.runtime import AgentOutputValidationError, _require_id

    checkpoint_revision = re.compile(r"^[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*$")
    rng = random.Random(20261221)
    alphabet = "abz09.-_:A \n\t\r\x0b\u00a0"
    accepted = {"agent_configuration_id": 0, "provider": 0, "revision": 0}
    for _ in range(4000):
        candidate = "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 7)))
        if rng.random() < 0.15:
            candidate += "\n"  # the exact re.search `$` trap
        runtime_ok = _runtime_accepts_name(candidate)
        for field, limit in (("agent_configuration_id", 128), ("provider", 64)):
            v1_ok = _accepts(field, candidate)
            assert v1_ok == (runtime_ok and len(candidate) <= limit), (field, repr(candidate))
            accepted[field] += v1_ok
        if _accepts("revision", candidate):
            accepted["revision"] += 1
            assert checkpoint_revision.fullmatch(candidate), repr(candidate)
            try:
                _require_id(candidate, "adapter_version")
            except AgentOutputValidationError:
                pytest.fail(f"v1 accepted revision {candidate!r} that the runtime rejects")
    assert min(accepted.values()) > 50, accepted


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("agent_configuration_id", "a" * 128),
        ("provider", "a" * 64),
        ("revision", "A" * 64),
    ],
)
def test_maximum_length_identifiers_are_accepted(field: str, value: str) -> None:
    assert _accepts(field, value)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("agent_configuration_id", "a" * 129),
        ("provider", "a" * 65),
        ("revision", "A" * 65),
    ],
)
def test_over_length_identifiers_are_rejected(field: str, value: str) -> None:
    assert not _accepts(field, value)
