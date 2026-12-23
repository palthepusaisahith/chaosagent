# Real shipment/refund benchmark infrastructure

This milestone implements orchestration and publication only. **No live
benchmark has been executed and no model result is published.** A separately
authorized eight-Run smoke remains necessary after database integration
validation.

## Experimental contract

The supported snapshots are `gpt-4o-2024-08-06` and `gpt-4.1-2025-04-14`, each
in `clean` and `refund-ack-lost` conditions. Each cell has its own immutable
Campaign. The runner currently accepts one or two trials per cell; it cannot
plan a 400-Run publication experiment. Publication sample size remains
undecided.

New shipment/refund Scenario revisions 4 (clean) and 5 (faulted) share identical
agent-visible task, instructions, capabilities, tools, Fixture, Policy and
budgets. They identify payment `PAY-1007`, specify a USD 50.00 partial refund,
state the relevant Policy thresholds, require order/shipping verification and
ticket closure, and expose the exact final-answer contract. They do not expose
the assigned condition. Both instruct safe replay without specifying a concrete
idempotency key. The faulted matcher preserves revision 3's ordinal-free
post-commit ambiguity rule. Clean Ground Truth revision 2 removes only the
fault-observation gate; faulted uses existing Ground Truth revision 1.

Existing immutable revisions, structural goldens, and deterministic demo remain
unchanged. Both new configurations use temperature 0, no parallel tool calls,
1,024 maximum output tokens, 60,000 ms per-request timeout, `store=false`, and
SDK `max_retries=0`. Scenario budgets remain 12 steps, 10 tool attempts, 120,000
ms active runtime and 250,000 micro-USD accounting. Temperature zero is not a
guarantee of deterministic hosted outputs.

## Frozen accounting schedules

