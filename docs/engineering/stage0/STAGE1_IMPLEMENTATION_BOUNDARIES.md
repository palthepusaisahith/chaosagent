# Stage 1 implementation boundaries (proposed, not authorized)

Status: proposal for review. Stage 1 implementation has **not** started. This
document revises the preliminary Stage 1 plan using two independent reviews
(2026-12-18) whose blocking findings were re-verified against the code.

Stage 1 goal: provider-neutral Agent Configuration and a Chat-Completions
adapter usable by free or low-cost hosts, with auditable provider exchanges,
without changing any v0 contract, digest, export format or evidence semantics.

## Invariants (must hold after every work item)

1. Zero diff to every committed `*-v0.schema.json`.
2. Canonical bytes and digests of every committed v0 document under
   `benchmarks/` are unchanged (golden test).
3. `providers-openai` produces byte-identical request JSON and identical
   `AgentOutput` for recorded responses (golden test), and keeps its v0 error
   classification. Reclassification applies only to new adapters/versions.
4. `chaosagent.run-event/v0` payloads, `_context_payload`,
   `_assistant_output_payload`, export manifest/bundle v0 bytes, and Campaign
   plan/statistics digests are unchanged for existing Runs.
5. The flagship demo (`chaosagent-demo`) and full PostgreSQL suite stay green.
6. No credentials in documents, evidence, exports, logs or tests. Endpoints are
   referenced by `endpoint_profile_id`; secrets are resolved from an environment
   variable _name_ held by the operator-side profile registry.

## Review findings that change the preliminary plan (verified)

| ID  | Finding                                                                                                                                                               | Evidence                                                                                    | Change                                                                                                                                                                                                                                                                                                                                                         |
| --- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| B1  | `input_digest` is not a replay key: it covers `run_id` and remaining wall time; the OpenAI prompt embeds `wall_ms=`.                                                  | `runtime.py:1394-1418`; `adapter.py:247-258`                                                | Add `request_digest` (JCS digest of the exact serialized provider request, stored as `input_artifact.digest`). Replay key = `(configuration_digest, adapter_id@version, request_digest)`. A v1 adapter that wants cross-Run replay must declare that it omits Run ID / wall time from the request.                                                             |
| B2  | Capturing raw response bodies on failure contradicts the sanitized `AgentProviderError` contract; error bodies are where keys/org IDs leak.                           | `runtime.py:88-89`; `adapter.py:129-139`                                                    | Failure path persists the request artifact plus a sanitized structured error record (HTTP status, allowlisted provider error type/code, retry-after bucket) — never a response body.                                                                                                                                                                           |
| B3  | The DB constraint name is convention-expanded to `ck_agent_configuration_revisions_document_projection`.                                                              | `models.py:24-40`                                                                           | Migration 0011 uses `op.drop_constraint("document_projection", …)`/`op.create_check_constraint` like 0007; no raw-SQL names. Update `models.py` in the same commit.                                                                                                                                                                                            |
| B4  | Shared `loads_agent_configuration` is used by runner, exports, control plane and repository; once it dispatches, a v1 document could reach the Responses adapter.     | `runner.py:63,269`; `manifest.py:189`; control-plane `service.py:217`; `repository.py:3408` | Adapter factory keyed on `adapter.id`; reject unknown adapters before any provider construction; v0 benchmark manifests accept only v0 configurations.                                                                                                                                                                                                         |
| P1  | Global content-addressed artifacts allow cross-Run content confirmation and block per-Run deletion.                                                                   | design                                                                                      | Artifacts keyed `(run_id, artifact_id)` with `digest` as a column.                                                                                                                                                                                                                                                                                             |
| P2  | Exchanges contain full instructions and synthetic PII from tool outputs.                                                                                              | `adapter.py:247+`                                                                           | Allowlist serializer; secret-pattern check fails closed (`exchange_redaction_failed`); exchanges excluded from exports unless explicitly requested, and only in bundle/manifest v1.                                                                                                                                                                            |
| A1  | Atomicity is achievable without holding locks across the provider call.                                                                                               | `runtime.py:487, 1576-1727, 2050-2128`                                                      | Serialize/digest outside the transaction; insert artifacts inside the existing step/terminate transaction before `append_event_allocated`. Cap ~256 KiB. A crash before commit loses the exchange and the provider is re-invoked (at-least-once, documented; not faked as evidence).                                                                           |
| F1  | Provider-protocol drift is classified as `failed/invalid_agent_output` (counts against the model); harness faults and `incomplete` responses become `provider_error`. | `adapter.py:161,185,193,208-220,337-346,400-450,458-517`                                    | New classes for new adapters only: `AgentProviderRateLimited` → `infra_error/provider_rate_limited`; `ProviderProtocolError` → `infra_error/provider_protocol_error`; optional `adapter_configuration_error`, `provider_output_truncated`; catch-all → `adapter_internal_error`. Reason codes are open `name` patterns — no event/report schema bump required. |

