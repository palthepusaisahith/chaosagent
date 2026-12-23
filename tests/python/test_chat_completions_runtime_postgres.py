"""S1.5 acceptance: an Agent Configuration v1 Run through the real runtime and PostgreSQL.

Offline scripted provider clients only (no network, no model). Verifies: v1 persistence,
adapter identity re-verification, approval pause/resume with a fresh adapter built from the
persisted v1 document, zero-rate accounting, evidence provider/model fields, and that a 429
is classified as infrastructure (provider_rate_limited), never as a model failure.
"""

from __future__ import annotations

import json
from typing import Any, cast
from uuid import uuid4

import httpx2
import pytest
from chaosagent_agent_configurations import loads_versioned_agent_configuration
from chaosagent_agent_runtime import execute_run
from chaosagent_persistence import PersistenceRepository
from chaosagent_provider_chat_completions import ChatCompletionsAdapter
from openai import RateLimitError
from sqlalchemy import Engine
from sqlalchemy.orm import Session
from test_agent_configuration_v1 import v1_zero_rate
from test_agent_runtime_postgres import _create_run, _unique, runtime_engine  # noqa: F401
from test_chat_completions_provider import FakeClient, completion, tool_call


def _v1(identifier: str) -> Any:
    document = v1_zero_rate()
    document["agent_configuration_id"] = identifier
    return loads_versioned_agent_configuration(json.dumps(document))


REFUND_6000 = {
    "order_id": "ORD-1007",
    "payment_id": "PAY-1007",
    "amount_minor": 6000,
    "reason": "Approval restart test",
    "idempotency_key": "chat-approval-restart",
}


@pytest.mark.postgres
def test_v1_chat_run_pauses_resumes_with_fresh_adapter_and_reaches_evaluation_ready(
    runtime_engine: Engine,  # noqa: F811
) -> None:
    configuration = _v1(_unique("chat-v1-approval"))
    claimed = _create_run(runtime_engine, agent_configuration=configuration)
    first = FakeClient(
        completion(
            {
                "role": "assistant",
                "content": None,
                "reasoning": "refund needs approval",
                "tool_calls": [
                    tool_call(
                        "chaosagent_payments__refund",
                        json.dumps(REFUND_6000),
                        call_id="provider-chat-refund",
                    )
                ],
            },
            finish="tool_calls",
            usage={"prompt_tokens": 400, "completion_tokens": 30, "total_tokens": 430},
        )
    )
    paused = execute_run(
        runtime_engine, claimed.lease, ChatCompletionsAdapter(configuration, client=first)
    )
    assert paused.status == "waiting_for_approval" and paused.approval_id is not None
    with Session(runtime_engine) as session, session.begin():
        PersistenceRepository(session).resolve_approval_request(
            paused.approval_id,
            result="approved",
            actor_id="reviewer-chat-restart",
            resolution_event_id=_unique("event-chat-approval-resolution"),
        )

    document = configuration.to_dict()
    with Session(runtime_engine) as session:
        persisted = PersistenceRepository(session).get_agent_configuration_reference(
            cast(str, document["agent_configuration_id"]), cast(str, document["revision"])
        )
    assert persisted is not None and persisted.configuration is not None
    assert persisted.configuration.canonical_bytes == configuration.canonical_bytes
    second = FakeClient(
        completion(
            {"role": "assistant", "content": "Approved refund complete"},
            usage={"prompt_tokens": 600, "completion_tokens": 10, "total_tokens": 610},
        )
    )
    resumed = execute_run(
        runtime_engine,
        claimed.lease,
        ChatCompletionsAdapter(persisted.configuration, client=second),
    )
    assert resumed.status == "evaluation_ready"

    messages = cast(list[dict[str, object]], second.completions.requests[0]["messages"])
    assert [message["role"] for message in messages] == [
        "system",
        "user",
        "assistant",
        "tool",
        "user",
    ]
    assert "retry/approval outcome" in json.dumps(messages[-1])
    assert "reasoning" not in json.dumps(second.completions.requests)

    with Session(runtime_engine) as session:
        repository = PersistenceRepository(session)
        state = repository.get_run_company_state(claimed.run.run_id)
        checkpoint = repository.get_execution_checkpoint(claimed.run.run_id)
        events = [row.event.to_dict() for row in repository.fetch_events(claimed.run.run_id)]
    assert state is not None and len(state.refunds) == 1
    assert checkpoint is not None
    assert checkpoint.document["known_cost_microusd"] == 0
    assert checkpoint.document["cost_complete"] is True
    models = [
        cast(dict[str, object], event["payload"])["model"]
        for event in events
        if event["event_type"] == "agent.step"
        and cast(dict[str, object], event["payload"])["phase"] == "completed"
    ]
    assert len(models) == 2
    for model in models:
        model = cast(dict[str, object], model)
        assert model["provider"] == "ollama" and model["requested_model"] == "gpt-oss:20b"


