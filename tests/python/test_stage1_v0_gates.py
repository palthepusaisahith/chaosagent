"""Stage 1 (B4): v0-only consumers stay closed to Agent Configuration v1 with typed errors."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from chaosagent_agent_configurations import (
    AgentConfiguration,
    loads_agent_configuration,
    loads_versioned_agent_configuration,
)
from chaosagent_exports import ExportIntegrityError
from chaosagent_exports.bundle import _add_run, _RunMaterial
from chaosagent_persistence import PersistenceRepository, RunRecord
from chaosagent_scenarios import loads_scenario
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session
from test_agent_configuration_v1 import v1_zero_rate
from test_control_plane_postgres import (  # noqa: F401
    SCENARIO_PATH,
    _create_api_run,
    _unique,
    client,
    control_plane_engine,
)

ROOT = Path(__file__).resolve().parents[2]
V0_CONFIG = ROOT / "benchmarks/shipment-refund/agent-configurations/gpt-4o-2024-08-06.v0.json"


def _material(configuration: AgentConfiguration) -> _RunMaterial:
    return _RunMaterial(
        run=cast(RunRecord, SimpleNamespace(run_id="run-stage1-gate")),
        scenario=loads_scenario(SCENARIO_PATH.read_bytes()),
        agent_configuration=configuration,
        events=(),
        report=None,
        evaluations=(),
        ground_truths=(),
        selected_fault_ids=(),
    )


def test_export_bundle_v0_rejects_v1_configuration_with_typed_error() -> None:
    v1 = loads_versioned_agent_configuration(json.dumps(v1_zero_rate()))
    with pytest.raises(ExportIntegrityError, match="supports only Agent Configuration v0"):
        _add_run(_material(v1), {}, [], (), shared_provenance=False)


def test_export_bundle_v0_gate_does_not_trigger_for_v0() -> None:
    v0 = loads_agent_configuration(V0_CONFIG.read_bytes())
    files: dict[str, bytes] = {}
    try:
        _add_run(_material(v0), files, [], (), shared_provenance=False)
    except ExportIntegrityError as error:
        assert "supports only Agent Configuration v0" not in str(error)
    except Exception:  # noqa: BLE001 - later v0 steps need real events; only the gate matters
        pass
    assert files.get("provenance/agent_configuration.json") == v0.canonical_bytes


def test_migrations_run_each_command_in_one_transaction() -> None:
    """0011's teardown path relies on single-transaction downgrades (NOT VALID is transient)."""
    env = (ROOT / "packages/persistence/migrations/env.py").read_text("utf-8")
    assert "transaction_per_migration" not in env


