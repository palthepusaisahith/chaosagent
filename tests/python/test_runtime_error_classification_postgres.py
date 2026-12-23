"""S1.3: provider failure classification through the real runtime and evidence path."""

from __future__ import annotations

import json
from typing import cast

import pytest
from chaosagent_agent_runtime import (
    AgentOutputValidationError,
    AgentProviderError,
    AgentProviderOutputTruncated,
    AgentProviderProtocolError,
    AgentProviderRateLimited,
    AgentProviderTimeout,
    execute_run,
)
from chaosagent_persistence import PersistenceRepository
from sqlalchemy import Engine
from sqlalchemy.orm import Session
from test_agent_runtime_postgres import _adapter, _create_run, runtime_engine  # noqa: F401

# Every provider/adapter exception class → (Run status, reason code, run.error classification).
# Existing v0 rows must never change; new rows are infrastructure, never model failures.
CLASSIFICATION = [
    (AgentProviderTimeout("detail-timeout"), "timed_out", "provider_timeout", "agent_error"),
    (AgentProviderError("detail-generic"), "infra_error", "provider_error", "infrastructure_error"),
    (
        AgentProviderRateLimited("detail-429"),
        "infra_error",
        "provider_rate_limited",
        "infrastructure_error",
    ),
    (
        AgentProviderProtocolError("detail-protocol"),
        "infra_error",
        "provider_protocol_error",
        "infrastructure_error",
    ),
    (
        AgentProviderOutputTruncated("detail-truncated"),
        "infra_error",
        "provider_output_truncated",
        "infrastructure_error",
    ),
    (AgentOutputValidationError("detail-model"), "failed", "invalid_agent_output", "agent_error"),
    (RuntimeError("detail-unknown"), "infra_error", "provider_error", "infrastructure_error"),
]


def test_new_classes_are_provider_errors_so_v0_handlers_stay_conservative() -> None:
    for cls in (AgentProviderRateLimited, AgentProviderProtocolError, AgentProviderOutputTruncated):
        assert issubclass(cls, AgentProviderError)
        assert not issubclass(cls, AgentProviderTimeout)


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("error", "status", "code", "classification"),
    CLASSIFICATION,
    ids=[row[2] + "-" + type(row[0]).__name__ for row in CLASSIFICATION],
)
def test_provider_failures_classify_and_stay_sanitized(
    runtime_engine: Engine,  # noqa: F811
    error: Exception,
    status: str,
    code: str,
    classification: str,
) -> None:
    claimed = _create_run(runtime_engine)
    result = execute_run(runtime_engine, claimed.lease, _adapter(error))
    assert (result.status, result.error_code) == (status, code)
    with Session(runtime_engine) as session:
        repository = PersistenceRepository(session)
        documents = [row.event.to_dict() for row in repository.fetch_events(claimed.run.run_id)]
        run = repository.get_run(claimed.run.run_id)
    assert run is not None and run.status == status
    assert str(error) not in json.dumps(documents), "raw provider detail leaked into evidence"
    errors = [event for event in documents if event["event_type"] == "run.error"]
    assert len(errors) == 1
    payload = cast(dict[str, object], errors[0]["payload"])
    assert payload == {"classification": classification, "error_code": code}
    failed_steps = [
        event
        for event in documents
        if event["event_type"] == "agent.step"
        and cast(dict[str, object], event["payload"])["phase"] == "failed"
    ]
    assert len(failed_steps) == 1
