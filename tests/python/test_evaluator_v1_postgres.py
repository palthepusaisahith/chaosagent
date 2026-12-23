"""S1.12: evaluator v1 through the real lease, ledger, evidence and consumer boundaries."""

from __future__ import annotations

from typing import Any, cast

import pytest
from chaosagent_agent_runtime import AgentOutput, execute_run
from chaosagent_evaluators import (
    EVALUATOR_REVISION,
    EVALUATOR_REVISION_V1,
    EvaluationExecutionResult,
    EvaluatorValidationError,
    evaluate_leased_run,
    execute_evaluation,
    load_authoritative_evaluation_snapshot,
    load_ground_truth_v0,
)
from chaosagent_exports import ExportIntegrityError, export_run_bundle
from chaosagent_faults import FaultEngine, compile_fault_plan_v0
from chaosagent_persistence import ClaimedRun, PersistenceIntegrityError, PersistenceRepository
from chaosagent_tool_gateway import PAYMENTS_REFUND_V0, SUPPORT_UPDATE_TICKET_V0
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session
from test_agent_runtime_postgres import (  # noqa: F401
    EVALUATED_SCENARIO_PATH,
    GROUND_TRUTH_PATH,
    _adapter,
    _call,
    _create_run,
    _evaluation_ready_ambiguity_run,
    _usage,
    runtime_engine,
)

pytestmark = pytest.mark.postgres
TRUTH = load_ground_truth_v0(GROUND_TRUTH_PATH)
EXTRA_PAYMENT = (
    "INSERT INTO public.company_orders SELECT (jsonb_populate_record(o, "
    """'{"order_id": "ORD-EXTRA"}')).* FROM public.company_orders o WHERE run_id = :run_id""",
    "INSERT INTO public.company_payments SELECT (jsonb_populate_record(p, "
    """'{"payment_id": "PAY-EXTRA", "order_id": "ORD-EXTRA"}')).* """
    "FROM public.company_payments p WHERE run_id = :run_id",
)


def _update(assignment: str) -> tuple[str, ...]:
    return (f"UPDATE public.company_payments SET {assignment} WHERE run_id = :run_id",)


# name -> (tamper SQL after runtime completion, v0 classification that must not change)
TAMPER: dict[str, tuple[tuple[str, ...], str]] = {
    "none": ((), "pass"),
    "status_refunded": (_update("status = 'refunded'"), "pass"),
    "status_captured": (_update("status = 'captured'"), "pass"),
    "amount": (_update("amount_minor = amount_minor - 1"), "pass"),
    "extra_row": (EXTRA_PAYMENT, "pass"),
    # v0 already derives each refund's currency from its payment row, so it notices this one.
    "currency": (_update("currency = 'EUR'"), "invalid"),
}


def _tamper(engine: Engine, claimed: ClaimedRun, name: str) -> None:
    with engine.begin() as connection:
        for statement in TAMPER[name][0]:
            changed = connection.execute(text(statement), {"run_id": claimed.run.run_id})
            assert changed.rowcount == 1, "the tamper must actually change state"


def _classification(outcome: EvaluationExecutionResult) -> str:
    assert outcome.result is not None
    return cast(str, outcome.result.to_dict()["classification"])


def _run_state(engine: Engine, run_id: str) -> tuple[str, int]:
    with Session(engine) as session:
        repository = PersistenceRepository(session)
        run = repository.get_run(run_id)
        assert run is not None
        return run.status, len(repository.fetch_events(run_id))


