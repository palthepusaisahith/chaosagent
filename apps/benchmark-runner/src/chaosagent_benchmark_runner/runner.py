"""Trusted orchestration over existing lease, runtime, provider and evaluator boundaries."""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

from chaosagent_agent_configurations import loads_agent_configuration
from chaosagent_agent_runtime import execute_run
from chaosagent_demo_runner.runner import preflight_database
from chaosagent_evaluators import (
    authenticated_campaign_plan,
    execute_evaluation,
    loads_ground_truth_v0,
)
from chaosagent_faults import FaultEngine, compile_fault_plan_v0
from chaosagent_fixtures import loads_fixture
from chaosagent_persistence import TERMINAL_STATUSES, LifecycleEvidence, PersistenceRepository
from chaosagent_policies import loads_policy
from chaosagent_scenarios import loads_scenario
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from .adapters import (
    MANIFEST_V0_ADAPTER_KINDS,
    create_agent_adapter,
    require_supported_adapter,
)
from .manifest import (
    BenchmarkError,
    Experiment,
    canonical,
    load_experiment,
    require_approved_assets,
)


def require_live_opt_in(allow_live: bool) -> None:
    if allow_live is not True:
        raise BenchmarkError("live execution requires --allow-live-openai")
    if os.environ.get("CI", "").strip().lower() not in {"", "0", "false"} or any(
        os.environ.get(key) for key in ("GITHUB_ACTIONS", "GITLAB_CI", "TF_BUILD", "BUILD_BUILDID")
    ):
        raise BenchmarkError("live execution is forbidden in CI")


def authority_tag(experiment: Experiment) -> str:
    return "benchmark:" + experiment.digest


def _validated(experiment: Experiment, root: Path) -> dict[str, Any]:
    experiment = load_experiment(experiment.canonical_bytes)
    require_approved_assets(experiment, root)
    return experiment.to_dict()


def _cell_assets(document: dict[str, Any], cell: dict[str, Any]) -> tuple[Any, Any, Any]:
    assets = document["assets"]
    clean = cell["condition"] == "clean"
    scenario = loads_scenario(canonical(assets["clean_scenario" if clean else "faulted_scenario"]))
    truth = loads_ground_truth_v0(canonical(assets["clean_truth" if clean else "faulted_truth"]))
    configuration = loads_agent_configuration(
        canonical(
            assets[
                "gpt4o_configuration"
                if cell["model"].startswith("gpt-4o-")
                else "gpt41_configuration"
            ]
        )
    )
    return scenario, truth, configuration


