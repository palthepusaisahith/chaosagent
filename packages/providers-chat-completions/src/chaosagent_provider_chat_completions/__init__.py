"""OpenAI-Chat-Completions-compatible adapter for provider-neutral Agent Configuration v1."""

from .adapter import (
    ADAPTER_ID,
    ADAPTER_VERSION,
    ChatCompletionsAdapter,
    ChatCompletionsConfigurationError,
    request_digest,
)
from .profiles import ENDPOINT_PROFILES, EndpointProfile, endpoint_profile

__all__ = [
    "ADAPTER_ID",
    "ADAPTER_VERSION",
    "ENDPOINT_PROFILES",
    "ChatCompletionsAdapter",
    "ChatCompletionsConfigurationError",
    "EndpointProfile",
    "endpoint_profile",
    "request_digest",
]
