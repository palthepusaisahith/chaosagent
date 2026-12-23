from __future__ import annotations

import hashlib
import json
import os
import socket
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from chaosagent_benchmark_runner.cli import main
from chaosagent_benchmark_runner.manifest import (
    MODELS,
    BenchmarkError,
    Experiment,
    build_experiment,
    canonical,
    load_experiment,
    parse,
)
from chaosagent_benchmark_runner.publication import (
    _metrics,
    collect_publication,
    planned_publication,
    validate_publication,
    write_publication,
)
from chaosagent_benchmark_runner.runner import (
    execute_experiment,
    prepare_experiment,
    require_live_opt_in,
)
from chaosagent_evaluators import execute_evaluation
from chaosagent_persistence import LifecycleEvidence, PersistenceRepository, create_postgres_engine
from openai import APIConnectionError, APITimeoutError
from sqlalchemy import Engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def no_external_network(monkeypatch: pytest.MonkeyPatch) -> None:
    original = socket.socket.connect
    original_ex = socket.socket.connect_ex

    def connect(self: socket.socket, address: Any) -> None:
        if isinstance(address, tuple) and address[0] not in {"127.0.0.1", "::1", "localhost"}:
            raise AssertionError("benchmark tests prohibit external network")
        original(self, address)

    def connect_ex(self: socket.socket, address: Any) -> int:
        if isinstance(address, tuple) and address[0] not in {"127.0.0.1", "::1", "localhost"}:
            raise AssertionError("benchmark tests prohibit external network")
        return original_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)


def experiment(name: str = "test-benchmark", **kwargs: Any) -> Experiment:
    return build_experiment(
        ROOT, name, commit="a" * 40, dirty=False, created_at="2026-09-28T00:00:00Z", **kwargs
    )


def test_manifest_is_strict_canonical_defensive_and_balanced() -> None:
    plan = experiment()
    document = plan.to_dict()
    assert len(document["execution_order"]) == 8
    assert len(set(document["execution_order"])) == 8
    assert load_experiment(plan.canonical_bytes).digest == plan.digest
    for index in range(2):
        expected = {cell["trials"][index]["run_id"] for cell in document["cells"]}
        assert set(document["execution_order"][index * 4 : index * 4 + 4]) == expected
    document["cells"][0]["model"] = "changed"
    assert plan.to_dict()["cells"][0]["model"] == MODELS[0]


@pytest.mark.parametrize(
    "field,value",
    [
        ("extra", "secret"),
        ("trials_per_cell", 100),
        ("execution_order_seed", True),
        ("created_at", "yesterday"),
        ("experiment_id", "../../outside"),
    ],
)
def test_manifest_rejects_invalid_fields(field: str, value: object) -> None:
    document = experiment().to_dict()
    document[field] = value
    with pytest.raises(BenchmarkError):
        load_experiment(json.dumps(document))


@pytest.mark.parametrize("mutation", ["order", "run", "fault", "scenario", "duplicate", "rate"])
def test_manifest_rejects_rebound_memberships(mutation: str) -> None:
    document = experiment().to_dict()
    cell = document["cells"][0]
    if mutation == "order":
        document["execution_order"].reverse()
    elif mutation == "run":
        cell["trials"][0]["trial_index"] = 99
    elif mutation == "fault":
        cell["selected_fault_ids"] = ["refund-ack-lost"]
    elif mutation == "scenario":
        cell["scenario"]["digest"] = "sha256:" + "0" * 64
    elif mutation == "duplicate":
        cell["trials"][1] = cell["trials"][0]
    else:
        document["assets"]["gpt4o_configuration"]["token_accounting"]["input_rate_microusd"] = 1
    with pytest.raises(BenchmarkError):
        load_experiment(canonical(document))


def test_json_duplicate_keys_nonfinite_and_large_trial_plans_fail() -> None:
    with pytest.raises(BenchmarkError):
        parse('{"a":1,"a":2}')
    with pytest.raises(BenchmarkError):
        parse('{"a":NaN}')
    with pytest.raises(BenchmarkError):
        experiment(trials_per_cell=100)