def authenticate_preparation(repository: PersistenceRepository, experiment: Experiment) -> None:
    """Validate every planned member before any provider can be constructed."""
    document = experiment.to_dict()
    for cell in document["cells"]:
        plan = repository.get_campaign_plan(cell["campaign_id"])
        expected = tuple((trial["trial_index"], trial["run_id"]) for trial in cell["trials"])
        if (
            plan is None
            or plan.assignments != expected
            or plan.arm != cell["arm"]
            or (plan.selected_fault_ids != tuple(cell["selected_fault_ids"]))
            or plan.fault_plan_digest != cell["fault_plan_digest"]
        ):
            raise BenchmarkError("all Campaign memberships must be prepared before execution")
        for trial in cell["trials"]:
            run = repository.get_run(trial["run_id"])
            membership = repository.get_campaign_membership(trial["run_id"])
            if run is None or membership is None or run.created_by != authority_tag(experiment):
                raise BenchmarkError("Run does not bind this exact experiment manifest")
            if (
                membership.campaign_id != cell["campaign_id"]
                or (membership.trial_index != trial["trial_index"])
                or membership.campaign_plan_digest != plan.canonical_digest
            ):
                raise BenchmarkError("Run membership differs from frozen experiment")
            if {
                "id": run.scenario.id,
                "revision": run.scenario.revision,
                "digest": run.scenario.digest,
            } != cell["scenario"] or {
                "id": run.agent_configuration.id,
                "revision": run.agent_configuration.revision,
                "digest": run.agent_configuration.digest,
            } != cell["agent_configuration"]:
                raise BenchmarkError("Run revision differs from frozen experiment")
            if run.fault_seed is not None and run.fault_seed != cell["fault_seed"]:
                raise BenchmarkError("Run seed differs from frozen experiment")
            state = repository.get_run_company_state(run.run_id)
            if state is None or run.fixture is None or state.fixture != run.fixture:
                raise BenchmarkError("Run-local Fixture state is not initialized")
            if run.attempt == 0:
                fixture = document["assets"]["fixture"]
                for family in (
                    "customers",
                    "orders",
                    "shipments",
                    "payments",
                    "refunds",
                    "support_tickets",
                ):
                    initial = fixture[family]
                    actual = getattr(state, family)
                    if len(actual) != len(initial):
                        raise BenchmarkError("unclaimed Run state differs from initial Fixture")
                    id_field = "ticket_id" if family == "support_tickets" else family[:-1] + "_id"
                    by_id = {row[id_field]: row for row in initial}
                    for entity in actual:
                        values = asdict(entity)
                        expected_entity = by_id.get(values[id_field])
                        if expected_entity is None:
                            raise BenchmarkError(
                                "unclaimed Run entity differs from initial Fixture"
                            )
                        for key, value in values.items():
                            comparison = expected_entity[key]
                            if isinstance(value, datetime):
                                comparison = datetime.fromisoformat(
                                    comparison.replace("Z", "+00:00")
                                )
                            if value != comparison:
                                raise BenchmarkError(
                                    "unclaimed Run state differs from initial Fixture"
                                )


def prepare_experiment(engine: Engine, experiment: Experiment, root: Path) -> None:
    document = _validated(experiment, root)
    preflight_database(engine, root)
    try:
        with Session(engine) as session, session.begin():
            repository = PersistenceRepository(session)
            repository.insert_fixture_revision(
                loads_fixture(canonical(document["assets"]["fixture"])),
                created_by="benchmark-runner",
            )
            repository.insert_policy_revision(
                loads_policy(canonical(document["assets"]["policy"])), created_by="benchmark-runner"
            )
            for cell in document["cells"]:
                scenario, _, configuration = _cell_assets(document, cell)
                repository.insert_scenario_revision(scenario, created_by="benchmark-runner")
                repository.insert_agent_configuration(configuration, created_by="benchmark-runner")
                for trial in cell["trials"]:
                    existing = repository.get_run(trial["run_id"])
                    if existing is None:
                        repository.create_run(
                            trial["run_id"],
                            scenario_id=cell["scenario"]["id"],
                            scenario_revision=cell["scenario"]["revision"],
                            agent_configuration_id=cell["agent_configuration"]["id"],
                            agent_configuration_revision=cell["agent_configuration"]["revision"],
                            created_by=authority_tag(experiment),
                        )
                        repository.initialize_run_company_state(trial["run_id"])
                    elif existing.created_by != authority_tag(experiment):
                        raise BenchmarkError(
                            "experiment identity is already bound to another manifest"
                        )
                authenticated_campaign_plan(
                    repository,
                    campaign_id=cell["campaign_id"],
                    arm=cell["arm"],
                    selected_fault_ids=cell["selected_fault_ids"],
                    assignments={trial["trial_index"]: trial["run_id"] for trial in cell["trials"]},
                )
            authenticate_preparation(repository, experiment)
    except BenchmarkError:
        raise
    except Exception as error:
        raise BenchmarkError("benchmark preparation failed safely") from error