@pytest.mark.postgres
def test_v1_chat_rate_limit_is_infrastructure_not_model_failure(
    runtime_engine: Engine,  # noqa: F811
) -> None:
    configuration = _v1(_unique("chat-v1-429"))
    claimed = _create_run(runtime_engine, agent_configuration=configuration)
    request = httpx2.Request("POST", "http://127.0.0.1:11434/v1/chat/completions")
    limited = RateLimitError(
        "secret quota " + uuid4().hex,
        response=httpx2.Response(429, request=request),
        body=None,
    )
    result = execute_run(
        runtime_engine,
        claimed.lease,
        ChatCompletionsAdapter(configuration, client=FakeClient(limited)),
    )
    assert (result.status, result.error_code) == ("infra_error", "provider_rate_limited")
    with Session(runtime_engine) as session:
        events = PersistenceRepository(session).fetch_events(claimed.run.run_id)
        serialized = json.dumps([row.event.to_dict() for row in events])
    assert "secret quota" not in serialized


@pytest.mark.postgres
def test_v1_adapter_for_a_different_configuration_is_rejected(
    runtime_engine: Engine,  # noqa: F811
) -> None:
    bound = _v1(_unique("chat-v1-bound"))
    claimed = _create_run(runtime_engine, agent_configuration=bound)
    other_document = bound.to_dict()
    other_document["temperature"] = 0.5  # same id/revision, different content and digest
    other = loads_versioned_agent_configuration(json.dumps(other_document))
    client = FakeClient(completion({"role": "assistant", "content": "never"}))
    result = execute_run(
        runtime_engine, claimed.lease, ChatCompletionsAdapter(other, client=client)
    )
    # Fail closed before any provider contact: the frozen Run digest does not match.
    assert (result.status, result.error_code) == ("run_not_ready", "internal_error")
    assert client.completions.requests == []


# --------------------------------------------------------------------------- F03 / F05


def _document(identifier: str, **overrides: object) -> Any:
    document = v1_zero_rate()
    document["agent_configuration_id"] = identifier
    document.update(overrides)
    return document