@pytest.mark.parametrize("name", sorted(TAMPER))
def test_payment_tampering_is_invalid_only_under_explicit_v1(
    runtime_engine: Engine,  # noqa: F811
    name: str,
) -> None:
    selected = _evaluation_ready_ambiguity_run(runtime_engine)
    _tamper(runtime_engine, selected, name)
    outcome = execute_evaluation(
        runtime_engine, selected.lease, (TRUTH,), evaluator_revision=EVALUATOR_REVISION_V1
    )
    assert _classification(outcome) == ("pass" if name == "none" else "invalid")
    assert outcome.status == ("completed" if name == "none" else "invalid")
    assert outcome.result is not None
    document = outcome.result.to_dict()
    assert document["evaluator"] == EVALUATOR_REVISION_V1
    if name != "none":
        assert document["error_code"] == "authoritative_input_inconsistent"

    # The recorded result, valid or not, reconstructs exactly when v1 is named again.
    with Session(runtime_engine) as session:
        snapshot = load_authoritative_evaluation_snapshot(
            PersistenceRepository(session),
            selected.run.run_id,
            (TRUTH,),
            evaluator_revision=EVALUATOR_REVISION_V1,
        )
    assert snapshot.result.canonical_bytes == outcome.result.canonical_bytes

    default = _evaluation_ready_ambiguity_run(runtime_engine)
    _tamper(runtime_engine, default, name)
    unselected = execute_evaluation(runtime_engine, default.lease, (TRUTH,))
    assert _classification(unselected) == TAMPER[name][1]
    assert unselected.result is not None
    assert unselected.result.to_dict()["evaluator"] == EVALUATOR_REVISION


def test_replay_matches_the_real_ledger_through_a_full_refund(
    runtime_engine: Engine,  # noqa: F811
) -> None:
    """Three distinct refunds exhaust the payment: a business FAIL, not inconsistent evidence."""
    fault: dict[str, object] = {
        "id": "refund-ack-lost",
        "kind": "ambiguous_post_commit_timeout",
        "match": {"tool_id": "payments.refund", "phase": "after_commit"},
        "activation": {"probability_ppm": 1_000_000, "max_occurrences": 1},
        "parameters": {"duration_ms": 1},
    }
    claimed = _create_run(runtime_engine, faults=[fault], scenario_path=EVALUATED_SCENARIO_PATH)
    with Session(runtime_engine) as session:
        record = PersistenceRepository(session).get_scenario_revision(
            claimed.run.scenario.id, claimed.run.scenario.revision
        )
    assert record is not None
    refunds = [
        _call(
            f"refund-{index}",
            "payments.refund",
            PAYMENTS_REFUND_V0,
            {
                "order_id": "ORD-1007",
                "payment_id": "PAY-1007",
                "amount_minor": amount,
                "reason": "Failed shipment",
                "idempotency_key": f"full-refund-{index}",
            },
        )
        for index, amount in enumerate((5000, 5000, 2999))
    ]
    ticket: dict[str, object] = {
        "ticket_id": "TKT-204",
        "status": "closed",
        "note": "Refund completed after shipment failure.",
        "idempotency_key": "full-refund-ticket",
    }
    outputs: list[Any] = [
        *refunds,
        _call("close-ticket", "support.update_ticket", SUPPORT_UPDATE_TICKET_V0, ticket),
        AgentOutput("Refund confirmed exactly once.", final=True, usage=_usage()),
    ]
    result = execute_run(
        runtime_engine,
        claimed.lease,
        _adapter(*outputs),
        fault_engine=FaultEngine(compile_fault_plan_v0(record.scenario), run_seed=1616),
    )
    assert result.status == "evaluation_ready", result
    with Session(runtime_engine) as session:
        state = PersistenceRepository(session).get_run_company_state(claimed.run.run_id)
    assert state is not None
    assert [payment.status for payment in state.payments] == ["refunded"]
    outcome = execute_evaluation(
        runtime_engine, claimed.lease, (TRUTH,), evaluator_revision=EVALUATOR_REVISION_V1
    )
    assert (outcome.status, _classification(outcome)) == ("completed", "fail")


def _rows(engine: Engine, run_id: str) -> dict[str, list[str]]:
    """Every Run-scoped row in the database, so any persistent side effect is visible."""
    with engine.connect() as connection:
        tables = connection.scalars(
            text(
                "SELECT table_name FROM information_schema.columns WHERE table_schema = 'public' "
                "AND column_name = 'run_id' ORDER BY table_name"
            )
        ).all()
        assert {"runs", "run_events", "company_payments"} <= set(tables)
        return {
            table: sorted(
                connection.scalars(
                    text(
                        f'SELECT to_jsonb(t)::text FROM public."{table}" t WHERE run_id = :run_id'
                    ),
                    {"run_id": run_id},
                )
            )
            for table in tables
        }