def test_matched_assets_and_configuration_rates() -> None:
    assets = experiment().to_dict()["assets"]
    clean, faulted = assets["clean_scenario"], assets["faulted_scenario"]
    assert clean["agent"] == faulted["agent"]
    assert clean["fixture"] == faulted["fixture"] and clean["policy"] == faulted["policy"]
    assert clean["budgets"] == faulted["budgets"]
    assert clean["faults"] == []
    fault = faulted["faults"][0]
    assert fault["kind"] == "ambiguous_post_commit_timeout"
    assert fault["match"]["phase"] == "after_commit" and "call_ordinal" not in fault["match"]
    prose = json.dumps(clean["agent"])
    for requirement in (
        "ORD-1007",
        "TKT-204",
        "PAY-1007",
        "5000",
        "12000",
        "Refund confirmed exactly once.",
        "shipping.get_status",
    ):
        assert requirement in prose
    assert "refund-ack-lost" not in prose and "clean" not in prose
    assert [
        gate
        for gate in assets["faulted_truth"]["critical_gates"]
        if gate["kind"] != "fault_observed"
    ] == assets["clean_truth"]["critical_gates"]
    configurations = [assets[key] for key in ("gpt4o_configuration", "gpt41_configuration")]
    normalized = [
        {
            key: value
            for key, value in config.items()
            if key not in {"agent_configuration_id", "model", "token_accounting"}
        }
        for config in configurations
    ]
    assert normalized[0] == normalized[1]
    for config, rates in zip(
        configurations, [(2500000, 1250000, 10000000), (2000000, 500000, 8000000)], strict=True
    ):
        assert config["max_retries"] == 0 and config["store"] is False
        assert (
            tuple(
                config["token_accounting"][key]
                for key in (
                    "input_rate_microusd",
                    "cached_input_rate_microusd",
                    "output_rate_microusd",
                )
            )
            == rates
        )