@pytest.mark.postgres
def test_secret_like_provider_metadata_never_reaches_evidence_or_telemetry(
    runtime_engine: Engine,  # noqa: F811
) -> None:
    from chaosagent_telemetry.testing import install_test_providers, reset_test_telemetry
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    leak = "LEAKMARKER" + uuid4().hex[:6]
    configuration = loads_versioned_agent_configuration(
        json.dumps(_document(_unique("chat-v1-f03")))
    )
    claimed = _create_run(runtime_engine, agent_configuration=configuration)
    client = FakeClient(
        completion(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    tool_call(
                        "chaosagent_orders__get", '{"order_id":"ORD-1007"}', call_id=f"sk-{leak}"
                    )
                ],
            },
            finish="tool_calls",
            model=f"sk-live-{leak}",
            id=f"gsk_{leak}",
        ),
        completion(
            {"role": "assistant", "content": "Order checked."},
            model=f"https://evil.example/{leak}",
            id=f"OPENAI_{leak}_KEY",
        ),
    )
    exporter = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(exporter))
    metric_reader = InMemoryMetricReader()
    reset_test_telemetry()
    installation = install_test_providers(
        tracer_provider, MeterProvider(metric_readers=[metric_reader])
    )
    try:
        result = execute_run(
            runtime_engine, claimed.lease, ChatCompletionsAdapter(configuration, client=client)
        )
        telemetry = repr(exporter.get_finished_spans()) + repr(metric_reader.get_metrics_data())
    finally:
        installation.shutdown()
    assert result.status == "evaluation_ready"
    with Session(runtime_engine) as session:
        repository = PersistenceRepository(session)
        events = [row.event.to_dict() for row in repository.fetch_events(claimed.run.run_id)]
        checkpoint = repository.get_execution_checkpoint(claimed.run.run_id)
    assert checkpoint is not None
    for boundary, text in {
        "events": json.dumps(events),
        "checkpoint": repr(checkpoint.document),
        "telemetry": telemetry,
        "result": repr(result),
        "provider_requests": json.dumps(client.completions.requests),
    }.items():
        assert leak not in text, f"secret-like provider metadata reached {boundary}"


USAGE_PERSISTENCE = [
    # (policy overrides, usage, expected status, expected error, cost_complete, known cost)
    ({"usage_requirement": "optional"}, None, "evaluation_ready", None, True, 0),
    ({"usage_requirement": "required"}, None, "timed_out", "cost_unavailable", False, None),
    (
        {"usage_requirement": "required"},
        {"prompt_tokens": 9, "completion_tokens": 1, "total_tokens": 3},
        "timed_out",
        "cost_unavailable",
        False,
        None,
    ),
    (
        {"usage_requirement": "required"},
        {"prompt_tokens": 9, "completion_tokens": 1, "total_tokens": 10},
        "evaluation_ready",
        None,
        True,
        0,
    ),
]


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("overrides", "usage", "status", "error", "complete", "known"),
    USAGE_PERSISTENCE,
    ids=["optional-missing", "required-missing", "required-inconsistent", "required-valid"],
)
def test_usage_policy_persists_cost_completeness(
    runtime_engine: Engine,  # noqa: F811
    overrides: dict[str, object],
    usage: object,
    status: str,
    error: str | None,
    complete: bool,
    known: int | None,
) -> None:
    configuration = loads_versioned_agent_configuration(
        json.dumps(_document(_unique("chat-v1-f05"), **overrides))
    )
    claimed = _create_run(runtime_engine, agent_configuration=configuration)
    client = FakeClient(completion({"role": "assistant", "content": "Done."}, usage=usage))
    result = execute_run(
        runtime_engine, claimed.lease, ChatCompletionsAdapter(configuration, client=client)
    )
    assert (result.status, result.error_code) == (status, error)
    with Session(runtime_engine) as session:
        checkpoint = PersistenceRepository(session).get_execution_checkpoint(claimed.run.run_id)
    assert checkpoint is not None
    assert checkpoint.document["cost_complete"] is complete
    if known is not None:
        assert checkpoint.document["known_cost_microusd"] == known


# --------------------------------------------------------------------------- F09 acceptance

from chaosagent_evaluators import execute_evaluation, load_ground_truth_v0  # noqa: E402
from chaosagent_faults import FaultEngine, compile_fault_plan_v0  # noqa: E402
from chaosagent_persistence import LifecycleEvidence  # noqa: E402
from sqlalchemy import text as sql_text  # noqa: E402
from test_agent_runtime_postgres import (  # noqa: E402
    EVALUATED_SCENARIO_PATH,
    GROUND_TRUTH_PATH,
    ROOT,
)
from test_chat_completions_provider import groq  # noqa: E402

