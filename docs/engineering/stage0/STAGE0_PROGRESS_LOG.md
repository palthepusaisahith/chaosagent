# Stage 0 validation record

The baseline includes the benchmark runner, synthetic shipment-refund fixtures,
offline provider tests and isolated database checks. No live model results are
included.

## 1. Scope

The benchmark uses frozen inputs and compares clean execution with a lost refund
acknowledgement. Tests use fake provider clients.

## 2. Validation

The Stage 0 suite on PostgreSQL 14.24 passed 948 tests. The payment-state
regression below was an expected failure. Four Windows symlink cases were
checked separately on Linux. PostgreSQL 17.11 remains a CI gate.

## 3. Database isolation

Use a disposable database ending in `_test` and explicitly opt in to destructive
tests. Never use a shared or production database.

## 4. Regression coverage

The test fixture restores the migration environment, keeps lease expiry
consistent with the heartbeat and checks the append-only trigger. Refund
projection drift and payment-state drift have separate regression tests.

## 5. Payment-state publication blocker (F01)

Critical Evaluator v0 checks refunds and support tickets but ignores payment
status drift. A partial refund followed by a contradictory payment status can
still evaluate as PASS. The strict expected failure preserves this case.
Benchmark publication remains blocked until a versioned manifest explicitly
selects a corrected evaluator and the new revision passes independent review.
See [the evaluator design](../stage1/S1_12_EVALUATOR_PAYMENT_CHECK.md).

## Teardown

Stop the disposable cluster with the same helper that started it, using its
`stop` command. The helpers have no destructive subcommand. Before manual
removal, verify the cluster has stopped and confirm its directory and ownership
marker. Preserve unrelated data.