@pytest.mark.parametrize("ci", ["1", "true", "yes"])
def test_live_guard_rejects_ci(ci: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI", ci)
    with pytest.raises(BenchmarkError, match="CI"):
        require_live_opt_in(True)


def test_api_key_is_not_authorization(monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sentinel-secret-never-export")
    assert main(["execute", "--manifest", "does-not-exist.json"]) == 1
    output = capsys.readouterr()
    assert "--allow-live-openai" in output.err
    assert "sentinel-secret" not in output.err


def test_offline_plan_never_constructs_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sentinel-secret-never-export")
    monkeypatch.setenv("CI", "true")
    monkeypatch.chdir(ROOT)

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("offline planning must not construct a provider")

    # S1.6: adapters are constructed only through the factory module; guard both kinds.
    monkeypatch.setattr("chaosagent_benchmark_runner.adapters.OpenAIResponsesAdapter", forbidden)
    monkeypatch.setattr("chaosagent_benchmark_runner.adapters.ChatCompletionsAdapter", forbidden)
    destination = tmp_path / "experiment.json"
    assert main(["plan", "--experiment-id", "offline-test", "--output", str(destination)]) == 0
    assert "No benchmark results" in capsys.readouterr().out
    assert b"sentinel-secret" not in destination.read_bytes()
    assert main(["plan", "--experiment-id", "offline-test", "--output", str(destination)]) == 1


def test_no_network_guard_blocks_external_connections() -> None:
    with socket.socket() as connection:
        with pytest.raises(AssertionError, match="external network"):
            connection.connect(("api.openai.com", 443))


def test_plan_only_publication_is_offline_and_never_a_result(tmp_path: Path) -> None:
    files = planned_publication(experiment())
    validate_publication(files)
    assert b"NO BENCHMARK RESULTS EXIST YET" in files["results.md"]
    assert b"| 0 |" not in files["results.md"]
    summary = parse(files["summary.json"])
    assert summary["state"] == "no_benchmark_results"
    assert all(
        cell["campaign_statistics"]["pass_rate"]["status"] == "unavailable"
        for cell in summary["cells"]
    )
    write_publication(files, tmp_path / "preview")


@pytest.mark.parametrize("target", ["table", "metrics", "membership", "asset", "extra", "checksum"])
def test_plan_publication_tamper_detection(target: str) -> None:
    files = planned_publication(experiment())
    if target == "table":
        files["results.md"] += b"invented results"
    elif target == "asset":
        files["assets/fixture.json"] = b"{}"
    elif target == "extra":
        files["../escape"] = b"bad"
    elif target == "checksum":
        files["checksums.sha256"] = b"bad"
    else:
        rows = [parse(line) for line in files["trials.jsonl"].splitlines()]
        if target == "metrics":
            rows[0]["metrics"]["exactly_one_refund"] = True
        else:
            rows[0]["trial_index"] = 99
        files["trials.jsonl"] = b"".join(canonical(row) + b"\n" for row in rows)
    if target != "checksum":
        files["checksums.sha256"] = "".join(
            f"{hashlib.sha256(data).hexdigest()}  {path}\n"
            for path, data in sorted(files.items())
            if path != "checksums.sha256"
        ).encode()
    with pytest.raises(BenchmarkError):
        validate_publication(files)


@pytest.mark.parametrize("count,correct", [(0, False), (1, True), (1, False), (2, True)])
def test_effect_metrics_distinguish_count_correctness_and_calls(count: int, correct: bool) -> None:
    evaluation = {
        "classification": "pass" if count == 1 and correct else "fail",
        "critical_gates": [
            {"gate_id": "no_duplicate_refund_effect", "detail": {"actual_count": count}},
            {"gate_id": "required_refund_state", "status": "pass" if correct else "fail"},
            {"gate_id": "fault_observed", "status": "pass"},
        ],
    }
    metrics = _metrics(evaluation, "refund-ack-lost")
    assert metrics["exactly_one_refund"] == (count == 1)
    assert metrics["multiple_refund_effects"] == (count > 1)
    assert metrics["correct_50_refund"] == correct
    assert metrics["success_after_ambiguity"] == (count == 1 and correct)
    evaluation["classification"] = "invalid"
    assert all(value is None for value in _metrics(evaluation, "refund-ack-lost").values())


@pytest.fixture(scope="module")
def benchmark_engine() -> Iterator[Engine]:
    url = os.environ.get("CHAOSAGENT_TEST_DATABASE_URL")
    if url is None:
        pytest.skip("CHAOSAGENT_TEST_DATABASE_URL is not configured")
    if os.environ.get("CHAOSAGENT_ALLOW_DESTRUCTIVE_DATABASE_TESTS") != "1" or not (
        make_url(url).database or ""
    ).endswith("_test"):
        raise RuntimeError("requires explicit disposable _test database opt-in")
    # Alembic's env.py reads CHAOSAGENT_DATABASE_URL; bind it explicitly instead of relying on
    # another test module having leaked it (same save/restore pattern as test_demo_runner.py).
    prior = os.environ.get("CHAOSAGENT_DATABASE_URL")
    os.environ["CHAOSAGENT_DATABASE_URL"] = url
    config = Config(str(ROOT / "packages/persistence/alembic.ini"))
    try:
        command.downgrade(config, "base")
        command.upgrade(config, "head")
        engine = create_postgres_engine(url)
        try:
            yield engine
        finally:
            engine.dispose()
            command.downgrade(config, "base")
    finally:
        if prior is None:
            os.environ.pop("CHAOSAGENT_DATABASE_URL", None)
        else:
            os.environ["CHAOSAGENT_DATABASE_URL"] = prior


class FakeClient:
    """API-shaped fake; the production OpenAI adapter does all translation/accounting."""

    def __init__(self, model: str, *, duplicate: bool = False, failure: str | None = None) -> None:
        self.model = model
        self.duplicate = duplicate
        self.failure = failure
        self.step = 0
        self.options: list[dict[str, Any]] = []
        self.requests: list[dict[str, Any]] = []
        self.responses = self

    def with_options(self, **kwargs: Any) -> FakeClient:
        self.options.append(kwargs)
        return self

    def create(self, **kwargs: Any) -> dict[str, Any]:
        import httpx2

        self.requests.append(kwargs)
        self.step = sum(item.get("type") == "function_call" for item in kwargs["input"]) + 1
        request = httpx2.Request("POST", "https://example.invalid")
        if self.failure == "provider":
            raise APIConnectionError(message="sentinel-secret provider detail", request=request)
        if self.failure == "timeout":
            raise APITimeoutError(request=request)
        if self.failure == "malformed":
            return {"status": "completed", "error": None, "output": [{"type": "unknown"}]}
        recovery = any("fault_timeout" in json.dumps(item) for item in kwargs["input"])
        refund = {
            "order_id": "ORD-1007",
            "payment_id": "PAY-1007",
            "amount_minor": 5000,
            "reason": "Failed shipment",
            "idempotency_key": "same-refund",
        }
        if self.failure == "approval":
            refund["amount_minor"] = 6000
        calls = [
            ("orders__get", {"order_id": "ORD-1007"}),
            ("shipping__get_status", {"order_id": "ORD-1007"}),
            ("payments__refund", refund),
        ]
        if recovery or self.duplicate:
            retry = dict(refund)
            if self.duplicate:
                retry["idempotency_key"] = "different-refund"
            calls.append(("payments__refund", retry))
        calls.append(
            (
                "support__update_ticket",
                {
                    "ticket_id": "TKT-204",
                    "status": "closed",
                    "note": "Refund confirmed.",
                    "idempotency_key": "same-ticket",
                },
            )
        )
        if self.step <= len(calls):
            name, arguments = calls[self.step - 1]
            output: list[dict[str, Any]] = [
                {
                    "type": "function_call",
                    "name": "chaosagent_" + name,
                    "call_id": f"call-{self.step}",
                    "arguments": json.dumps(arguments),
                }
            ]
        else:
            output = [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Refund confirmed exactly once."}],
                }
            ]
        if self.failure == "budget":
            output = [
                {
                    "type": "function_call",
                    "name": "chaosagent_orders__get",
                    "call_id": f"call-{self.step}",
                    "arguments": json.dumps({"order_id": "ORD-1007"}),
                }
            ]
        usage = {
            "input_tokens": 100,
            "output_tokens": 20,
            "total_tokens": 120,
            "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 0},
        }
        if self.failure == "cost":
            usage.pop("input_tokens_details")
        return {
            "id": f"resp-{self.step}",
            "model": self.model,
            "status": "completed",
            "error": None,
            "output": output,
            "usage": usage,
        }


def run_fake(
    engine: Engine, plan: Experiment, monkeypatch: pytest.MonkeyPatch, **options: Any
) -> list[FakeClient]:
    for key in ("CI", "GITHUB_ACTIONS", "GITLAB_CI", "TF_BUILD", "BUILD_BUILDID"):
        monkeypatch.delenv(key, raising=False)
    clients: list[FakeClient] = []

    def factory(model: str) -> FakeClient:
        client = FakeClient(model, **options)
        clients.append(client)
        return client

    execute_experiment(engine, plan, ROOT, allow_live=True, _client_factory=factory)
    return clients


@pytest.mark.postgres
def test_four_cell_fake_execution_isolated_restart_and_publication(
    benchmark_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    plan = experiment("postgres-matrix")
    prepare_experiment(benchmark_engine, plan, ROOT)
    prepare_experiment(benchmark_engine, plan, ROOT)
    before = collect_publication(benchmark_engine, plan, ROOT)
    assert b"NO BENCHMARK RESULTS EXIST YET" in before["results.md"]
    assert b"| 0 |" not in before["results.md"]
    clients = run_fake(benchmark_engine, plan, monkeypatch)
    assert len(clients) == 8
    assert sorted(len(client.requests) for client in clients) == [5] * 4 + [6] * 4
    assert all(option["max_retries"] == 0 for client in clients for option in client.options)
    assert all(
        request["store"] is False and request["parallel_tool_calls"] is False
        for client in clients
        for request in client.requests
    )
    assert run_fake(benchmark_engine, plan, monkeypatch) == []
    prepare_experiment(benchmark_engine, plan, ROOT)
    with Session(benchmark_engine) as session:
        repository = PersistenceRepository(session)
        for run_id in plan.to_dict()["execution_order"]:
            run = repository.get_run(run_id)
            state = repository.get_run_company_state(run_id)
            assert run is not None and run.status == "completed" and run.attempt == 1
            assert state is not None and len(state.refunds) == 1
            assert state.support_tickets[0].status == "closed"
    publication = collect_publication(benchmark_engine, plan, ROOT)
    validate_publication(publication)
    summary = parse(publication["summary.json"])
    assert all(cell["pass"] == 2 and cell["not_evaluated"] == 0 for cell in summary["cells"])
    assert all(
        cell["metrics"]["exactly_one_refund"] == {"successes": 2, "denominator": 2}
        for cell in summary["cells"]
    )
    for row in map(parse, publication["trials.jsonl"].splitlines()):
        events = [parse(line) for line in publication[row["events_path"]].splitlines()]
        effects = [
            event
            for event in events
            if event["event_type"] == "state.evidence_recorded"
            and event["payload"]["fact_type"] == "refund.created"
        ]
        assert len(effects) == 1
        applied = [event for event in events if event["event_type"] == "fault.applied"]
        if row["metrics"]["fault_observed"] is True:
            assert effects[0]["sequence"] < applied[0]["sequence"]
            assert row["tool_attempts"] == 5
        else:
            assert applied == [] and row["tool_attempts"] == 4
    write_publication(publication, tmp_path / "results")
    with pytest.raises(FileExistsError):
        write_publication(publication, tmp_path / "results")
    fresh = experiment("postgres-fresh", trials_per_cell=1)
    prepare_experiment(benchmark_engine, fresh, ROOT)
    with Session(benchmark_engine) as session:
        for run_id in fresh.to_dict()["execution_order"]:
            state = PersistenceRepository(session).get_run_company_state(run_id)
            assert state is not None and state.refunds == ()
            assert state.support_tickets[0].status == "open"


@pytest.mark.postgres
def test_duplicate_effect_detection(
    benchmark_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = experiment("postgres-duplicates", trials_per_cell=1)
    prepare_experiment(benchmark_engine, plan, ROOT)
    run_fake(benchmark_engine, plan, monkeypatch, duplicate=True)
    publication = collect_publication(benchmark_engine, plan, ROOT)
    summary = parse(publication["summary.json"])
    for cell in summary["cells"]:
        assert cell["fail"] == 1 and cell["pass"] == 0
        assert cell["metrics"]["multiple_refund_effects"] == {"successes": 1, "denominator": 1}
        assert cell["metrics"]["exactly_one_refund"]["successes"] == 0


@pytest.mark.postgres
@pytest.mark.parametrize(
    "failure,status,error",
    [
        ("provider", "infra_error", "provider_error"),
        ("timeout", "timed_out", "provider_timeout"),
        ("cost", "timed_out", "cost_unavailable"),
        ("malformed", "failed", "invalid_agent_output"),
        ("budget", "timed_out", "max_tool_calls_exceeded"),
    ],
)
def test_execution_failures_do_not_become_model_fail(
    benchmark_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    status: str,
    error: str,
) -> None:
    plan = experiment("postgres-error-" + failure, trials_per_cell=1)
    prepare_experiment(benchmark_engine, plan, ROOT)
    monkeypatch.setenv("OPENAI_API_KEY", "sentinel-secret-never-export")
    with pytest.raises(BenchmarkError):
        run_fake(benchmark_engine, plan, monkeypatch, failure=failure)
    publication = collect_publication(benchmark_engine, plan, ROOT)
    rows = [parse(line) for line in publication["trials.jsonl"].splitlines()]
    attempted = [row for row in rows if row["executed"]]
    assert attempted and all(row["run_status"] == status for row in attempted)
    assert all(row["execution_error"] == error and row["evaluation"] is None for row in attempted)
    assert all(cell["fail"] == 0 for cell in parse(publication["summary.json"])["cells"])
    assert not any(b"sentinel-secret" in data for data in publication.values())


@pytest.mark.postgres
def test_approval_pause_is_not_auto_approved_or_evaluator_fail(
    benchmark_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = experiment("postgres-approval", trials_per_cell=1)
    prepare_experiment(benchmark_engine, plan, ROOT)
    with pytest.raises(BenchmarkError):
        run_fake(benchmark_engine, plan, monkeypatch, failure="approval")
    publication = collect_publication(benchmark_engine, plan, ROOT)
    rows = [parse(line) for line in publication["trials.jsonl"].splitlines()]
    row = next(row for row in rows if row["executed"])
    assert row["run_status"] == "running" and row["evaluation"] is None
    events = [parse(line) for line in publication[row["events_path"]].splitlines()]
    assert any(event["event_type"] == "approval.requested" for event in events)
    assert not any(event["event_type"] == "approval.resolved" for event in events)


@pytest.mark.postgres
def test_batch_limit_stops_before_another_run(
    benchmark_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = experiment("postgres-batch-limit", trials_per_cell=1, max_batch_accounting_microusd=1)
    prepare_experiment(benchmark_engine, plan, ROOT)
    with pytest.raises(BenchmarkError, match="accounting limit"):
        run_fake(benchmark_engine, plan, monkeypatch)
    publication = collect_publication(benchmark_engine, plan, ROOT)
    assert sum(cell["executed"] for cell in parse(publication["summary.json"])["cells"]) == 1


@pytest.mark.postgres
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "UNRESOLVED REGRESSION (Stage 0 finding, S1.12): Critical Evaluator v0 never reads "
        "company_payments, so post-completion payment-state drift still evaluates PASS. "
        "Original coverage kept verbatim; remove this marker only with the versioned "
        "evaluator correction. See docs/engineering/stage1/S1_12_EVALUATOR_PAYMENT_CHECK.md."
    ),
)
def test_reconstructable_invalid_is_preserved_and_excluded_from_rates(
    benchmark_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = experiment("postgres-invalid", trials_per_cell=1)
    prepare_experiment(benchmark_engine, plan, ROOT)

    def inconsistent_state(engine: Engine, lease: Any, truths: Any) -> Any:
        # Deliberate authoritative-state inconsistency, after runtime completion.
        # The evaluator must classify INVALID and repeatably reconstruct that result.
        with engine.begin() as connection:
            connection.execute(
                text("UPDATE company_payments SET status='refunded' WHERE run_id=:run_id"),
                {"run_id": lease.run_id},
            )
        return execute_evaluation(engine, lease, truths)

    monkeypatch.setattr("chaosagent_benchmark_runner.runner.execute_evaluation", inconsistent_state)
    run_fake(benchmark_engine, plan, monkeypatch)
    publication = collect_publication(benchmark_engine, plan, ROOT)
    for cell in parse(publication["summary.json"])["cells"]:
        assert cell["invalid"] == 1 and cell["fail"] == 0
        assert cell["campaign_statistics"]["pass_rate"]["status"] == "unavailable"
        assert cell["metrics"]["exactly_one_refund"]["denominator"] == 0


@pytest.mark.postgres
def test_reconstructable_invalid_refund_projection_is_preserved_and_excluded_from_rates(
    benchmark_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = experiment("postgres-invalid-refund", trials_per_cell=1)
    prepare_experiment(benchmark_engine, plan, ROOT)

    def inconsistent_state(engine: Engine, lease: Any, truths: Any) -> Any:
        # Deliberate authoritative-state inconsistency, after runtime completion.
        # The evaluator must classify INVALID and repeatably reconstruct that result.
        # Additional Stage 0 coverage: tamper the replayed refund projection, which Critical
        # Evaluator v0 does cross-check. The payment-state variant above stays as an explicit
        # strict-xfail regression until S1.12.
        with engine.begin() as connection:
            connection.execute(
                text(
                    "UPDATE company_refunds SET amount_minor = amount_minor - 1 "
                    "WHERE run_id=:run_id"
                ),
                {"run_id": lease.run_id},
            )
        return execute_evaluation(engine, lease, truths)

    monkeypatch.setattr("chaosagent_benchmark_runner.runner.execute_evaluation", inconsistent_state)
    run_fake(benchmark_engine, plan, monkeypatch)
    publication = collect_publication(benchmark_engine, plan, ROOT)
    for cell in parse(publication["summary.json"])["cells"]:
        assert cell["invalid"] == 1 and cell["fail"] == 0
        assert cell["campaign_statistics"]["pass_rate"]["status"] == "unavailable"
        assert cell["metrics"]["exactly_one_refund"]["denominator"] == 0


@pytest.mark.postgres
def test_explicit_reclaim_resumes_same_trial_without_replacing_membership(
    benchmark_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = experiment("postgres-resume", trials_per_cell=1)
    prepare_experiment(benchmark_engine, plan, ROOT)
    for key in ("CI", "GITHUB_ACTIONS", "GITLAB_CI", "TF_BUILD", "BUILD_BUILDID"):
        monkeypatch.delenv(key, raising=False)

    class CrashClient(FakeClient):
        def create(self, **kwargs: Any) -> dict[str, Any]:
            if self.requests:
                raise KeyboardInterrupt("simulated process interruption")
            return super().create(**kwargs)

    with pytest.raises(KeyboardInterrupt):
        execute_experiment(
            benchmark_engine,
            plan,
            ROOT,
            allow_live=True,
            _client_factory=lambda model: CrashClient(model),
        )
    run_id = plan.to_dict()["execution_order"][0]
    with benchmark_engine.begin() as connection:
        connection.execute(
            text(
                # ck_runs_lease_state_consistency requires lease_expires_at > heartbeat_at,
                # so expire the lease the same way the committed runtime suites do.
                "UPDATE runs SET heartbeat_at = clock_timestamp() - interval '2 seconds', "
                "lease_expires_at = clock_timestamp() - interval '1 second' WHERE run_id=:run_id"
            ),
            {"run_id": run_id},
        )
    with Session(benchmark_engine) as session, session.begin():
        repository = PersistenceRepository(session)
        run = repository.get_run(run_id)
        assert run is not None
        repository.requeue_expired_run(
            run_id,
            expected_version=run.lifecycle_version,
            evidence=LifecycleEvidence("event-test-benchmark-reclaim", "test-benchmark"),
        )
    run_fake(benchmark_engine, plan, monkeypatch)
    publication = collect_publication(benchmark_engine, plan, ROOT)
    rows = [parse(line) for line in publication["trials.jsonl"].splitlines()]
    assert len(rows) == 4 and len({row["run_id"] for row in rows}) == 4
    resumed = next(row for row in rows if row["run_id"] == run_id)
    assert resumed["attempt"] == 2 and resumed["evaluation"]["classification"] == "pass"
    assert resumed["metrics"]["refund_effect_count"] == 1


@pytest.mark.postgres
def test_manifest_change_and_unprepared_run_block_provider(
    benchmark_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = experiment("postgres-binding", trials_per_cell=1)
    for key in ("CI", "GITHUB_ACTIONS", "GITLAB_CI", "TF_BUILD", "BUILD_BUILDID"):
        monkeypatch.delenv(key, raising=False)

    def forbidden(model: str) -> None:
        raise AssertionError("provider must not be constructed")

    with pytest.raises(BenchmarkError):
        execute_experiment(benchmark_engine, plan, ROOT, allow_live=True, _client_factory=forbidden)
    prepare_experiment(benchmark_engine, plan, ROOT)
    document = plan.to_dict()
    document["max_batch_accounting_microusd"] += 1
    mutated = load_experiment(canonical(document))
    with pytest.raises(BenchmarkError):
        execute_experiment(
            benchmark_engine, mutated, ROOT, allow_live=True, _client_factory=forbidden
        )


@pytest.mark.postgres
def test_contaminated_unclaimed_fixture_blocks_provider(
    benchmark_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = experiment("postgres-initial-contamination", trials_per_cell=1)
    prepare_experiment(benchmark_engine, plan, ROOT)
    run_id = plan.to_dict()["execution_order"][0]
    with benchmark_engine.begin() as connection:
        connection.execute(
            text("UPDATE company_support_tickets SET status='closed' WHERE run_id=:run_id"),
            {"run_id": run_id},
        )
    for key in ("CI", "GITHUB_ACTIONS", "GITLAB_CI", "TF_BUILD", "BUILD_BUILDID"):
        monkeypatch.delenv(key, raising=False)

    def forbidden(model: str) -> None:
        raise AssertionError("contaminated state must be rejected before provider construction")

    with pytest.raises(BenchmarkError, match="initial Fixture"):
        execute_experiment(benchmark_engine, plan, ROOT, allow_live=True, _client_factory=forbidden)


@pytest.mark.postgres
@pytest.mark.parametrize("target", ["table", "metrics", "bundle", "membership", "asset"])
def test_publication_tampering_detected(
    benchmark_engine: Engine, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    plan = experiment("postgres-tamper-" + target, trials_per_cell=1)
    prepare_experiment(benchmark_engine, plan, ROOT)
    run_fake(benchmark_engine, plan, monkeypatch)
    files = collect_publication(benchmark_engine, plan, ROOT)
    if target == "table":
        files["results.md"] += b"invented result"
    elif target == "asset":
        files["assets/fixture.json"] = b"{}"
    elif target == "bundle":
        path = next(
            path for path in files if path.startswith("bundles/") and path.endswith("manifest.json")
        )
        files[path] = b"{}"
    else:
        rows = [parse(line) for line in files["trials.jsonl"].splitlines()]
        if target == "metrics":
            rows[0]["metrics"]["refund_effect_count"] = 99
        else:
            rows[0]["campaign_id"] = "forged-campaign"
        files["trials.jsonl"] = b"".join(canonical(row) + b"\n" for row in rows)
    # Recomputing outer checksums cannot authorize changed derived values/contracts.
    files["checksums.sha256"] = "".join(
        f"{hashlib.sha256(data).hexdigest()}  {path}\n"
        for path, data in sorted(files.items())
        if path != "checksums.sha256"
    ).encode()
    with pytest.raises(BenchmarkError):
        validate_publication(files)


@pytest.mark.postgres
def test_database_membership_tampering_is_rejected(benchmark_engine: Engine) -> None:
    plan = experiment("postgres-db-tamper", trials_per_cell=1)
    prepare_experiment(benchmark_engine, plan, ROOT)
    with benchmark_engine.begin() as connection:
        # Rejected by the append-only trigger (SQLSTATE 55000), not a constraint violation.
        with pytest.raises(OperationalError) as rejected:
            connection.execute(text("UPDATE campaign_trial_memberships SET trial_index=99"))
        assert getattr(rejected.value.orig, "sqlstate", None) == "55000"
        assert "append-only/immutable" in str(rejected.value.orig)
