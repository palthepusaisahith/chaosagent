"""S1.12: explicitly selected critical evaluator v1 (payment cross-check), offline.

Every v1 case names ``EVALUATOR_REVISION_V1``; nothing here relies on a default to reach v1.
"""

from __future__ import annotations

import copy
import importlib.util
import inspect
import json
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from typing import Any, cast

import chaosagent_evaluators
import pytest
import rfc8785
from chaosagent_evaluators import (
    EVALUATOR_REVISION,
    EVALUATOR_REVISION_V1,
    CampaignValidationError,
    EffectFact,
    EvaluationInput,
    EvaluatorValidationError,
    evaluate_critical_gates,
    evaluate_leased_run,
    execute_evaluation,
    invalid_evaluation_result_v0,
    load_authoritative_evaluation_snapshot,
    loads_evaluation_result,
)
from chaosagent_evaluators.campaigns import _mint_campaign_trial
from chaosagent_evaluators.engine import _EVALUATOR_V0, _EVALUATOR_V1, _replay_state_v1
from test_evaluators import _input

type Row = dict[str, object]
type Mutate = Callable[[list[Row]], None]

V0_DIGEST = "sha256:ba04d8b93a6bddcbef1c8b96375e94b06fc65e9efd77ac57486103c89e3d285e"
V1_DIGEST = "sha256:e38524ae35f4f7bbd9fb4bd3af4f0e4253ca538f6a119226a35091debff37590"


def _payment(payment_id: str, order_id: str, status: str, amount: int = 12999) -> Row:
    return {
        "payment_id": payment_id,
        "order_id": order_id,
        "status": status,
        "currency": "USD",
        "amount_minor": amount,
    }


def _with_payments() -> EvaluationInput:
    """The flagship input (one 5000 refund) plus its payment and one unrelated payment."""
    value = _input()
    initial = copy.deepcopy(value.initial_state)
    final = copy.deepcopy(value.final_state)
    other = _payment("PAY-2000", "ORD-2000", "captured", 700)
    initial["payments"] = [_payment("PAY-1007", "ORD-1007", "captured"), dict(other)]
    final["payments"] = [_payment("PAY-1007", "ORD-1007", "partially_refunded"), dict(other)]
    return replace(value, initial_state=initial, final_state=final)


def _tampered(mutate: Mutate) -> EvaluationInput:
    value = _with_payments()
    mutate(cast(list[Row], value.final_state["payments"]))
    return value


def _v1(value: EvaluationInput) -> dict[str, object]:
    return evaluate_critical_gates(value, evaluator_revision=EVALUATOR_REVISION_V1).to_dict()


def _set(index: int, **fields: object) -> Mutate:
    return lambda rows: rows[index].update(fields)


DRIFT: dict[str, Mutate] = {
    "status_refunded_after_partial_refund": _set(0, status="refunded"),
    "status_captured_after_partial_refund": _set(0, status="captured"),
    "status_of_untouched_payment": _set(1, status="refunded"),
    "amount": _set(0, amount_minor=12998),
    "amount_of_untouched_payment": _set(1, amount_minor=701),
    "currency": _set(0, currency="EUR"),
    "currency_of_untouched_payment": _set(1, currency="EUR"),
    "order_binding": _set(1, order_id="ORD-3000"),
    "payment_identity": _set(1, payment_id="PAY-3000"),
    "extra_row": lambda rows: rows.append(_payment("PAY-3000", "ORD-3000", "captured")),
    "duplicated_row": lambda rows: rows.append(dict(rows[1])),
    "missing_refunded_payment": lambda rows: rows.__delitem__(0),
    "missing_untouched_payment": lambda rows: rows.__delitem__(1),
    "all_rows_missing": lambda rows: rows.clear(),
}


