"""S1.6: explicit adapter selection; unsupported kinds never construct a provider (B4)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import chaosagent_benchmark_runner.adapters as adapters_module
import chaosagent_benchmark_runner.runner as runner_module
import pytest
from chaosagent_agent_configurations import (
    AgentConfiguration,
    loads_agent_configuration,
    loads_versioned_agent_configuration,
)
from chaosagent_benchmark_runner.adapters import (
    CHAT_COMPLETIONS_V1,
    KNOWN_ADAPTER_KINDS,
    MANIFEST_V0_ADAPTER_KINDS,
    OPENAI_RESPONSES_V0,
    adapter_kind,
    create_agent_adapter,
    require_supported_adapter,
)
from chaosagent_benchmark_runner.manifest import BenchmarkError
from chaosagent_provider_chat_completions import ChatCompletionsAdapter
from chaosagent_provider_openai import OpenAIResponsesAdapter
from test_agent_configuration_v1 import v1_zero_rate
from test_benchmark_runner import ROOT, experiment

V0_PATH = Path(ROOT) / "benchmarks/shipment-refund/agent-configurations/gpt-4o-2024-08-06.v0.json"


def _v0() -> AgentConfiguration:
    return loads_agent_configuration(V0_PATH.read_bytes())


def _v1() -> AgentConfiguration:
    return loads_versioned_agent_configuration(json.dumps(v1_zero_rate()))


def _forbid_construction(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_: object, **__: object) -> None:
        raise AssertionError("a provider adapter was constructed for a rejected kind")

    monkeypatch.setattr(adapters_module, "OpenAIResponsesAdapter", refuse)
    monkeypatch.setattr(adapters_module, "ChatCompletionsAdapter", refuse)


def test_kinds_are_derived_from_version_and_adapter_id() -> None:
    assert adapter_kind(_v0()) == OPENAI_RESPONSES_V0
    assert adapter_kind(_v1()) == CHAT_COMPLETIONS_V1
    assert MANIFEST_V0_ADAPTER_KINDS == frozenset({OPENAI_RESPONSES_V0})
    assert KNOWN_ADAPTER_KINDS == frozenset({OPENAI_RESPONSES_V0, CHAT_COMPLETIONS_V1})


def test_factory_builds_the_declared_adapter_only() -> None:
    assert isinstance(
        create_agent_adapter(_v0(), allowed=MANIFEST_V0_ADAPTER_KINDS, client=object()),
        OpenAIResponsesAdapter,
    )
    assert isinstance(
        create_agent_adapter(
            _v1(),
            allowed=KNOWN_ADAPTER_KINDS,
            authorized_profiles=frozenset({"ollama-local/v0"}),
            client=object(),
        ),
        ChatCompletionsAdapter,
    )


def test_v1_is_rejected_for_manifest_v0_before_construction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_construction(monkeypatch)
    with pytest.raises(BenchmarkError, match="not permitted"):
        create_agent_adapter(_v1(), allowed=MANIFEST_V0_ADAPTER_KINDS, client=object())


def test_unknown_kind_is_rejected_before_construction(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_construction(monkeypatch)
    mystery = cast(
        AgentConfiguration,
        SimpleNamespace(
            to_dict=lambda: {
                "schema_version": "chaosagent.agent-configuration/v1",
                "adapter": {"id": "mystery"},
            }
        ),
    )
    with pytest.raises(BenchmarkError, match="unknown agent adapter"):
        create_agent_adapter(mystery, allowed=KNOWN_ADAPTER_KINDS)
    with pytest.raises(BenchmarkError, match="unknown agent adapter"):
        require_supported_adapter(mystery, KNOWN_ADAPTER_KINDS)


def test_runner_rejects_unpermitted_cell_adapters_before_database_or_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = experiment("factory-precheck", trials_per_cell=1)
    original = runner_module._cell_assets

    def v1_cells(document: dict[str, Any], cell: dict[str, Any]) -> tuple[Any, Any, Any]:
        scenario, truth, _ = original(document, cell)
        return scenario, truth, _v1()

    monkeypatch.setattr(runner_module, "_cell_assets", v1_cells)

    def no_database(*_: object, **__: object) -> None:
        raise AssertionError("database touched before the adapter pre-check")

    monkeypatch.setattr(runner_module, "preflight_database", no_database)
    for key in ("CI", "GITHUB_ACTIONS", "GITLAB_CI", "TF_BUILD", "BUILD_BUILDID"):
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(BenchmarkError, match="not permitted"):
        runner_module.execute_experiment(
            cast(Any, object()),
            plan,
            ROOT,
            allow_live=True,
            _client_factory=lambda model: object(),
        )


@pytest.mark.parametrize(
    "profile_id", ["ollama-local/v0", "groq/v0", "gemini-openai/v0", "openrouter/v0"]
)
def test_factory_preserves_the_explicit_endpoint_profile(profile_id: str) -> None:
    from test_chat_completions_provider import PROFILE_CONFIGS

    configuration = loads_versioned_agent_configuration(json.dumps(PROFILE_CONFIGS[profile_id]()))
    built = create_agent_adapter(
        configuration,
        allowed=KNOWN_ADAPTER_KINDS,
        authorized_profiles=frozenset({profile_id}),
        client=object(),
    )
    assert isinstance(built, ChatCompletionsAdapter)
    assert built.endpoint_profile.profile_id == profile_id


# --------------------------------------------------------------------------- R1-02 (F09)

ALL_PROFILES = ["ollama-local/v0", "groq/v0", "gemini-openai/v0", "openrouter/v0"]


def _profile_config(profile_id: str) -> AgentConfiguration:
    from test_chat_completions_provider import PROFILE_CONFIGS

    return loads_versioned_agent_configuration(json.dumps(PROFILE_CONFIGS[profile_id]()))


@pytest.mark.parametrize("profile_id", ALL_PROFILES)
def test_default_authorization_is_fail_closed_before_construction(
    profile_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_construction(monkeypatch)
    with pytest.raises(BenchmarkError, match="not authorized"):
        create_agent_adapter(_profile_config(profile_id), allowed=KNOWN_ADAPTER_KINDS)


@pytest.mark.parametrize("authorized", ALL_PROFILES)
def test_authorizing_one_profile_never_authorizes_another(
    authorized: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for candidate in ALL_PROFILES:
        if candidate == authorized:
            built = create_agent_adapter(
                _profile_config(candidate),
                allowed=KNOWN_ADAPTER_KINDS,
                authorized_profiles=frozenset({authorized}),
                client=object(),
            )
            assert isinstance(built, ChatCompletionsAdapter)
            continue
        with monkeypatch.context() as patched:
            _forbid_construction(patched)
            with pytest.raises(BenchmarkError, match="not authorized"):
                create_agent_adapter(
                    _profile_config(candidate),
                    allowed=KNOWN_ADAPTER_KINDS,
                    authorized_profiles=frozenset({authorized}),
                    client=object(),
                )


def test_kind_and_profile_gates_are_independent(monkeypatch: pytest.MonkeyPatch) -> None:
    every_profile = frozenset(ALL_PROFILES)
    with monkeypatch.context() as patched:
        _forbid_construction(patched)
        # Profile authorized, kind not permitted (manifest v0): still refused.
        with pytest.raises(BenchmarkError, match="not permitted"):
            create_agent_adapter(
                _v1(), allowed=MANIFEST_V0_ADAPTER_KINDS, authorized_profiles=every_profile
            )
        # Kind permitted, profile not authorized: still refused.
        with pytest.raises(BenchmarkError, match="not authorized"):
            create_agent_adapter(
                _v1(),
                allowed=KNOWN_ADAPTER_KINDS,
                authorized_profiles=every_profile - {"ollama-local/v0"},
            )
    # Both gates pass: constructed.
    assert isinstance(
        create_agent_adapter(
            _v1(), allowed=KNOWN_ADAPTER_KINDS, authorized_profiles=every_profile, client=object()
        ),
        ChatCompletionsAdapter,
    )


@pytest.mark.parametrize(
    "authorized", [frozenset(), frozenset({"ollama-local/v0"}), frozenset(ALL_PROFILES)]
)
def test_v0_behaviour_is_independent_of_profile_authorization(authorized: frozenset[str]) -> None:
    built = create_agent_adapter(
        _v0(), allowed=MANIFEST_V0_ADAPTER_KINDS, authorized_profiles=authorized, client=object()
    )
    assert isinstance(built, OpenAIResponsesAdapter)


def test_authorizing_an_unreleased_profile_still_fails_closed() -> None:
    from chaosagent_provider_chat_completions import ChatCompletionsConfigurationError

    document = v1_zero_rate()
    document["endpoint_profile_id"] = "unreleased/v0"
    configuration = loads_versioned_agent_configuration(json.dumps(document))
    with pytest.raises(ChatCompletionsConfigurationError, match="unknown endpoint profile"):
        create_agent_adapter(
            configuration,
            allowed=KNOWN_ADAPTER_KINDS,
            authorized_profiles=frozenset({"unreleased/v0"}),
            client=object(),
        )
