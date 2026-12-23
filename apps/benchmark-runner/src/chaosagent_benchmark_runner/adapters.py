"""Explicit adapter selection keyed on (configuration schema version, adapter ID).

Review finding B4: once stored configurations can be v1, nothing may construct a provider
adapter by assumption. Every caller passes the exact set of adapter kinds it supports; an
unsupported or unknown kind is rejected before any provider client is constructed.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, cast

from chaosagent_agent_configurations import (
    AGENT_CONFIGURATION_V0_SCHEMA_VERSION,
    AGENT_CONFIGURATION_V1_SCHEMA_VERSION,
    AgentConfiguration,
)
from chaosagent_agent_runtime import AgentAdapter
from chaosagent_provider_chat_completions import ChatCompletionsAdapter
from chaosagent_provider_openai import OpenAIResponsesAdapter

from .manifest import BenchmarkError

AdapterKind = tuple[str, str]

OPENAI_RESPONSES_V0: AdapterKind = (AGENT_CONFIGURATION_V0_SCHEMA_VERSION, "openai-responses")
CHAT_COMPLETIONS_V1: AdapterKind = (
    AGENT_CONFIGURATION_V1_SCHEMA_VERSION,
    "openai-chat-completions",
)
KNOWN_ADAPTER_KINDS = frozenset({OPENAI_RESPONSES_V0, CHAT_COMPLETIONS_V1})
# Benchmark experiment manifest v0 is an OpenAI Responses v0 contract.
MANIFEST_V0_ADAPTER_KINDS = frozenset({OPENAI_RESPONSES_V0})


def adapter_kind(configuration: AgentConfiguration) -> AdapterKind:
    document = configuration.to_dict()
    adapter = document.get("adapter")
    identifier = adapter.get("id") if isinstance(adapter, dict) else None
    return (str(document.get("schema_version")), str(identifier))


def require_supported_adapter(
    configuration: AgentConfiguration, allowed: frozenset[AdapterKind]
) -> AdapterKind:
    kind = adapter_kind(configuration)
    if kind not in KNOWN_ADAPTER_KINDS:
        raise BenchmarkError(f"unknown agent adapter {kind[1]!r} for {kind[0]!r}")
    if kind not in allowed:
        raise BenchmarkError(f"agent adapter {kind[1]!r} is not permitted for this experiment")
    return kind


def require_authorized_profile(
    configuration: AgentConfiguration, authorized_profiles: frozenset[str]
) -> None:
    """Operator-controlled, fail-closed endpoint-profile authorization for v1 (R1-02/F09).

    A v1 configuration may only reach a provider through an endpoint profile the operator
    explicitly authorized for this execution. The default (empty set) authorizes nothing.
    This check is independent of the adapter-kind allow-set: both must pass.
    """
    document = configuration.to_dict()
    if document.get("schema_version") != AGENT_CONFIGURATION_V1_SCHEMA_VERSION:
        return  # v0 configurations have no endpoint profile; v0 behaviour is unchanged
    profile_id = document.get("endpoint_profile_id")
    if not isinstance(profile_id, str) or profile_id not in authorized_profiles:
        raise BenchmarkError("endpoint profile is not authorized by the operator")


def create_agent_adapter(
    configuration: AgentConfiguration,
    *,
    allowed: frozenset[AdapterKind],
    authorized_profiles: frozenset[str] = frozenset(),
    client: Any = None,
    environ: Mapping[str, str] | None = None,
) -> AgentAdapter:
    """Construct the adapter for a validated configuration; never guesses the adapter.

    Both gates run before any adapter or client is constructed: the adapter kind must be in
    ``allowed`` and, for v1, the endpoint profile must be in ``authorized_profiles``.
    """
    kind = require_supported_adapter(configuration, allowed)
    require_authorized_profile(configuration, authorized_profiles)
    if kind == OPENAI_RESPONSES_V0:
        return cast(AgentAdapter, OpenAIResponsesAdapter(configuration, client=client))
    return cast(AgentAdapter, ChatCompletionsAdapter(configuration, client=client, environ=environ))