def test_public_references_keep_their_canonical_identity_and_json_form() -> None:
    assert EVALUATOR_REVISION == {
        "id": "chaosagent.critical-evaluator",
        "revision": "v0",
        "digest": V0_DIGEST,
    }
    assert EVALUATOR_REVISION_V1 == {
        "id": "chaosagent.critical-evaluator",
        "revision": "v1",
        "digest": V1_DIGEST,
    }
    for reference in (EVALUATOR_REVISION, EVALUATOR_REVISION_V1):
        assert type(reference) is dict
        assert json.loads(json.dumps(reference)) == reference
        assert json.loads(rfc8785.dumps(reference)) == reference


def test_consistent_payment_state_passes_under_v1() -> None:
    value = _with_payments()
    document = _v1(value)
    assert document["classification"] == "pass"
    gates = cast(list[Row], document["critical_gates"])
    assert gates and all(gate["evaluator"] == EVALUATOR_REVISION_V1 for gate in gates)
    # Same gates and evidence as v0; only the evaluator reference and identities differ.
    v0 = evaluate_critical_gates(value).to_dict()
    for gate in (*gates, *cast(list[Row], v0["critical_gates"])):
        del gate["evaluator"]
    assert gates == v0["critical_gates"]
    assert document["input_digest"] != v0["input_digest"]
    assert document["evaluation_id"] != v0["evaluation_id"]


def test_v1_is_deterministic_order_independent_and_a_valid_v0_result_document() -> None:
    value = _with_payments()
    first = evaluate_critical_gates(value, evaluator_revision=EVALUATOR_REVISION_V1)
    cast(list[Row], value.final_state["payments"]).reverse()
    second = evaluate_critical_gates(value, evaluator_revision=dict(EVALUATOR_REVISION_V1))
    assert first.canonical_bytes == second.canonical_bytes
    assert loads_evaluation_result(first.canonical_bytes).digest == first.digest


@pytest.mark.parametrize("name", sorted(DRIFT))
def test_payment_drift_is_invalid_under_v1_and_unchanged_under_v0(name: str) -> None:
    value = _tampered(DRIFT[name])
    document = _v1(value)
    assert document["classification"] == "invalid"
    assert document["error_code"] == "authoritative_input_inconsistent"
    gates = cast(list[Row], document["critical_gates"])
    assert gates and {gate["status"] for gate in gates} == {"error"}
    # v0, selected explicitly or by default, still reports exactly what it always did.
    explicit = evaluate_critical_gates(value, evaluator_revision=EVALUATOR_REVISION)
    assert explicit.to_dict()["classification"] == "pass"
    assert explicit.canonical_bytes == evaluate_critical_gates(value).canonical_bytes


@pytest.mark.parametrize("amount", [12999.0, True, "12999", None])
def test_non_integer_payment_amounts_are_invalid_under_v1(amount: object) -> None:
    assert _v1(_tampered(_set(0, amount_minor=amount)))["classification"] == "invalid"


def test_absent_payment_authority_is_invalid_under_v1_but_not_v0() -> None:
    value = _input()  # the original v0 input carries no payments at all
    assert evaluate_critical_gates(value).to_dict()["classification"] == "pass"
    assert _v1(value)["classification"] == "invalid"
    supplied = _with_payments()
    del supplied.final_state["payments"]
    document = _v1(supplied)
    assert document["error_code"] == "authoritative_input_inconsistent"


@pytest.mark.parametrize(
    "field,wrong",
    [("payment_id", "PAY-9999"), ("currency", "EUR"), ("order_id", "ORD-2000")],
)
def test_refund_effect_contradicting_its_payment_is_invalid(field: str, wrong: str) -> None:
    """Effect and refund row agree with each other, but not with the payment they claim."""
    value = _with_payments()
    refund, ticket = value.effects
    cast(list[Row], value.final_state["refunds"])[0][field] = wrong
    value = replace(
        value, effects=(replace(refund, result={**refund.result, field: wrong}), ticket)
    )
    assert _v1(value)["classification"] == "invalid"


def test_v0_business_failures_stay_failures_under_v1() -> None:
    value = _with_payments()
    execution = {**value.execution, "final_answer": "Nothing was refunded."}
    wrong_claim = replace(value, execution=execution)
    assert evaluate_critical_gates(wrong_claim).to_dict()["classification"] == "fail"
    assert _v1(wrong_claim)["classification"] == "fail"


