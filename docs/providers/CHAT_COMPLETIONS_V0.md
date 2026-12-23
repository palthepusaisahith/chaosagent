# Agent Configuration v1 and the Chat Completions adapter (v0)

Status: Stage 1 (S1.1–S1.6), implemented and tested **offline only**. No live
provider, model download or paid API has been used. Live conformance of every
endpoint profile is **unverified** until an approved smoke run (S1.11).

## Agent Configuration v1

`chaosagent.agent-configuration/v1` is a provider-neutral, immutable document
(`packages/agent-configurations/.../agent-configuration-v1.schema.json`). It
sits beside v0; v0 is unchanged.

| Field                   | Meaning                                                                                                                                                                       |
| ----------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `provider`              | Lowercase provider name; must equal the endpoint profile's provider.                                                                                                          |
| `adapter`               | `{"id": "openai-chat-completions", "version": "v0"}`.                                                                                                                         |
| `endpoint_profile_id`   | Operator-side profile such as `ollama-local/v0`; **never** a URL.                                                                                                             |
| `model`                 | Model identifier validated against the profile's model pattern.                                                                                                               |
| `compatibility_profile` | `chat-completions-tools-non-reasoning/v0` (reasoning output is provider drift) or `chat-completions-tools-reasoning-discarded/v0` (reasoning is accepted and never fed back). |
| `token_accounting`      | `zero_rate` or `per_token` (rates ≥ 0). Experiment accounting only — never provider billing.                                                                                  |
| `usage_requirement`     | `required`, or `optional` (only with `zero_rate`).                                                                                                                            |
| `seed`, `temperature`   | Optional sampling controls; `seed` requires a profile that supports it.                                                                                                       |
| `tool_schema_strict`    | Strict function schemas (`strict: true`) or pass-through schemas.                                                                                                             |
| `max_retries`           | Always `0`. Rate limits surface; they are never silently retried.                                                                                                             |

Documents must not contain URLs, credentials or credential names. Besides the
schema, the canonicalizer scans the eight **free-form** fields
(`agent_configuration_id`, `revision`, `provider`, `endpoint_profile_id`,
`model`, and `token_accounting.schedule_id`, `.revision`, `.model`) and rejects
`://`, `@`, common key prefixes (`sk-`, `gsk_`, `AIza`, `xai-`, `hf_`, `ghp_`,
`github_pat_`, `Bearer `), environment-variable-shaped names and credential-name
suffixes (`_key`, `_api_key`, `_token`, `_secret`, `_password`, any case). All
other fields are schema enums/constants; unknown keys are rejected first.

**Identifier contract (R1/F08, R2/R1-01).** Free-form fields may not contain
whitespace or control characters (JSON Schema `$` would otherwise accept a
trailing newline), and `agent_configuration_id` and `provider` follow the
runtime component-name contract `^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$` (≤128 and
≤64 characters): the ID becomes the runtime `adapter_id` and the provider
becomes evidence `model.provider`, both validated with that pattern. The v0
schema is unchanged.

**Confidential validation errors (R1/F02).** The versioned loaders and the v1
path report only a JSON path and the violated rule (for example
`invalid configuration at $['seed']: violates 'type'`); they never echo document
values or unknown key names, and are raised outside any `except` block, so
neither `__cause__` nor `__context__` carries a value-bearing original error.
The v0-only entry points are unchanged; the control plane returns a generic 422
without chaining.

### Which consumers accept v1

The v0 entry points (`loads_agent_configuration`,
`canonicalize_agent_configuration`, `digest_agent_configuration`) remain
**v0-only**. v1-aware code opts in through `loads_versioned_agent_configuration`
and friends. Current v1 support:

| Consumer                                                                    | v1                                                            |
| --------------------------------------------------------------------------- | ------------------------------------------------------------- |
| PostgreSQL (`agent_configuration_revisions`, migration `0011`)              | stored and loaded                                             |
| Runtime (`execute_run`)                                                     | supported via `ChatCompletionsAdapter`                        |
| Control plane `POST /agent-configs`                                         | rejected (422 `invalid_agent_configuration`)                  |
| Control plane `POST /runs` — new, idempotent replay, concurrent-retry paths | rejected (422 `unsupported_agent_configuration_version`)      |
| Control plane `GET /agent-configs/{id}/revisions/{revision}`                | returned read-only, `schema_version` as stored                |
| `OpenAIResponsesAdapter`                                                    | refused at construction (`OpenAIResponsesConfigurationError`) |
| Control plane `POST /campaigns` with a v1-bound Run                         | rejected (422 `unsupported_agent_configuration_version`)      |
| Export bundle v0                                                            | rejected (`ExportIntegrityError`); v1 export is S1.9          |
| Benchmark manifest v0                                                       | rejected before any Run is claimed                            |

## Endpoint profiles

Defined in `packages/providers-chat-completions/.../profiles.py`; immutable once
released.

| Profile            | Provider     | Endpoint                                                   | Credential env       | Seed | Parallel tools | Reproducibility      |
| ------------------ | ------------ | ---------------------------------------------------------- | -------------------- | ---- | -------------- | -------------------- |
| `ollama-local/v0`  | `ollama`     | `http://127.0.0.1:11434/v1/` (loopback only)               | none                 | yes  | no             | pinned local weights |
| `groq/v0`          | `groq`       | `https://api.groq.com/openai/v1/`                          | `GROQ_API_KEY`       | yes  | yes            | hosted, versioned    |
| `gemini-openai/v0` | `google`     | `https://generativelanguage.googleapis.com/v1beta/openai/` | `GEMINI_API_KEY`     | no   | no             | hosted, versioned    |
| `openrouter/v0`    | `openrouter` | `https://openrouter.ai/api/v1/`                            | `OPENROUTER_API_KEY` | yes  | yes            | exploratory only     |

