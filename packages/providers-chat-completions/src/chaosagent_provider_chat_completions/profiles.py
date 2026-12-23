"""Operator-side endpoint profiles for OpenAI-Chat-Completions-compatible hosts.

Agent Configuration v1 documents reference a profile only by ``endpoint_profile_id``; base
URLs and credential *names* live here, never in a document, and credential *values* are read
from the environment at adapter construction. A profile is immutable once released: any
change to its request dialect requires a new ``/vN`` profile ID.

Provider capability flags below are declared from public documentation and are UNVERIFIED
against the live endpoints until a recorded conformance fixture exists (Stage 1 is offline).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

Reproducibility = Literal["pinned-local-weights", "hosted-versioned", "exploratory"]
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


@dataclass(frozen=True, slots=True)
class EndpointProfile:
    profile_id: str
    provider: str
    base_url: str
    credential_env: str | None
    placeholder_credential: str | None
    model_pattern: str
    loopback_only: bool
    max_tokens_field: Literal["max_tokens", "max_completion_tokens"]
    supports_seed: bool
    supports_parallel_tool_calls: bool
    reproducibility: Reproducibility

    def __post_init__(self) -> None:
        parts = urlsplit(self.base_url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError("endpoint profile base_url must be an absolute http(s) URL")
        if parts.query or parts.fragment or parts.username or parts.password:
            raise ValueError("endpoint profile base_url must not carry queries or credentials")
        if self.loopback_only and parts.hostname not in _LOOPBACK_HOSTS:
            raise ValueError("loopback-only endpoint profile must target a loopback host")
        if (self.credential_env is None) == (self.placeholder_credential is None):
            raise ValueError("endpoint profile needs exactly one credential source")
        if self.credential_env is not None and not re.fullmatch(
            r"[A-Z][A-Z0-9_]*", self.credential_env
        ):
            raise ValueError("credential_env must be an environment variable name")
        re.compile(self.model_pattern)

    def accepts_model(self, model: str) -> bool:
        return re.fullmatch(self.model_pattern, model) is not None


ENDPOINT_PROFILES: dict[str, EndpointProfile] = {
    profile.profile_id: profile
    for profile in (
        EndpointProfile(
            profile_id="ollama-local/v0",
            provider="ollama",
            base_url="http://127.0.0.1:11434/v1/",
            credential_env=None,
            placeholder_credential="ollama-local-no-credential",
            model_pattern=r"[a-z0-9][a-z0-9._-]*(:[A-Za-z0-9._-]+)?",
            loopback_only=True,
            max_tokens_field="max_tokens",
            supports_seed=True,
            supports_parallel_tool_calls=False,
            reproducibility="pinned-local-weights",
        ),
        EndpointProfile(
            profile_id="groq/v0",
            provider="groq",
            base_url="https://api.groq.com/openai/v1/",
            credential_env="GROQ_API_KEY",
            placeholder_credential=None,
            model_pattern=r"[a-z0-9][a-z0-9._/-]*",
            loopback_only=False,
            max_tokens_field="max_completion_tokens",
            supports_seed=True,
            supports_parallel_tool_calls=True,
            reproducibility="hosted-versioned",
        ),
        EndpointProfile(
            profile_id="gemini-openai/v0",
            provider="google",
            base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
            credential_env="GEMINI_API_KEY",
            placeholder_credential=None,
            model_pattern=r"gemini-[a-z0-9.-]+",
            loopback_only=False,
            max_tokens_field="max_tokens",
            supports_seed=False,
            supports_parallel_tool_calls=False,
            reproducibility="hosted-versioned",
        ),
        EndpointProfile(
            profile_id="openrouter/v0",
            provider="openrouter",
            base_url="https://openrouter.ai/api/v1/",
            credential_env="OPENROUTER_API_KEY",
            placeholder_credential=None,
            model_pattern=r"[a-z0-9][a-z0-9._/-]*(:free)?",
            loopback_only=False,
            max_tokens_field="max_tokens",
            supports_seed=True,
            supports_parallel_tool_calls=True,
            reproducibility="exploratory",
        ),
    )
}


def endpoint_profile(profile_id: str) -> EndpointProfile:
    try:
        return ENDPOINT_PROFILES[profile_id]
    except KeyError:
        raise ValueError(f"unknown endpoint profile {profile_id!r}") from None