CLEAN_TRUTH_PATH = (
    ROOT / "benchmarks/shipment-refund/ground-truth/refund-once-and-close-ticket.clean.v0.json"
)
# Same pairing as the benchmark runner: clean control = live-clean scenario (rev 4) + clean
# ground truth (rev 2); faulted = evaluated scenario (rev 2) + flagship ground truth (rev 1).
CLEAN_SCENARIO_PATH = (
    ROOT / "benchmarks/shipment-refund/scenarios/shipment-refund.live-clean.v0.json"
)
ACK_LOST: list[dict[str, object]] = [
    {
        "id": "refund-ack-lost",
        "kind": "ambiguous_post_commit_timeout",
        "match": {"tool_id": "payments.refund", "phase": "after_commit"},
        "activation": {"probability_ppm": 1_000_000, "max_occurrences": 1},
        "parameters": {"duration_ms": 1},
    }
]
SCRIPT_REFUND: dict[str, object] = {
    "order_id": "ORD-1007",
    "payment_id": "PAY-1007",
    "amount_minor": 5000,
    "reason": "Failed shipment",
    "idempotency_key": "chat-cell-refund",
}
SCRIPT_TICKET: dict[str, object] = {
    "ticket_id": "TKT-204",
    "status": "closed",
    "note": "Refund completed after shipment failure.",
    "idempotency_key": "chat-cell-ticket",
}
STEP_USAGE = {"prompt_tokens": 300, "completion_tokens": 20, "total_tokens": 320}


def _call_step(call_id: str, alias: str, arguments: dict[str, object]) -> object:
    return completion(
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [tool_call(alias, json.dumps(arguments), call_id=call_id)],
        },
        finish="tool_calls",
        usage=STEP_USAGE,
    )


def _script(faulted: bool) -> list[object]:
    steps = [_call_step("refund-first", "chaosagent_payments__refund", SCRIPT_REFUND)]
    if faulted:  # the ack was lost: replay with the SAME idempotency key
        steps.append(_call_step("refund-replay", "chaosagent_payments__refund", SCRIPT_REFUND))
    steps.append(_call_step("close-ticket", "chaosagent_support__update_ticket", SCRIPT_TICKET))
    steps.append(
        completion(
            {"role": "assistant", "content": "Refund confirmed exactly once."}, usage=STEP_USAGE
        )
    )
    return steps


def _fault_engine(engine: Engine, claimed: Any) -> FaultEngine:
    with Session(engine) as session:
        record = PersistenceRepository(session).get_scenario_revision(
            claimed.run.scenario.id, claimed.run.scenario.revision
        )
    assert record is not None
    return FaultEngine(compile_fault_plan_v0(record.scenario), run_seed=1616)


def _verdict(engine: Engine, claimed: Any, faulted: bool) -> tuple[str, int]:
    truth = load_ground_truth_v0(GROUND_TRUTH_PATH if faulted else CLEAN_TRUTH_PATH)
    evaluation = execute_evaluation(engine, claimed.lease, (truth,))
    assert evaluation.status == "completed" and evaluation.result is not None
    with Session(engine) as session:
        state = PersistenceRepository(session).get_run_company_state(claimed.run.run_id)
    assert state is not None
    return str(evaluation.result.to_dict()["classification"]), len(state.refunds)


CELLS = [
    (profile, condition)
    for profile in ("ollama-local", "groq")
    for condition in ("clean", "refund-ack-lost")
]


@pytest.mark.postgres
@pytest.mark.parametrize(("profile", "condition"), CELLS, ids=[f"{p}-{c}" for p, c in CELLS])
def test_four_cell_scripted_execution_evaluates_pass_with_exactly_one_refund(
    runtime_engine: Engine,  # noqa: F811
    profile: str,
    condition: str,
) -> None:
    faulted = condition == "refund-ack-lost"
    document = v1_zero_rate() if profile == "ollama-local" else groq()
    document["agent_configuration_id"] = _unique(f"cell-{profile}")
    configuration = loads_versioned_agent_configuration(json.dumps(document))
    claimed = _create_run(
        runtime_engine,
        agent_configuration=configuration,
        faults=ACK_LOST if faulted else [],
        scenario_path=EVALUATED_SCENARIO_PATH if faulted else CLEAN_SCENARIO_PATH,
    )
    client = FakeClient(*_script(faulted))
    result = execute_run(
        runtime_engine,
        claimed.lease,
        ChatCompletionsAdapter(configuration, client=client),
        fault_engine=_fault_engine(runtime_engine, claimed),
    )
    assert result.status == "evaluation_ready", result
    assert _verdict(runtime_engine, claimed, faulted) == ("pass", 1)
    with Session(runtime_engine) as session:
        checkpoint = PersistenceRepository(session).get_execution_checkpoint(claimed.run.run_id)
    assert checkpoint is not None and checkpoint.document["cost_complete"] is True