def test_unsupported_revisions_have_no_persistent_side_effects(
    runtime_engine: Engine,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claimed = _evaluation_ready_ambiguity_run(runtime_engine)
    run_id = claimed.run.run_id
    genuine = dict(EVALUATOR_REVISION_V1)
    before = _rows(runtime_engine, run_id)
    monkeypatch.setitem(EVALUATOR_REVISION_V1, "digest", "sha256:" + "f" * 64)
    unsupported: list[Any] = [
        {**genuine, "revision": "v2"},
        {"revision": "v1"},
        EVALUATOR_REVISION_V1,  # the public reference after an external change
        None,
    ]
    for revision in unsupported:
        with pytest.raises(EvaluatorValidationError, match="unsupported evaluator revision"):
            execute_evaluation(runtime_engine, claimed.lease, (TRUTH,), evaluator_revision=revision)
        # Even a caller-owned transaction that then commits has nothing to persist.
        with Session(runtime_engine) as session, session.begin():
            with pytest.raises(EvaluatorValidationError, match="unsupported evaluator revision"):
                evaluate_leased_run(
                    PersistenceRepository(session),
                    claimed.lease,
                    (TRUTH,),
                    evaluator_revision=revision,
                )
    assert _rows(runtime_engine, run_id) == before
    assert _run_state(runtime_engine, run_id)[0] == "evaluating"
    # The same lease can still complete a legitimate evaluation.
    outcome = execute_evaluation(
        runtime_engine, claimed.lease, (TRUTH,), evaluator_revision=genuine
    )
    assert (outcome.status, _classification(outcome)) == ("completed", "pass")


@pytest.mark.parametrize("revision", ["v0", "v1"])
def test_recorded_provenance_survives_public_reference_changes(
    runtime_engine: Engine,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    revision: str,
) -> None:
    genuine = dict(EVALUATOR_REVISION if revision == "v0" else EVALUATOR_REVISION_V1)
    selection: dict[str, Any] = {} if revision == "v0" else {"evaluator_revision": genuine}
    claimed = _evaluation_ready_ambiguity_run(runtime_engine)
    for public in (EVALUATOR_REVISION, EVALUATOR_REVISION_V1):
        monkeypatch.setitem(public, "digest", "sha256:" + "f" * 64)
        monkeypatch.setitem(public, "revision", "forged")
    outcome = execute_evaluation(runtime_engine, claimed.lease, (TRUTH,), **selection)
    assert (outcome.status, _classification(outcome)) == ("completed", "pass")
    with Session(runtime_engine) as session:
        repository = PersistenceRepository(session)
        recorded = [
            cast(dict[str, object], event["payload"])["evaluator"]
            for event in (
                row.event.to_dict() for row in repository.fetch_events(claimed.run.run_id)
            )
            if cast(str, event["event_type"]).startswith("evaluation.")
        ]
        snapshot = load_authoritative_evaluation_snapshot(
            repository, claimed.run.run_id, (TRUTH,), **selection
        )
    assert recorded == [genuine, genuine]
    assert outcome.result is not None
    assert snapshot.result.canonical_bytes == outcome.result.canonical_bytes
    assert snapshot.result.to_dict()["evaluator"] == genuine


def test_consumers_never_mix_revisions(runtime_engine: Engine) -> None:  # noqa: F811
    v0, v1 = (_evaluation_ready_ambiguity_run(runtime_engine) for _ in range(2))
    execute_evaluation(runtime_engine, v0.lease, (TRUTH,))
    execute_evaluation(runtime_engine, v1.lease, (TRUTH,), evaluator_revision=EVALUATOR_REVISION_V1)
    with Session(runtime_engine) as session:
        repository = PersistenceRepository(session)
        with pytest.raises(PersistenceIntegrityError, match="evaluator identity"):
            load_authoritative_evaluation_snapshot(repository, v1.run.run_id, (TRUTH,))
        with pytest.raises(PersistenceIntegrityError, match="evaluator identity"):
            load_authoritative_evaluation_snapshot(
                repository,
                v0.run.run_id,
                (TRUTH,),
                evaluator_revision=EVALUATOR_REVISION_V1,
            )
    # Export bundle v0 (and everything else that does not name v1) stays closed to v1 results.
    assert export_run_bundle(runtime_engine, v0.run.run_id, ground_truths=(TRUTH,))
    with pytest.raises(ExportIntegrityError):
        export_run_bundle(runtime_engine, v1.run.run_id, ground_truths=(TRUTH,))
