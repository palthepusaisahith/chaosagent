# S1.12 — Versioned evaluator correction: payment-state cross-check

Status: **implemented as an explicitly selected revision, pending independent
acceptance** (see `S1_12_IMPLEMENTATION_REPORT.md`). Evaluator v0, and
everything that uses it, still has the defect, which stays tracked as an
explicit regression:
`tests/python/test_benchmark_runner.py::test_reconstructable_invalid_is_preserved_and_excluded_from_rates`
is kept verbatim with `xfail(strict=True, raises=AssertionError)`.

## Defect (Stage 0 finding, independently confirmed)

Critical Evaluator v0 (`chaosagent.critical-evaluator`, revision `v0`) never
reads `company_payments`:

- `packages/evaluators/src/chaosagent_evaluators/service.py:95-104` places
  `payments` in the supplied final-state document, but
- `engine.py` `_relevant_state` (≈L411-429) projects only `refunds` and
  `support_tickets`, and `_replay_state` (≈L432-466) replays only
  `refund.created` and `support_ticket.updated`.

Consequence: any post-completion drift of payment status or amount evaluates
**PASS** (reproduced on all four benchmark cells for `refunded`→ and `captured`→
tampering), whereas tampering with `company_refunds` correctly yields INVALID
(`authoritative_input_inconsistent`).

**Currency qualification.** v0 never projects payment rows, so it cannot see
currency drift directly. It can see it indirectly: `_state_document` in
`service.py` derives each refund's currency from its payment row, so changing
the currency of a payment that has a refund makes the reconstructed refund
disagree with its effect, and v0 reports INVALID. Currency drift on a payment
without refunds, or supplied directly to the engine with an unchanged refund
row, still evaluates PASS under v0.

## Why it is a new evaluator revision, not a v0 fix

Adding payments to the cross-check changes classifications for existing evidence
(PASS → INVALID for tampered state), the evaluation input digest and the
Evaluation Result identity. Existing v0 results must remain reproducible, so v0
stays unchanged and a new revision is introduced. Callers select the revision
explicitly.

## Proposed design

1. **Revision:**
   `EVALUATOR_REVISION_V1 = {"id": "chaosagent.critical-evaluator", "revision": "v1", "digest": <code digest>}`;
   v0 constant and code path untouched.
2. **Projection:** `_relevant_state_v1` adds
   `payments: [{payment_id, order_id, status, amount_minor, currency}]`, sorted
   by `payment_id`.
3. **Replay:** `_replay_state_v1` starts from the Fixture's initial payments
   and, for each `refund.created` effect in evidence order, recomputes the
   payment status with the same rule as the effect ledger (`repository.py`
   ≈L1709): `refunded` when the succeeded refund total equals `amount_minor`,
   otherwise `partially_refunded`; `amount_minor`/`currency` never change; no
   payment rows may be created or removed.
4. **Classification:** a mismatch between supplied and replayed payments is
   **INVALID** (`authoritative_input_inconsistent`), exactly like the existing
   refund/ticket cross-check; no new FAIL gate, no Ground Truth schema change.
5. **Selection is always explicit.** The corrected revision is selected by name,
   e.g. `execute_evaluation(..., evaluator_revision=EVALUATOR_REVISION_V1)`.
   There is **no default switch**: every existing caller (control plane,
   flagship demo, benchmark manifest v0) keeps evaluating with v0 unless a new,
   versioned caller contract names v1. A benchmark manifest that adopts v1 must
   be a new manifest version that records the evaluator revision in its digest;
   publication rejects mixing revisions within one experiment.

## Acceptance criteria

- **v1 acceptance tests select v1 explicitly** (never through a default or
  environment variable) and assert INVALID (`authoritative_input_inconsistent`)
  for: payment status drift (`refunded`/`captured` after a partial refund),
  amount drift, currency drift, an extra payment row and a missing payment row;
  and PASS for consistent state.
- **The same inputs under explicitly selected v0 still evaluate as today**
  (payment drift → PASS, except the indirectly detected currency drift described
  above, which stays INVALID). v0 semantics are not altered.
- **The original strict expected-failure regression stays unchanged.**
  `test_reconstructable_invalid_is_preserved_and_excluded_from_rates` runs
  through benchmark manifest v0, which uses evaluator v0, so it remains
  `xfail(strict=True, raises=AssertionError)`. Its marker may only be removed by
  a change that makes manifest v0 itself evaluate with a corrected revision,
  which this design does not propose.
- **Benchmark publication blocker remains.** No benchmark result may be
  published while the only available manifest version evaluates with v0. Lifting
  the blocker requires a new manifest version that explicitly selects v1, plus
  independent review.
- Golden: every recorded v0 Evaluation Result digest (existing evaluator tests
  and the pre-S1 goldens) unchanged.

## Rollback

Remove the v1 selection; v0 remains the default and was never modified. v1
results already persisted stay valid, self-describing documents (revision is
part of the result identity).
