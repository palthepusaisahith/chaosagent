"""OpenAI Responses API adapter isolated from the provider-neutral runtime."""

from .adapter import OpenAIResponsesAdapter, OpenAIResponsesConfigurationError

__all__ = ["OpenAIResponsesAdapter", "OpenAIResponsesConfigurationError"]