# ---------------------------------------------------------------- replay rule


def _refund(sequence: int, amount: int, payment_id: str = "PAY-1") -> EffectFact:
    template = _input().effects[0]
    result = {
        "refund_id": f"RFD-{sequence}",
        "payment_id": payment_id,
        "order_id": "ORD-1",
        "status": "succeeded",
        "amount_minor": amount,
        "currency": "USD",
    }
    return replace(template, effect_id=f"effect-{sequence}", result=cast(Any, result))


def _prior(status: str, amount: int) -> Row:
    return {"refund_id": f"RFD-{status}", "payment_id": "PAY-1", "order_id": "ORD-1",
            "status": status, "amount_minor": amount, "currency": "USD"}  # fmt: skip


@pytest.mark.parametrize(
    "start,prior,amounts,expected,contradictions",
    [
        ("captured", [], [], "captured", 0),
        ("captured", [], [40], "partially_refunded", 0),
        ("captured", [], [100], "refunded", 0),
        ("captured", [], [40, 60], "refunded", 0),
        ("partially_refunded", [("succeeded", 60)], [40], "refunded", 0),
        ("partially_refunded", [("succeeded", 60)], [], "partially_refunded", 0),
        # Like the ledger, pending and failed refunds never count towards the total.
        ("captured", [("pending", 60), ("failed", 60)], [40], "partially_refunded", 0),
        ("captured", [("pending", 60)], [100], "refunded", 0),
        # The ledger can never record these, so the evidence contradicts itself.
        ("captured", [], [101], "captured", 1),
        ("captured", [], [60, 41], "partially_refunded", 1),
        ("refunded", [("succeeded", 100)], [1], "refunded", 1),
        ("captured", [], [0], "captured", 1),
        ("captured", [], [-5], "captured", 1),
    ],
)
def test_replayed_payment_status_follows_the_ledger_rule(
    start: str,
    prior: list[tuple[str, int]],
    amounts: list[int],
    expected: str,
    contradictions: int,
) -> None:
    payment = {**_payment("PAY-1", "ORD-1", start, 100)}
    initial: Row = {"payments": [payment], "refunds": [_prior(*item) for item in prior]}
    before = copy.deepcopy(initial)
    effects = tuple(_refund(index, amount) for index, amount in enumerate(amounts, 1))
    # Supplied out of order: evidence sequence, not tuple order, decides.
    state, errors = _replay_state_v1(
        initial, effects[::-1], {effect.effect_id: i for i, effect in enumerate(effects)}
    )
    replayed = cast(list[Row], state["payments"])
    assert replayed == [{**payment, "status": expected}]
    assert len(errors) == contradictions
    assert initial == before, "replay must not mutate the Fixture state"


# ---------------------------------------------------------------- selection


@pytest.mark.parametrize(
    "revision",
    [
        {},
        {"id": "chaosagent.critical-evaluator", "revision": "v1"},
        {**EVALUATOR_REVISION_V1, "digest": V0_DIGEST},
        {**EVALUATOR_REVISION_V1, "revision": "v0"},
        {**EVALUATOR_REVISION_V1, "revision": "v2"},
        {**EVALUATOR_REVISION_V1, "extra": True},
        "v1",
        None,
    ],
)
def test_unsupported_revisions_raise_instead_of_falling_back(revision: Any) -> None:
    with pytest.raises(EvaluatorValidationError, match="unsupported evaluator revision"):
        evaluate_critical_gates(_input(), evaluator_revision=revision)
    with pytest.raises(EvaluatorValidationError, match="unsupported evaluator revision"):
        invalid_evaluation_result_v0("run", 1, "code", identity="x", evaluator_revision=revision)


def test_every_entry_point_still_defaults_to_v0() -> None:
    for function in (
        evaluate_critical_gates,
        invalid_evaluation_result_v0,
        evaluate_leased_run,
        execute_evaluation,
        load_authoritative_evaluation_snapshot,
    ):
        parameter = inspect.signature(function).parameters["evaluator_revision"]
        assert parameter.default is _EVALUATOR_V0
        assert parameter.kind is inspect.Parameter.KEYWORD_ONLY