def _batch_cost(repository: PersistenceRepository, document: dict[str, Any]) -> int:
    known = 0
    for run_id in document["execution_order"]:
        run = repository.get_run(run_id)
        if (
            run is not None
            and run.attempt > 0
            and run.status in TERMINAL_STATUSES
            and (run.status != "completed")
        ):
            raise BenchmarkError("batch stopped after an execution failure; no silent continuation")
        checkpoint = repository.get_execution_checkpoint(run_id)
        if checkpoint is not None:
            if checkpoint.document["cost_complete"] is not True:
                raise BenchmarkError("batch stopped because persisted accounting is incomplete")
            known += cast(int, checkpoint.document["known_cost_microusd"])
    return known


def execute_experiment(
    engine: Engine,
    experiment: Experiment,
    root: Path,
    *,
    allow_live: bool = False,
    _client_factory: Callable[[str], Any] | None = None,
) -> list[dict[str, str]]:
    """Execute prepared identities only. Test injection still uses the production adapter.

    No automatic reclaim, provider retry, replacement trial, or approval is performed.
    An interrupted active Run requires explicit recovery through existing lease APIs.
    """
    require_live_opt_in(allow_live)
    if _client_factory is None and not os.environ.get("OPENAI_API_KEY"):
        raise BenchmarkError("OpenAI credentials are required before claiming any Run")
    document = _validated(experiment, root)
    # B4: every cell's adapter must be an explicitly permitted kind before any Run is claimed
    # or any provider client is constructed.
    for cell in document["cells"]:
        require_supported_adapter(_cell_assets(document, cell)[2], MANIFEST_V0_ADAPTER_KINDS)
    preflight_database(engine, root)
    outcomes = []
    try:
        with Session(engine) as session:
            authenticate_preparation(PersistenceRepository(session), experiment)
        cells = {trial["run_id"]: cell for cell in document["cells"] for trial in cell["trials"]}
        for run_id in document["execution_order"]:
            with Session(engine) as session, session.begin():
                repository = PersistenceRepository(session)
                run = repository.get_run(run_id)
                assert run is not None
                if run.status in TERMINAL_STATUSES:
                    continue
                if run.status != "queued":
                    raise BenchmarkError(
                        "batch stopped: active Run requires explicit lease recovery"
                    )
                if _batch_cost(repository, document) >= document["max_batch_accounting_microusd"]:
                    raise BenchmarkError("batch accounting limit reached before next Run")
                claimed = repository.claim_next_run(
                    "benchmark-worker",
                    lease_duration_seconds=300,
                    run_id=run_id,
                    evidence=LifecycleEvidence(
                        f"event-benchmark-claim-{uuid4().hex}",
                        "benchmark-runner",
                        "benchmark-worker",
                        correlation_id=run_id,
                        reason_code="benchmark_requested",
                    ),
                )
                if claimed is None:
                    raise BenchmarkError("batch stopped: planned Run could not be claimed")
            cell = cells[run_id]
            scenario, truth, configuration = _cell_assets(document, cell)
            client = None if _client_factory is None else _client_factory(cell["model"])
            adapter = create_agent_adapter(
                configuration, allowed=MANIFEST_V0_ADAPTER_KINDS, client=client
            )
            fault_engine = FaultEngine(
                compile_fault_plan_v0(scenario, selected_fault_ids=cell["selected_fault_ids"]),
                run_seed=cell["fault_seed"],
            )
            result = execute_run(engine, claimed.lease, adapter, fault_engine=fault_engine)
            if result.status == "evaluation_ready":
                evaluated = execute_evaluation(engine, claimed.lease, (truth,))
                outcomes.append({"run_id": run_id, "status": evaluated.status})
                if evaluated.status not in {"completed", "invalid"}:
                    raise BenchmarkError("batch stopped after evaluator infrastructure failure")
            else:
                outcomes.append({"run_id": run_id, "status": result.status})
                # Keep the failed trial; stop systemic/unknown failures instead of spending onward.
                raise BenchmarkError("batch stopped after non-evaluated execution outcome")
        return outcomes
    except BenchmarkError:
        raise
    except Exception as error:
        raise BenchmarkError(
            "benchmark execution stopped safely; inspect persisted Runs"
        ) from error
