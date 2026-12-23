# S1.12 R1 remediation report

Date: 2026-12-23. For focused Codex re-review of F12-01, F12-02 and F12-03.

Branch `feature/s1-12-evaluator-payment-check`, based on
`fa29dc34816385ea7c8d7254aa306b4bcbf06688`. All work is uncommitted; nothing was
pushed, merged or published.

## 1. Findings

### F12-01 — revision integrity: fixed

**Cause.** The exported `EVALUATOR_REVISION` and `EVALUATOR_REVISION_V1`
dictionaries were also the internal defaults, selection keys and recorded
provenance. Changing one from outside altered the recorded evaluator and made
the genuine reference unsupported. This affected v0 as well as v1.

**Fix.**

- Two private immutable identities (`_EvaluatorIdentity`, a named tuple) are the
  only authority. The revision-to-semantics table, defaults, evaluation IDs,
  input digests, recorded events, telemetry and campaign v0 checks all use them.
- The public references are still plain dictionaries with the same content and
  JSON form, but they are copies the evaluator never reads.
- Every document gets a newly built reference, so results never share one with a
  caller.
- A supplied reference is read once into exact strings, compared, and then
  dropped. Objects with a permissive `__eq__` no longer match.

**Behaviour to know about.** A public reference that has been changed is
rejected if passed in, because its content is then unsupported. Defaults and
genuine references keep working.

### F12-02 — differential tool: fixed

- Each case has a global index and workers take strided slices, so remainders
  are covered and case N is the same input for any worker count.
- Case and worker counts must be positive integers; anything else exits with
  code 2.
- The run fails unless the compared cases are exactly the requested ones. It
  prints both counts.

### F12-03 — currency documentation: fixed

`DETERMINISTIC_EVALUATORS_V0.md` and `S1_12_EVALUATOR_PAYMENT_CHECK.md` now
separate the two cases. v0 never checks payment rows directly. In PostgreSQL it
notices currency drift on a payment with a refund, because the refund's currency
is derived from that payment row. Other payment drift still passes under v0.

## 2. Changes in R1

| File                                                                                                         | Change                                                                |
| ------------------------------------------------------------------------------------------------------------ | --------------------------------------------------------------------- |
| `packages/evaluators/src/chaosagent_evaluators/engine.py`                                                    | private identities, exact reference reading, copied public references |
| `packages/evaluators/src/chaosagent_evaluators/service.py`                                                   | uses the private identities                                           |
| `packages/evaluators/src/chaosagent_evaluators/campaigns.py`                                                 | two v0 comparisons use the private identity (one import, two lines)   |
| `docs/engineering/stage1/tools/differential_evaluator_v0.py`                                                 | F12-02                                                                |
| `tests/python/test_evaluator_v1.py`, `tests/python/test_evaluator_v1_postgres.py`                            | 26 more tests                                                         |
| `docs/evaluation/DETERMINISTIC_EVALUATORS_V0.md`, `docs/engineering/stage1/S1_12_EVALUATOR_PAYMENT_CHECK.md` | F12-03                                                                |
| `docs/engineering/stage1/S1_12_IMPLEMENTATION_REPORT.md`, this report                                        | corrections; new                                                      |

`_replay_state_v1`, `_relevant_state_v1` and `_minor_units` are identical to the
reviewed version. Of the v0 functions, only `_gate` changed: it no longer stamps
the public reference, because its caller stamps the selected identity.
Benchmarks, manifests, schemas, golden fixtures, the strict xfail test, existing
evaluator tests, control plane, exports, persistence and dependencies are
unchanged.

## 3. Validation

| Check                                            | Result                                                                                                                                          |
| ------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------- |
| Integrity tests on pre-R1 code                   | 12 of 15 fail; all 15 pass now                                                                                                                  |
| Full Python suite, PostgreSQL 14.24, four shards | **1392 passed, 1 xfailed, 4 skipped, 0 failed**                                                                                                 |
| Unsupported references, PostgreSQL               | every row of every Run-scoped table unchanged, including after a committed caller transaction; the same lease then completes a valid evaluation |
| Recorded provenance, PostgreSQL                  | events and reloaded results keep the canonical v0 and v1 identities while the public references are altered                                     |
| v0 differential against `fa29dc3`                | 400 of 400 cases with 3 workers and 401 of 401 with 4: 0 mismatches                                                                             |
| Golden compatibility                             | golden tests pass; S1.0 goldens on the pre-S1 tree: 45 passed                                                                                   |
| Canonical identities                             | v0 `ba04d8b9…` and v1 `e38524ae…` unchanged                                                                                                     |
| Ruff, Ruff format, mypy (102 files), Prettier    | clean, repository-wide                                                                                                                          |
| ESLint, tsc, Vitest                              | clean for all repository-owned files; 38 tests passed                                                                                           |

The 4 skips are Windows-only symlink cases. The xfail is the preserved payment
regression.

The initial ESLint run excluded local directories outside the source tree.
Independent reacceptance ran the full lint command on a clean source export.

## 4. Limitations

- **Scope of the guarantee.** Public references can no longer affect evaluation.
  Trusted in-process code that deliberately rewrites private names can still do
  so; Python cannot prevent that.
- **PostgreSQL 17.11** was not tested locally; CI covers it after a push.
- **Benchmark publication remains blocked** until a new manifest version names
  v1.
- v1-evaluated Runs still have no v0 consumer path (exports and campaigns refuse
  them; the control-plane report returns its generic internal error).