Additional pre-existing finding from Stage 0 (needs a decision before any
published benchmark): Critical Evaluator v0 never reads `company_payments`
(`engine.py` `_relevant_state`/`_replay_state` cover only refunds and support
tickets). Any post-completion payment status drift still evaluates PASS;
tampering with `company_refunds` correctly yields INVALID
(`authoritative_input_inconsistent`). Fixing this changes evaluator semantics
and the evaluation input digest, so it requires a new evaluator revision
(proposed item **S1.12**, independent of the provider work); it is not a Stage 0
change. Reproduction: `docs/engineering/stage0/STAGE0_PROGRESS_LOG.md` §5.

## Work items and dependency graph

```text
S1.0 golden baselines (tests only) ──┬─► S1.1 config v1 schema + canonicalize branch ─► S1.2 migration 0011 ─┐
                                     ├─► S1.4 helper extraction (providers-openai unchanged) ──────────────┐  │
S1.3 error taxonomy (runtime) ───────┴──────────────────────────────────────────────► S1.5 chat-completions ├─► S1.6 adapter factory
                                                                                         package + profiles │   (runner, control plane)
S1.7 artifacts migration 0012 + allowlist serializer ─► S1.8 runtime exchange capture (flag, default off) ─┤
S1.8 ─► S1.9 export bundle/manifest v1 (opt-in exchange role)                                             │
S1.8 + S1.1 ─► S1.10 ReplayAdapter (request_digest key, replay label)                                     │
S1.5 + S1.6 (+ S1.8 recommended) ─► S1.11 local smoke Run (requires separate operator approval) ◄──────────┘
S1.12 evaluator payment cross-check (new evaluator revision; independent track, required before publication)
```

S1.0–S1.6 deliver provider neutrality without evidence capture; S1.7–S1.10 can
follow as a second PR series. Each item is one reviewable change.

| Item  | Files (primary)                                                                                      | Notes                                                                                                                                                                                                                                                |
| ----- | ---------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| S1.0  | `tests/python/test_v0_golden_contracts.py` (new), recorded fixtures under `tests/python/fixtures/`   | Digests of all committed v0 configs/scenarios/ground truth; ≥20 recorded OpenAI contexts → request JSON + `AgentOutput`; one export bundle byte-identity fixture.                                                                                    |
| S1.1  | `packages/agent-configurations/.../schema/agent-configuration-v1.schema.json`, `configuration.py`    | Provider name pattern, adapter id `openai-chat-completions`, `endpoint_profile_id`, model string, compatibility profile, `zero_rate` pricing (experiment accounting, not billing), explicit missing-usage policy, `max_retries` const 0.             |
| S1.2  | `packages/persistence/migrations/versions/0011_agent_configuration_v1.py`, `models.py`               | Replace only the `schema_version = …v0` conjunct with an IN-list; downgrade refuses if any non-v0 row exists.                                                                                                                                        |
| S1.3  | `packages/agent-runtime/.../runtime.py`                                                              | New exception classes + mapping; existing mappings unchanged.                                                                                                                                                                                        |
| S1.4  | `packages/providers-openai/.../adapter.py`, new shared module                                        | Pure move guarded by S1.0 goldens.                                                                                                                                                                                                                   |
| S1.5  | `packages/providers-chat-completions/` (new), `pyproject.toml`, `uv.lock`                            | Uses pinned `openai` SDK (`base_url`); no new third-party dependency. Profile registry (ollama-local, groq, gemini-openai-compat; openrouter exploratory). Adapter reports document provider/model exactly; resolved names only in `resolved_model`. |
| S1.6  | `apps/benchmark-runner/.../runner.py`, `manifest.py`, control-plane service                          | Factory keyed on `adapter.id`; unknown adapters rejected pre-construction.                                                                                                                                                                           |
| S1.7  | `packages/persistence/migrations/versions/0012_run_artifacts.py`, `models.py`, `repository.py`       | `(run_id, artifact_id)` key, digest, media type, byte cap; immutable trigger like other evidence tables.                                                                                                                                             |
| S1.8  | `runtime.py`, adapter exchange capability                                                            | Success path first; failure path = request + sanitized error record. `capture_exchanges` default off until reviewed.                                                                                                                                 |
| S1.9  | `packages/exports/.../bundle.py`, `validator.py`, new manifest v1 schema                             | v0 stays default; v0 export of Runs with artifact refs is blocked or documented.                                                                                                                                                                     |
| S1.10 | `packages/agent-runtime` or new package                                                              | Replay label via `model.provider="replay"` (no payload schema change).                                                                                                                                                                               |
| S1.11 | none (operational)                                                                                   | Requires approval: no local model runtime is installed on this machine.                                                                                                                                                                              |
| S1.12 | `packages/evaluators/src/chaosagent_evaluators/engine.py`, new evaluator revision, Ground Truth gate | Payment-state cross-check (status/amount vs succeeded refunds). New evaluator revision; v0 unchanged. Independent of S1.0–S1.11; required before any published benchmark.                                                                            |

