"""Direct Responses adapter version gate."""

import json

import pytest
from chaosagent_agent_configurations import loads_versioned_agent_configuration
from test_agent_configuration_v1 import v1_zero_rate


def test_openai_responses_adapter_refuses_non_v0_before_any_client() -> None:
    from chaosagent_provider_openai import (
        OpenAIResponsesAdapter,
        OpenAIResponsesConfigurationError,
    )

    v1 = loads_versioned_agent_configuration(json.dumps(v1_zero_rate()))
    with pytest.raises(OpenAIResponsesConfigurationError, match="v0"):
        OpenAIResponsesAdapter(v1)  # no client, no credentials: version is checked first