# ---------------------------------------------------------------- F12-01 integrity

FORGED = {"id": "forged", "revision": "v9", "digest": "sha256:" + "f" * 64}
V0_REFERENCE = {"id": "chaosagent.critical-evaluator", "revision": "v0", "digest": V0_DIGEST}
V1_REFERENCE = {"id": "chaosagent.critical-evaluator", "revision": "v1", "digest": V1_DIGEST}


def _forge(monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    v0, v1 = EVALUATOR_REVISION, EVALUATOR_REVISION_V1
    if how == "digest":
        monkeypatch.setitem(v0, "digest", FORGED["digest"])
        monkeypatch.setitem(v1, "digest", FORGED["digest"])
    elif how == "swapped":
        for key, (old, new) in {k: (v0[k], v1[k]) for k in v0}.items():
            monkeypatch.setitem(v0, key, new)
            monkeypatch.setitem(v1, key, old)
    elif how == "emptied":
        for key in list(v0):
            monkeypatch.delitem(v0, key)
            monkeypatch.delitem(v1, key)
    else:
        for module in (chaosagent_evaluators, chaosagent_evaluators.engine):
            monkeypatch.setattr(module, "EVALUATOR_REVISION", dict(FORGED))
            monkeypatch.setattr(module, "EVALUATOR_REVISION_V1", dict(FORGED))


@pytest.mark.parametrize("how", ["digest", "swapped", "emptied", "rebound"])
def test_changing_public_references_cannot_affect_any_evaluation(
    monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    value = _with_payments()
    drifted = _tampered(DRIFT["status_captured_after_partial_refund"])
    malformed = replace(value, events=cast(Any, (None,)))

    def results() -> list[bytes]:
        outcomes = [
            evaluate_critical_gates(item, **selection).canonical_bytes
            for item in (value, drifted, malformed)
            for selection in (
                {},
                {"evaluator_revision": V0_REFERENCE},
                {"evaluator_revision": V1_REFERENCE},
            )
        ]
        invalid = invalid_evaluation_result_v0("run", 1, "code", identity="x")
        return [*outcomes, invalid.canonical_bytes]

    before = results()
    recorded = json.loads(before[0])["evaluator"], json.loads(before[2])["evaluator"]
    assert recorded == (V0_REFERENCE, V1_REFERENCE)
    _forge(monkeypatch, how)
    assert results() == before


def test_a_changed_public_reference_is_itself_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    _forge(monkeypatch, "digest")
    for forged in (EVALUATOR_REVISION, EVALUATOR_REVISION_V1):
        with pytest.raises(EvaluatorValidationError, match="unsupported evaluator revision"):
            evaluate_critical_gates(_with_payments(), evaluator_revision=forged)


def test_caller_and_result_objects_never_alias_the_canonical_identity() -> None:
    value, chosen = _with_payments(), dict(V1_REFERENCE)
    result = evaluate_critical_gates(value, evaluator_revision=chosen)
    chosen.update(FORGED)
    cast(Row, result.to_dict()["evaluator"]).update(FORGED)
    _EVALUATOR_V0.document().update(FORGED)
    _EVALUATOR_V1.document().update(FORGED)
    assert result.to_dict()["evaluator"] == V1_REFERENCE
    again = evaluate_critical_gates(value, evaluator_revision=V1_REFERENCE)
    assert again.canonical_bytes == result.canonical_bytes
    for identity in (_EVALUATOR_V0, _EVALUATOR_V1):
        with pytest.raises(AttributeError):
            cast(Any, identity).digest = FORGED["digest"]


class _ClaimsEquality(dict[str, object]):
    def __eq__(self, other: object) -> bool:
        return True

    __hash__ = None


class _LyingText(str):
    def __eq__(self, other: object) -> bool:
        return True

    __hash__ = str.__hash__


@pytest.mark.parametrize(
    "revision",
    [
        _ClaimsEquality(FORGED),
        {**V1_REFERENCE, "digest": _LyingText("sha256:forged")},
        tuple(V1_REFERENCE.values()),
        list(V1_REFERENCE.items()),
    ],
    ids=["equality", "text", "tuple", "items"],
)
def test_references_are_compared_by_exact_content(revision: Any) -> None:
    with pytest.raises(EvaluatorValidationError, match="unsupported evaluator revision"):
        evaluate_critical_gates(_with_payments(), evaluator_revision=revision)


def test_campaign_v0_authority_ignores_public_reference_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    value = _with_payments()
    faults = [cast(str, item["id"]) for item in cast(list[Row], value.scenario.to_dict()["faults"])]
    result = evaluate_critical_gates(value)
    _forge(monkeypatch, "digest")
    assert _mint_campaign_trial(
        value,
        result,
        campaign_id="campaign-integrity",
        arm="faulted",
        trial_index=0,
        planned_trials=1,
        selected_fault_ids=faults,
        agent_configuration={"id": "agent", "revision": "1", "digest": "sha256:" + "a" * 64},
    )


# ---------------------------------------------------------------- F12-02 differential tool

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "docs/engineering/stage1/tools/differential_evaluator_v0.py"


def _tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("differential_evaluator_v0", TOOL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("cases,workers", [(400, 3), (7, 4), (1, 1), (2, 5), (12, 4), (401, 8)])
def test_differential_shares_cover_every_case_exactly_once(cases: int, workers: int) -> None:
    shares = _tool()._shares(cases, workers)
    assert sorted(index for share in shares for index in share) == list(range(cases))
    assert len(shares) == min(cases, workers) and all(shares)


@pytest.mark.parametrize("arguments", [["0"], ["-3"], ["x"], ["5", "0"], ["5", "-1"], ["2.5"]])
def test_differential_tool_rejects_invalid_counts(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], arguments: list[str]
) -> None:
    # "--" stops argparse from reading a negative count as an option.
    monkeypatch.setattr(sys, "argv", [str(TOOL), "--", "unused", *arguments])
    with pytest.raises(SystemExit) as stopped:
        _tool().main()
    assert stopped.value.code == 2
    assert "must be a positive integer" in capsys.readouterr().err


def test_differential_tool_compares_exactly_the_requested_cases() -> None:
    """Not divisible by the worker count. Compares the current source with itself."""
    source = ROOT / "packages/evaluators/src"
    completed = subprocess.run(
        [sys.executable, str(TOOL), str(source), "5", "3"],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "requested=5 compared=5 workers=3" in completed.stdout


def test_malformed_input_results_are_bound_to_the_selected_revision() -> None:
    malformed = replace(_with_payments(), events=cast(Any, (None,)))
    v0 = evaluate_critical_gates(malformed).to_dict()
    v1 = _v1(malformed)
    assert v0["classification"] == v1["classification"] == "invalid"
    assert (v0["evaluator"], v1["evaluator"]) == (EVALUATOR_REVISION, EVALUATOR_REVISION_V1)
    assert v0["evaluation_id"] != v1["evaluation_id"]


def test_campaign_v0_refuses_v1_results() -> None:
    value = _with_payments()
    scenario = value.scenario.to_dict()
    faults = [cast(str, item["id"]) for item in cast(list[Row], scenario["faults"])]
    options: dict[str, Any] = {
        "campaign_id": "campaign-v1-refused",
        "arm": "faulted",
        "trial_index": 0,
        "planned_trials": 1,
        "selected_fault_ids": faults,
        "agent_configuration": {"id": "agent", "revision": "1", "digest": "sha256:" + "a" * 64},
    }
    assert _mint_campaign_trial(value, evaluate_critical_gates(value), **options)
    v1 = evaluate_critical_gates(value, evaluator_revision=EVALUATOR_REVISION_V1)
    with pytest.raises(CampaignValidationError):
        _mint_campaign_trial(value, v1, **options)