@pytest.mark.postgres
def test_control_plane_rejects_v1_configuration_creation_and_run_binding(
    client: TestClient,  # noqa: F811
    control_plane_engine: Engine,  # noqa: F811
) -> None:
    document = v1_zero_rate()
    document["agent_configuration_id"] = _unique("v1-agent")
    created = client.post(
        "/api/v1/agent-configs", json={"agent_configuration": document, "created_by": "api-test"}
    )
    assert created.status_code == 422, created.text
    assert created.json()["error"]["code"] == "invalid_agent_configuration"

    # A v1 revision stored by a trusted worker path must still not be bound by the v0 API.
    _, scenario, _ = _create_api_run(client, control_plane_engine)
    v1 = loads_versioned_agent_configuration(json.dumps(document))
    with Session(control_plane_engine) as session, session.begin():
        PersistenceRepository(session).insert_agent_configuration(v1, created_by="api-test")
    response = client.post(
        "/api/v1/runs",
        json={
            "run_id": _unique("run"),
            "scenario": {
                "id": scenario["scenario_id"],
                "revision": scenario["revision"],
                "digest": scenario["digest"],
            },
            "agent_configuration": {
                "id": document["agent_configuration_id"],
                "revision": document["revision"],
                "digest": v1.digest,
            },
            "created_by": "api-test",
        },
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "unsupported_agent_configuration_version"


# --------------------------------------------------------------------------- F04 / F02


def test_openai_responses_adapter_refuses_non_v0_before_any_client() -> None:
    from chaosagent_provider_openai import (
        OpenAIResponsesAdapter,
        OpenAIResponsesConfigurationError,
    )

    v1 = loads_versioned_agent_configuration(json.dumps(v1_zero_rate()))
    with pytest.raises(OpenAIResponsesConfigurationError, match="v0"):
        OpenAIResponsesAdapter(v1)  # no client, no credentials: version is checked first


def _v1_bound_run(engine: Engine, api: TestClient) -> tuple[dict[str, object], str]:
    """A Run bound to a v1 configuration through the trusted repository path."""
    from chaosagent_persistence import PersistenceRepository as Repository

    _, scenario, _ = _create_api_run(api, engine)
    document = v1_zero_rate()
    document["agent_configuration_id"] = _unique("v1-bound")
    v1 = loads_versioned_agent_configuration(json.dumps(document))
    run_id = _unique("run")
    with Session(engine) as session, session.begin():
        repository = Repository(session)
        repository.insert_agent_configuration(v1, created_by="api-test")
        repository.create_run(
            run_id,
            scenario_id=cast(str, scenario["scenario_id"]),
            scenario_revision=cast(str, scenario["revision"]),
            agent_configuration_id=cast(str, document["agent_configuration_id"]),
            agent_configuration_revision=cast(str, document["revision"]),
            created_by="api-test",
        )
    body: dict[str, object] = {
        "run_id": run_id,
        "scenario": {
            "id": scenario["scenario_id"],
            "revision": scenario["revision"],
            "digest": scenario["digest"],
        },
        "agent_configuration": {
            "id": document["agent_configuration_id"],
            "revision": document["revision"],
            "digest": v1.digest,
        },
        "created_by": "api-test",
    }
    return body, run_id


@pytest.mark.postgres
def test_idempotent_run_replay_is_held_to_the_v0_contract(
    client: TestClient,  # noqa: F811
    control_plane_engine: Engine,  # noqa: F811
) -> None:
    from chaosagent_control_plane.errors import ControlPlaneError
    from chaosagent_control_plane.models import RunCreateRequest
    from chaosagent_control_plane.service import ControlPlaneService

    body, _ = _v1_bound_run(control_plane_engine, client)
    replay = client.post("/api/v1/runs", json=body)
    assert replay.status_code == 422, replay.text
    assert replay.json()["error"]["code"] == "unsupported_agent_configuration_version"
    # The concurrent-insert retry path applies the same gate.
    service = ControlPlaneService(control_plane_engine)
    with pytest.raises(ControlPlaneError) as raised:
        service._matching_run_retry(RunCreateRequest.model_validate(body))
    assert raised.value.code == "unsupported_agent_configuration_version"


@pytest.mark.postgres
def test_v0_idempotent_replay_still_succeeds(
    client: TestClient,  # noqa: F811
    control_plane_engine: Engine,  # noqa: F811
) -> None:
    run_id, scenario, agent = _create_api_run(client, control_plane_engine)
    body = {
        "run_id": run_id,
        "scenario": {
            "id": scenario["scenario_id"],
            "revision": scenario["revision"],
            "digest": scenario["digest"],
        },
        "agent_configuration": {
            "id": agent["agent_configuration_id"],
            "revision": agent["revision"],
            "digest": agent["digest"],
        },
        "created_by": "api-test",
    }
    replay = client.post("/api/v1/runs", json=body)
    assert replay.status_code in (200, 201), replay.text
    assert replay.json()["run_id"] == run_id


@pytest.mark.postgres
def test_configuration_retrieval_is_version_transparent_and_read_only(
    client: TestClient,  # noqa: F811
    control_plane_engine: Engine,  # noqa: F811
) -> None:
    body, _ = _v1_bound_run(control_plane_engine, client)
    reference = cast(dict[str, str], body["agent_configuration"])
    fetched = client.get(
        f"/api/v1/agent-configs/{reference['id']}/revisions/{reference['revision']}"
    )
    assert fetched.status_code == 200, fetched.text
    payload = fetched.json()
    assert payload["schema_version"] == "chaosagent.agent-configuration/v1"
    assert payload["digest"] == reference["digest"]
    assert "://" not in json.dumps(payload["document"])


@pytest.mark.postgres
def test_control_plane_never_echoes_rejected_configuration_values(
    client: TestClient,  # noqa: F811
    control_plane_engine: Engine,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "sk-test-CONFIDENTIAL-control-plane"
    caplog.set_level("DEBUG")
    v0 = json.loads(V0_CONFIG.read_text("utf-8"))
    for document in (
        {**v0, "model": secret},
        {**v0, secret: True},
        {**v1_zero_rate(), "model": secret},
    ):
        response = client.post(
            "/api/v1/agent-configs", json={"agent_configuration": document, "created_by": "x"}
        )
        assert response.status_code == 422
        assert secret not in response.text
    assert secret not in caplog.text


@pytest.mark.postgres
def test_campaign_plans_refuse_v1_bound_runs(
    client: TestClient,  # noqa: F811
    control_plane_engine: Engine,  # noqa: F811
) -> None:
    _, run_id = _v1_bound_run(control_plane_engine, client)
    response = client.post(
        "/api/v1/campaigns",
        json={
            "campaign_id": _unique("campaign-v1"),
            "arm": "baseline",
            "selected_fault_ids": [],
            "assignments": [{"trial_index": 0, "run_id": run_id}],
        },
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "unsupported_agent_configuration_version"


def test_rejected_configuration_carries_no_exception_context() -> None:
    from chaosagent_control_plane.errors import ControlPlaneError
    from chaosagent_control_plane.models import AgentConfigurationCreateRequest
    from chaosagent_control_plane.service import ControlPlaneService

    secret = "sk-test-CONFIDENTIAL-context"
    v0 = json.loads(V0_CONFIG.read_text("utf-8"))
    from sqlalchemy import create_engine

    # Never connects: the document is rejected before any database use.
    unused = create_engine("postgresql+psycopg://unused:unused@127.0.0.1:9/never_test")
    service = ControlPlaneService(unused)
    with pytest.raises(ControlPlaneError) as raised:
        service.create_agent_configuration(
            AgentConfigurationCreateRequest(
                agent_configuration={**v0, "model": secret}, created_by="x"
            )
        )
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    assert secret not in repr(raised.value)
