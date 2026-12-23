# S1.12 implementation report — critical evaluator v1

Date: 2026-12-23. For independent Codex acceptance.

> Codex returned NO-GO on this version (F12-01).
> `S1_12_R1_REMEDIATION_REPORT.md` has the fixes and the current validation
> results. The test counts below are from before R1.

- Baseline: `fa29dc34816385ea7c8d7254aa306b4bcbf06688` (`main` = `origin/main`).
- Branch: `feature/s1-12-evaluator-payment-check`, created from that commit. The
  work is **uncommitted** in the working tree; nothing was pushed, merged or
  released.
- No accepted v0 contract had to change. Evaluation Result v0 already carries
  the evaluator as an `{id, revision, digest}` reference, so v1 results are
  valid v0-schema documents.

## 1. What changed

| File                                                                                                         | Change                                                                                                                        |
| ------------------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------- |
| `packages/evaluators/src/chaosagent_evaluators/engine.py`                                                    | `EVALUATOR_REVISION_V1`; v1 payment replay and projection; exact-reference selection                                          |
| `packages/evaluators/src/chaosagent_evaluators/service.py`                                                   | keyword-only `evaluator_revision` on `execute_evaluation`, `evaluate_leased_run` and `load_authoritative_evaluation_snapshot` |
| `packages/evaluators/src/chaosagent_evaluators/__init__.py`                                                  | exports `EVALUATOR_REVISION_V1`                                                                                               |
| `tests/python/test_evaluator_v1.py`                                                                          | 50 offline tests (new)                                                                                                        |
| `tests/python/test_evaluator_v1_postgres.py`                                                                 | 9 PostgreSQL tests (new)                                                                                                      |
| `docs/engineering/stage1/tools/differential_evaluator_v0.py`                                                 | v0 baseline comparison tool (new)                                                                                             |
| `docs/evaluation/DETERMINISTIC_EVALUATORS_V0.md`, `docs/engineering/stage1/S1_12_EVALUATOR_PAYMENT_CHECK.md` | v1 section; status line                                                                                                       |

Not changed: benchmark manifest v0, the runner, the strict xfail test, existing
evaluator tests, schemas, golden fixtures, benchmarks, campaigns, exports,
control plane, dependencies.

## 2. Behaviour

**Revision.** `chaosagent.critical-evaluator` / `v1` /
`sha256:e38524ae35f4f7bbd9fb4bd3af4f0e4253ca538f6a119226a35091debff37590`.

**Replay.** Starts from the Fixture's payments and applies `refund.created`
effects in evidence order with the ledger's rule (`repository.py`, refund
application): only `succeeded` refunds count; the status becomes `refunded` at
the full amount, otherwise `partially_refunded`. Payments without a refund
effect keep their Fixture status.

**Cross-check.** Payment ID, order, status, currency and amount of every row
must equal the Run-local row. Drift, missing, extra or duplicated rows are
`invalid` with `authoritative_input_inconsistent`. So is a refund effect that
contradicts its payment (unknown payment, wrong order or currency, not
refundable, or exceeding the amount). Non-integer amounts are `invalid` as
malformed input.

**Selection.** v0 stays the default everywhere. v1 needs its exact reference; a
wrong digest, partial reference or unknown revision raises before the Run is
touched, and never falls back.

## 3. Evidence

| Acceptance criterion                                                     | Result                                                                                                                                                                                                                    |
| ------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| v1 INVALID for status, amount and currency drift, extra row, missing row | 14 offline drift cases; status, amount, currency and extra row also through PostgreSQL                                                                                                                                    |
| v1 PASS for consistent state                                             | Offline and PostgreSQL; same gates and evidence as v0                                                                                                                                                                     |
| Same inputs under v0 unchanged                                           | All 14 drift cases still PASS, selected explicitly and by default                                                                                                                                                         |
| Ledger parity                                                            | Real ledger refunds 5000 + 5000 + 2999 = 12999: v1 reports `fail` (duplicate refunds), not `invalid`                                                                                                                      |
| v0 results unchanged                                                     | 399 mutated inputs (400 requested; the tool dropped the remainder, fixed in R1) (186 pass, 9 fail, 204 invalid): byte-identical to the baseline evaluator, 0 mismatches. Existing evaluator tests and pre-S1 goldens pass |
| Strict xfail unchanged                                                   | File untouched; still reported XFAIL                                                                                                                                                                                      |
| Revisions never mix                                                      | Loading with the wrong revision, export bundle v0 and campaign v0 all reject v1                                                                                                                                           |

Full Python suite on PostgreSQL 14.24, run as four shards on separate databases:
**1366 passed, 1 xfailed, 4 skipped, 0 failed** (previously 1307 passed; 59
new). The skips are the Windows-only symlink cases.

Ruff, Ruff format, strict mypy (102 files), Prettier, ESLint on `apps` and
`packages/shared`, and tsc are clean; Vitest 38 passed. The initial ESLint run
covered only the paths listed above.

## 4. Points for the reviewer

1. **v0 already notices currency drift on a refunded payment in PostgreSQL.**
   The service derives each refund's currency from its payment row, so that one
   case is INVALID under v0 too. The design document's "payment drift → PASS"
   holds for v0 at the engine boundary, and in PostgreSQL for status, amount and
   extra rows.
2. **A missing row is only tested offline.** The flagship Fixture has one
   payment, and its refund's foreign key stops it from being deleted.
3. **`_evaluate_critical_gates` is shared, not copied.** Its v0 path was edited
   to take the selected revision. The v0 replay, projection, authority, fault
   and gate-evaluation functions are untouched; the differential check covers
   the rest.
4. **v1 evaluation IDs include the evaluator digest**, because some
   malformed-input digests are the same for both revisions. v0 IDs are
   unchanged.
5. **v1-evaluated Runs have no v0 consumer path.** Export and campaigns refuse
   them, and the control-plane report endpoint returns its generic internal
   error. Nothing in the product produces such Runs yet.

## 5. Still open

- **Benchmark publication remains blocked.** Manifest v0 evaluates with v0.
  Lifting the blocker needs a new manifest version that names v1, plus
  independent review.
- **PostgreSQL 17.11** was not tested locally; CI covers it once the branch is
  pushed.

## 6. Reproduce

```bash
pytest tests/python/test_evaluator_v1.py
pytest tests/python/test_evaluator_v1_postgres.py   # needs a disposable *_test database
git archive fa29dc34816385ea7c8d7254aa306b4bcbf06688 packages/evaluators | tar -x -C <dir>
python docs/engineering/stage1/tools/differential_evaluator_v0.py <dir>/packages/evaluators/src
```
