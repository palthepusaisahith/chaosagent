"""Load and canonically identify immutable Agent Configuration documents."""

from .configuration import (
    AGENT_CONFIGURATION_V0_SCHEMA_VERSION,
    AGENT_CONFIGURATION_V1_SCHEMA_VERSION,
    SUPPORTED_AGENT_CONFIGURATION_SCHEMA_VERSIONS,
    AgentConfiguration,
    AgentConfigurationValidationError,
    agent_configuration_schema_v0,
    agent_configuration_schema_v1,
    canonicalize_agent_configuration,
    canonicalize_versioned_agent_configuration,
    digest_agent_configuration,
    digest_versioned_agent_configuration,
    loads_agent_configuration,
    loads_versioned_agent_configuration,
)

__all__ = [
    "AGENT_CONFIGURATION_V0_SCHEMA_VERSION",
    "AGENT_CONFIGURATION_V1_SCHEMA_VERSION",
    "SUPPORTED_AGENT_CONFIGURATION_SCHEMA_VERSIONS",
    "AgentConfiguration",
    "AgentConfigurationValidationError",
    "agent_configuration_schema_v0",
    "agent_configuration_schema_v1",
    "canonicalize_agent_configuration",
    "canonicalize_versioned_agent_configuration",
    "digest_agent_configuration",
    "digest_versioned_agent_configuration",
    "loads_agent_configuration",
    "loads_versioned_agent_configuration",
]