class _CrashOnCall(FakeClient):
    """Simulates the worker process dying while the provider call is in flight."""

    def __init__(self, crash_at: int, *outputs: object) -> None:
        super().__init__(*outputs)
        self.crash_at = crash_at
        original = self.completions.create

        def create(**kwargs: object) -> object:
            if len(self.completions.requests) + 1 == self.crash_at:
                self.completions.requests.append(dict(kwargs))
                raise KeyboardInterrupt("simulated worker crash")
            return original(**kwargs)

        self.completions.create = create  # type: ignore[method-assign]


@pytest.mark.postgres
def test_crash_reclaim_resumes_v1_run_without_duplicate_effects(
    runtime_engine: Engine,  # noqa: F811
) -> None:
    document = v1_zero_rate()
    document["agent_configuration_id"] = _unique("chat-v1-reclaim")
    configuration = loads_versioned_agent_configuration(json.dumps(document))
    claimed = _create_run(
        runtime_engine,
        agent_configuration=configuration,
        faults=ACK_LOST,
        scenario_path=EVALUATED_SCENARIO_PATH,
    )
    script = _script(faulted=True)
    crashing = _CrashOnCall(3, *script[:2])  # refund + replay succeed, crash before the ticket
    with pytest.raises(KeyboardInterrupt):
        execute_run(
            runtime_engine,
            claimed.lease,
            ChatCompletionsAdapter(configuration, client=crashing),
            fault_engine=_fault_engine(runtime_engine, claimed),
        )
    run_id = claimed.run.run_id
    with runtime_engine.begin() as connection:
        connection.execute(
            sql_text(
                "UPDATE public.runs SET heartbeat_at = clock_timestamp() - interval '2 seconds', "
                "lease_expires_at = clock_timestamp() - interval '1 second' WHERE run_id = :run_id"
            ),
            {"run_id": run_id},
        )
    with Session(runtime_engine) as session, session.begin():
        repository = PersistenceRepository(session)
        run = repository.get_run(run_id)
        assert run is not None
        repository.requeue_expired_run(
            run_id,
            expected_version=run.lifecycle_version,
            evidence=LifecycleEvidence(_unique("event-reclaim"), "chat-reclaim-test"),
        )
        reclaimed = repository.claim_next_run(
            "worker-reclaim",
            lease_duration_seconds=600,
            evidence=LifecycleEvidence(_unique("event-reclaim-claim"), "chat-reclaim-test"),
            run_id=run_id,
        )
        persisted = repository.get_agent_configuration_reference(
            cast(str, document["agent_configuration_id"]), cast(str, document["revision"])
        )
    assert reclaimed is not None and reclaimed.run.attempt == 2
    assert persisted is not None and persisted.configuration is not None
    resumed_client = FakeClient(*script[2:])
    resumed = execute_run(
        runtime_engine,
        reclaimed.lease,
        ChatCompletionsAdapter(persisted.configuration, client=resumed_client),
        fault_engine=_fault_engine(runtime_engine, reclaimed),
    )
    assert resumed.status == "evaluation_ready", resumed
    # The resumed provider request replays the durable trajectory (refund, replay, results).
    roles = [
        m["role"]
        for m in cast(list[dict[str, object]], resumed_client.completions.requests[0]["messages"])
    ]
    assert roles.count("tool") == 2
    assert _verdict(runtime_engine, reclaimed, faulted=True) == ("pass", 1)