Credential values are read from the named environment variable at adapter
construction and are never written to documents, evidence or exceptions.

### Operator profile authorization (R2/R1-02)

Selecting a profile in a document is not permission to use it. The adapter
factory (`chaosagent_benchmark_runner.adapters.create_agent_adapter`) takes an
operator-controlled `authorized_profiles` set that defaults to **empty
(fail-closed)**: a v1 configuration is refused unless its `endpoint_profile_id`
is explicitly authorized, before any adapter or client is constructed. This gate
is independent of the adapter-kind allow-set; both must pass. v0 configurations
have no endpoint profile and are unaffected; benchmark manifest v0 remains
closed to v1.

## Request translation

- `system` message: scenario instructions and remaining step/tool budgets. The
  remaining **wall-time budget and Run ID are deliberately excluded** so the
  exact request is stable across re-executions (review finding B1).
  `request_digest(request)` is the RFC 8785 SHA-256 of that exact request and is
  the intended replay key material (S1.8/S1.10).
- Durable trajectory → `assistant` (with `tool_calls`) → `tool` messages;
  retry/approval re-deliveries become `user` notes after the contiguous
  tool-result block.
- `max_tokens` vs `max_completion_tokens`, `parallel_tool_calls` and `seed`
  follow the profile.

## Failure classification

| Condition                                                                                                                       | Exception                      | Run outcome                             |
| ------------------------------------------------------------------------------------------------------------------------------- | ------------------------------ | --------------------------------------- |
| Timeout / exhausted wall budget                                                                                                 | `AgentProviderTimeout`         | `timed_out/provider_timeout`            |
| HTTP 429 / quota                                                                                                                | `AgentProviderRateLimited`     | `infra_error/provider_rate_limited`     |
| Malformed choices/message/usage, unsupported content, bad tool-call IDs, reasoning outside the profile, SDK response validation | `AgentProviderProtocolError`   | `infra_error/provider_protocol_error`   |
| `finish_reason = "length"`                                                                                                      | `AgentProviderOutputTruncated` | `infra_error/provider_output_truncated` |
| Auth, connection, other HTTP status, content filter                                                                             | `AgentProviderError`           | `infra_error/provider_error`            |
| Unauthorized function, malformed/duplicate-key/non-object arguments, refusal, empty answer, oversize text                       | `AgentOutputValidationError`   | `failed/invalid_agent_output`           |

Additional rules (from independent review):

- Accepted `finish_reason` values are `stop`, `tool_calls` and `null`; `length`
  is truncation, `content_filter` and a choice-level `error` are provider
  errors, and any other value (for example OpenRouter `error`, legacy
  `function_call`) is protocol drift, as is `tool_calls` without tool calls or a
  legacy `message.function_call`.
- Inline `<think>…</think>` reasoning inside `content` is protocol drift under
  both compatibility profiles (reasoning must arrive in dedicated fields and is
  never fed back).
- More than one tool call when the configuration sets
  `parallel_tool_calls: false` is provider drift if the profile sent the flag
  (the provider ignored it), and a model failure if the profile cannot send it
  (the model chose to violate the declared contract).
- Unprintable or oversized `model`/`id` metadata is dropped, not blamed on the
  model.
- The SDK must not forward ambient OpenAI headers to other hosts:
  `OpenAI-Organization` and `OpenAI-Project` are always omitted (including on
  the OpenAI-hosted path of this adapter), `OPENAI_CUSTOM_HEADERS` must be unset
  (checked at construction and at every invocation, because the SDK re-reads
  it), and loopback profiles ignore `HTTP(S)_PROXY`.

All exceptions are sanitized (`raise … from None`); provider bodies, URLs and
messages never reach evidence. The OpenAI Responses v0 adapter keeps its
original v0 classification (for example a 429 remains `provider_error`), pinned
by golden tests.

## Accounting

Experiment accounting only — never provider billing (R1/F05):

| Policy                          | Valid usage                                                              | Missing, partial or inconsistent usage |
| ------------------------------- | ------------------------------------------------------------------------ | -------------------------------------- |
| `per_token` (always `required`) | `ceil((uncached·input + cached·cached_input + completion·output) / 10⁶)` | unknown                                |
| `zero_rate` + `required`        | 0                                                                        | unknown                                |
| `zero_rate` + `optional`        | 0                                                                        | 0                                      |

"Inconsistent" means `total_tokens ≠ prompt_tokens + completion_tokens`. An
unknown cost ends the Run as `timed_out/cost_unavailable` with
`cost_complete=false` in the persisted checkpoint. Malformed usage values
(negative, non-integer, `cached > prompt`) are provider protocol drift.

## Provider metadata contract (R1/F03)

Before anything reaches the runtime, `resolved_model` must be printable ASCII
(≤256) and the response `id` must match the evidence identifier pattern; both
must not be secret-like (same rules as above, shared through
`chaosagent_provider_common.SECRET_LIKE`). Values that fail are dropped
(`None`), not blamed on the model. Secret-like tool-call IDs are replaced by the
deterministic `chaosagent-call-<step>-<index>` label (namespaced so it cannot
collide with provider-issued IDs; also used when a provider omits an ID). This
is verified across events, checkpoint, telemetry spans/metrics, execution
results and outgoing provider requests.

## Known limitations

- Profile capability flags are taken from public documentation and are
  unverified live.
- Provider exchanges are not yet captured as evidence (S1.7–S1.8).
- Hosted models are not bit-reproducible; local weights are reproducible only at
  the distribution level (seed, digest, quantization, server version and
  hardware matter).