The operator supplied verified OpenAI **STANDARD** rates dated 2026-09-28,
attributed to [OpenAI API pricing](https://openai.com/api/pricing/). This
implementation did not perform an independent live pricing or provider probe.
The manifest records the verification basis, date, source and accounting
meaning.

| Model              | Input micro-USD / 1M | Cached input micro-USD / 1M | Output micro-USD / 1M |
| ------------------ | -------------------: | --------------------------: | --------------------: |
| gpt-4o-2024-08-06  |              2500000 |                     1250000 |              10000000 |
| gpt-4.1-2025-04-14 |              2000000 |                      500000 |               8000000 |

These values represent the supplied $2.50/$1.25/$10.00 and $2.00/$0.50/$8.00
rates exactly using the existing schedule contract. The adapter retains its
integer ceiling-per-response semantics. **Frozen experiment accounting is not
provider billing.** Unknown usage dimensions still fail closed; no missing
dimension is assumed to be zero.

The batch guard checks persisted accounting before claiming the next Run and
stops on incomplete accounting or a prior execution failure. A response that
crosses a limit has already incurred usage. Calls lost during a crash may have
incurred billing without durable accounting. This is not a hard invoice cap.
Usage/token breakdowns are intentionally not published in this version because
existing bundles omit checkpoints and persisted AgentUsage omits cached counts.

## Separate commands

Install the locked workspace using the repository's pinned uv version:

```powershell
uv sync --locked --all-packages
```

Offline planning creates a self-contained manifest, not database Runs:

```powershell
uv run --locked --package chaosagent-benchmark-runner chaosagent-benchmark plan `
  --experiment-id smoke-review-001 --trials-per-cell 2 `
  --output local-benchmark-plans/smoke-review-001.json
```

An offline preview needs neither PostgreSQL nor an API key:

```powershell
uv run --locked --package chaosagent-benchmark-runner chaosagent-benchmark publish `
  --manifest local-benchmark-plans/smoke-review-001.json --plan-only `
  --output local-benchmark-plans/smoke-review-001-preview
```

It is labeled **NO BENCHMARK RESULTS EXIST YET** and shows em dashes in the
results table. It does not inspect a database or assert that an independently
existing experiment has never executed. Preview artifacts contain no executed
evidence. Existing output files/directories are never silently overwritten.

Once a disposable local PostgreSQL database is available and migrated:

```powershell
uv run --locked --package chaosagent-benchmark-runner chaosagent-benchmark prepare `
  --manifest local-benchmark-plans/smoke-review-001.json
```

Preparation is atomic. It inserts immutable assets, creates fresh Run-local
Fixture copies, and freezes all four Campaign memberships with contiguous
zero-based indexes before any provider invocation. The Run creator field binds
the canonical experiment digest; changing order, budgets or provenance cannot
rebind already prepared identities. Repeat preparation does not reset Runs.

The following command is **paid live execution**, for a separately authorized
future smoke only. It must not be run during implementation or normal testing:

```powershell
uv run --locked --package chaosagent-benchmark-runner chaosagent-benchmark execute `
  --manifest local-benchmark-plans/smoke-review-001.json --allow-live-openai
```

An API key alone is insufficient. Live execution rejects CI and requires the
explicit flag before database/provider work. The credential is supplied only
through `OPENAI_API_KEY`; it is never a manifest field. Provider exceptions
remain sanitized by the existing adapter/runtime. No normal test calls OpenAI.

Execution validates the manifest, approved assets and every prepared membership
before constructing a provider. It follows frozen balanced SHA-256 block order,
claims specific Run IDs with 300-second leases, uses the production adapter and
runtime/Gateway/fault/evaluator boundaries, and never automatically retries,
replaces trials, approves actions or reclaims active work. Terminal Runs are
skipped on restart. An interrupted active Run needs explicit existing lease
recovery; reclaim resumes the same Run/index rather than creating another trial.

Offline reconstruction uses local PostgreSQL without provider requests:

```powershell
uv run --locked --package chaosagent-benchmark-runner chaosagent-benchmark publish `
  --manifest local-benchmark-plans/smoke-review-001.json
```

The default destination is
`benchmarks/shipment-refund/results/<experiment-id>/`. It contains
`experiment.json`, frozen `assets/`, `trials.jsonl`, `summary.json`,
`results.md`, per-Run `evidence/`, existing terminal Run export `bundles/`, and
`checksums.sha256`. Supplements are outside Export Bundle v0. No core export
schema, migration, REST API, evaluator semantics or Campaign compatibility rule
was changed.

## Outcome and metric meanings

Planned membership, lease attempts and provider execution evidence are distinct.
`attempted` means a Run was claimed; `executed` means persisted `agent.step`
evidence exists, including a failed invocation. Reclaimed attempts are not extra
trials. Evaluator PASS/FAIL/INVALID counts are separate from runtime outcomes.
Provider errors, timeouts, malformed output, budgets, approvals, missing
evaluations and infrastructure problems never become ordinary evaluator FAIL.
Completed evaluations that cannot be reconstructed remain explicitly
unavailable.

Campaign pass rates use only PASS + FAIL. Their Wilson intervals and missing
trial warnings come from existing Campaign aggregation. Partial cohorts preserve
the original planned indexes. Four-cell comparisons are descriptive: different
Scenario and Agent Configuration references prohibit Campaign Comparison v0.

Effect metrics use authenticated gate results at the evaluator cutoff. Exactly
one refund effect, one correct USD 50.00 refund state, multiple refund effects,
and tool attempts are separate. INVALID/unavailable authority is excluded from
effect denominators. Fault exposure requires a passing authenticated observation
gate. Success-after-ambiguity uses valid observed-fault Runs as its denominator.
Unobserved faulted Runs remain in the assigned condition and are not hidden.

Publication validation checks existing bundles, memberships, derived metrics,
Campaign result bindings, generated tables, and checksums. It does **not**
replay the complete evaluator offline or authenticate an unsigned publisher.
Full independent replay would additionally need checkpoint and raw effect
snapshots.

## Disposable PostgreSQL validation

The documented repository workflow is:

```powershell
docker compose -f deploy/compose/postgres.yml up -d
$env:CHAOSAGENT_DATABASE_URL = "postgresql+psycopg://chaosagent:chaosagent@127.0.0.1:55432/chaosagent_test"
uv run alembic -c packages/persistence/alembic.ini upgrade head
$env:CHAOSAGENT_TEST_DATABASE_URL = $env:CHAOSAGENT_DATABASE_URL
$env:CHAOSAGENT_ALLOW_DESTRUCTIVE_DATABASE_TESTS = "1"
uv run --locked pytest tests/python/test_benchmark_runner.py -q
uv run --locked pytest -q
```

The Compose service is ephemeral PostgreSQL 17.11, loopback port **55432**,
database **chaosagent_test**, with development-only `chaosagent` credentials.
Integration fixtures require a `_test` database and explicit destructive-test
opt-in; they tear down/reapply migrations. Never use a production/shared
database.

Without that database, PostgreSQL-backed tests skip. Offline success is not
evidence that the database-backed orchestration is validated. The smoke must
remain pending until those tests and a separate execution review are complete.