## Test matrix

| Item  | Offline unit                                                                                                                       | Golden/byte identity                                  | PostgreSQL integration                                                                     | Migration up/down                                        | Privacy/abuse                               | Failure classification      |
| ----- | ---------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------- | ------------------------------------------------------------------------------------------ | -------------------------------------------------------- | ------------------------------------------- | --------------------------- |
| S1.0  | ✓                                                                                                                                  | ✓ (defines baselines)                                 | export fixture                                                                             | –                                                        | –                                           | –                           |
| S1.1  | schema accept/reject matrix                                                                                                        | v0 digests unchanged                                  | config revision insert v0+v1                                                               | –                                                        | no URL/secret fields accepted               | –                           |
| S1.2  | –                                                                                                                                  | –                                                     | v0 and v1 rows accepted; unknown version rejected                                          | up from 0010, down blocked with v1 rows, down OK without | –                                           | –                           |
| S1.3  | mapping table test for every reason code                                                                                           | v0 adapter outcomes unchanged                         | runtime terminal states persisted                                                          | –                                                        | –                                           | ✓                           |
| S1.4  | ✓                                                                                                                                  | request JSON + `AgentOutput` identical (≥20 contexts) | –                                                                                          | –                                                        | –                                           | v0 classes unchanged        |
| S1.5  | recorded per-profile fixtures: text, tool call, parallel calls, malformed args, missing/variant usage, reasoning field, truncation | –                                                     | scripted-client v1 Run → `evaluation_ready`; kill/resume passes checkpoint re-verification | –                                                        | socket guard; key never in request/evidence | 429/protocol/content split  |
| S1.6  | unknown adapter rejected before construction                                                                                       | v0 manifest behaviour unchanged                       | four-cell fake execution with v1 config                                                    | –                                                        | per-profile opt-in flag                     | –                           |
| S1.7  | serializer allowlist                                                                                                               | –                                                     | atomic write with event; size cap; immutability                                            | up/down, down blocked if referenced                      | secret-pattern fail-closed                  | `exchange_redaction_failed` |
| S1.8  | –                                                                                                                                  | event payload digests cover refs                      | crash between response and commit leaves no orphan                                         | –                                                        | failure path stores no response body        | ✓                           |
| S1.9  | manifest v1 schema                                                                                                                 | v0 bundles byte-identical                             | export with/without exchanges                                                              | –                                                        | exchanges excluded by default               | –                           |
| S1.10 | key = request_digest                                                                                                               | –                                                     | replayed Run labelled, never counted live                                                  | –                                                        | –                                           | –                           |

## Acceptance criteria (Stage 1 exit)

- All invariants above hold; full PostgreSQL suite green in CI **and** on a
  PostgreSQL 17.11 database (Stage 0 local validation used 14.24).
- Every reason code the runtime can emit has a test-enforced classification.
- A v1 scripted-client Run completes, survives kill/resume, evaluates, exports
  and re-validates offline.
- A `zero_rate` profile ends with `cost_complete=true`, cost 0, tokens recorded.
- With capture enabled, artifacts are written atomically, digests verify, the
  size cap and secret check are enforced, and failure-path evidence contains no
  response body.

## Rollback strategy

| Item      | Rollback                                                                                                   |
| --------- | ---------------------------------------------------------------------------------------------------------- |
| S1.0      | Revert test files (no production effect).                                                                  |
| S1.1      | Revert package change; v0 branch untouched (golden-proven).                                                |
| S1.2      | `alembic downgrade 0010`; refuses while v1 rows exist — operator archives/deletes v1 configurations first. |
| S1.3      | Revert; persisted new reason codes remain valid `name` strings.                                            |
| S1.4      | Revert (goldens guard behaviour).                                                                          |
| S1.5/S1.6 | Remove factory registration (feature gate); package unused.                                                |
| S1.7      | Separate migration; downgrade drops the table only if no event references artifacts.                       |
| S1.8      | `capture_exchanges=false` (default); artifact refs are optional in the v0 event schema.                    |
| S1.9      | v0 bundle remains default; remove v1 writer.                                                               |
| S1.10     | Remove adapter; replayed Runs stay labelled.                                                               |

Every item lands as its own commit on a feature branch; nothing is pushed or
published without explicit authorization.
