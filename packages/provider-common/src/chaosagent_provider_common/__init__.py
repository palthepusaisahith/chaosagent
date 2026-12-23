"""Shared, pure translation helpers for ChaosAgent hosted-model adapters."""

from .translation import (
    SECRET_LIKE,
    STRICT_SCHEMA_DROPPED_KEYWORDS,
    STRICT_SCHEMA_SUPPORTED_KEYWORDS,
    AssistantTurn,
    ToolOutcomeTurn,
    TrajectoryToolCall,
    compact_json,
    compile_strict_tool_schema,
    is_secret_like,
    iter_trajectory,
    parse_tool_arguments,
    plain_json,
    safe_provider_label,
    tool_alias,
)

__all__ = [
    "SECRET_LIKE",
    "STRICT_SCHEMA_DROPPED_KEYWORDS",
    "STRICT_SCHEMA_SUPPORTED_KEYWORDS",
    "AssistantTurn",
    "ToolOutcomeTurn",
    "TrajectoryToolCall",
    "compact_json",
    "compile_strict_tool_schema",
    "is_secret_like",
    "iter_trajectory",
    "parse_tool_arguments",
    "plain_json",
    "safe_provider_label",
    "tool_alias",
]
