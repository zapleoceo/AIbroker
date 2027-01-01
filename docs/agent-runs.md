# Agent runs (owner-only CLI workers)

Run the official **Codex CLI** / **Claude Code CLI** as workers driven by the broker queue.
Status: the universal jobs API, Claude and Codex CLI adapters, and subscription
catalog routes are implemented. The owner-enabled Codex route has completed
live text and generated-PNG requests through the production Broker and
Orchestra. Input vision and client-controlled subscription tools remain
separate rollout gates; see `docs/subscription-tool-loop.md`.

**Served-model evidence (additive).** A run records `model.observed` events
(`model`, `kind`, `source`) for every model the CLI reports, and the job keeps the
deduped list (one entry per kind and model, max 10; a stronger kind replaces the weakest
entry when full, otherwise the new one is dropped, and either way `observations_truncated`
is set, `observations_complete` is `false`, and the top-level `model_served` is `null` when
more than one distinct `response` model is stored) as `model_observations`, kept on failed, cancelled and timed-out runs too, except a subscription-first run that goes back to the API walk: its observations are removed from the job so the next leg is not reported under the failed model ([subscription-models.md](subscription-models.md#subscription-first-chat-jobs-2026-11-26)).
The poll `evidence` carries the strongest kind seen as `model_served`, `model_served_kind`
and `model_served_source`, while the top-level `model_served` stays strict and is filled
only by `response`-level evidence:
`response` (read off an API response message: Claude `assistant.message.model`) beats
`thread_config` (the model the CLI configured for the thread, Codex App Server
`thread/start`; NOT proof of the backend of each response) beats `session_init`
(Claude `system/init`). When nothing is observed `model_served` is `null`,
`model_served_kind` is `unknown`, and the requested model is never substituted. When
observations of different kinds disagree, all remain in `model_observations`. A
`model.observed` event never releases the Codex auth-refresh gate. Codex `exec`
reports no known model field; the parser only logs event key names to find one, from a fixed
allowlist of structural names (plus candidate model fields); any other key is logged only as the
constant `<key>` with a count, never its own text.
Code map: the `ModelObserved` event (`agent/events.py`), `add_model_observation` and
`served_model_meta` (`agent/runs.py`, accumulate and pick the strongest), and the poll
models `ModelObservation` and `JobEvidence` (`routes/proxy.py`).

`GET /v1/agent/runs/{id}` reports `model` and `requested_model` as the exact
requested CLI pin and `model_served: null` when the actual served model is not
independently attested. For direct agent runs the Broker sets `model_served` at completion
only when all observed response models agree and the observation list is complete. This
also applies to failed and cancelled runs with earlier responses. The dashboard reads
the same value. Configuration alone and a missing reroute event leave it unknown.
Direct runs discard response observations with invalid or secret-like model or source
labels. A rejected observation leaves the evidence incomplete even if a valid model
was also reported. The run stores no source label in its direct result metadata and
checks the model again before returning it to the caller.
The same distinction applies to subscription results from `GET /v1/jobs/{id}`: its top-level
`model_served` is filled only by `response`-level evidence; `thread_config`, `session_init`
and unknown leave it `null`, with the weaker evidence visible only inside `evidence`.
Codex App Server `thread/start.model` and `turn/start.model` are requested
settings; `turn/completed` does not report a general served-model identity.
`model/rerouted` reports a reroute when one occurs; the App Server tool path
records it as a `model.rerouted` event with `from_model`, `to_model`, and
`source: codex_app_server`, then fails the turn. On the ordinary Codex exec
path, the CLI serializes the same notification as a completed error item.
The Broker stops that run with `model_rerouted` even if the CLI would have
produced a later answer. A missing reroute notification is not proof that
the requested model served the turn. Neither a successful answer nor an
image result changes `model_served` to the requested ID by inference. Unknown served-model identity does not block
a functional callback or input-vision probe. Report functional success for the
requested route separately from model identity.

The `usage` event and `GET /v1/agent/runs/{id}.usage` carry input, output,
total, cache-read, and reasoning tokens only when the CLI reports them; absent
counts remain `null`. `codex exec --json` uses its final turn usage, while the
App Server callback path uses `thread/tokenUsage/updated.tokenUsage.total` from
the pinned 0.162.1 protocol. A structured worker log line correlates these
non-secret counts with `job_id` and `run_id`, without prompt or credentials.
`cost_usd` remains `null` when no price is confirmed. On the App Server path this
usage is emitted once also when the run fails or is cancelled, not only on success.

Codex App Server stdout is newline-delimited JSON. Its Python subprocess
reader has a **20 MiB per-frame hard limit**. A real `asyncio.StreamReader`
with the former 1 MiB limit reproduces `Separator is not found, and chunk
exceed the limit` on a valid frame. Broker job 593923 reported that error;
its exact frame and method were not retained. This bound allows JSON escaping
of the Broker's
3 MB UTF-8 prompt budget while rejecting oversized, malformed, or unterminated
frames. The error reports the phase and size limit, never frame contents; debug
logs record only an allowlisted method, bounded numeric id, and frame byte count.
Frames rejected before JSON parsing have no trusted method or id to log; their
diagnostic stays at the transport phase and byte limit.
The bound is a transport limit, not a model context or subscription quota.

## Legal / scope note

Owner-only, personal-subscription use. This is **not a product backend**: it must not serve
third parties or be offered as a service. Access needs the `llm:agent` scope
(`AGENT_SCOPE`), granted explicitly by the owner (admin API) per project; no default grants it. Capabilities: `agent:codex`, `agent:claude` (`AGENT_CAPABILITIES`). `agent:opencode` is not in that list (`SUBSCRIPTION_CAPABILITIES` in `constants.py` adds it): its tasks are off by default and are described in [opencode-login.md](opencode-login.md#running-a-task).

**Server-side project gate (fail-closed).** The scope alone is not enough: `project_allowed`
(`aibroker.agent.constants`) must also admit the project. Before the first successful access-snapshot
load, every project is refused, including env-listed projects. After loading:

Only `projects.agent_enabled` decides project admission in both legacy and account-only mode.
`enabled_project_ids()` reads the enabled ids from the current snapshot; `allowed_project_ids()`
exposes the same dashboard view to the project gate.
`AGENT_ALLOWED_PROJECT_IDS` no longer grants access. Repository bindings in `AGENT_EXECUTOR_REPOS`
remain mandatory for the executor profile.

A refused `/v1/agent/runs` request (create, get, events, cancel) gets 403
`{"error": "agent_project_not_allowed"}` (`AgentProjectNotAllowed`) after the scope check.
The worker re-checks before starting a queued run; refusal is `run.failed project_not_allowed`,
with no CLI start or `billing.attested`. The worker also checks the project's `is_active` flag before the CLI
starts, and again after an auth-gate wait: a deactivated or deleted project gets `run.failed project_disabled`
(error code `project_disabled`), with no CLI start or `billing.attested`. A run that never started gives its
request-cap unit back; a run refused this way is not reverted to the API walk (see [api.md](api.md)).
Workers on the restricted `aibroker_agent` role see `projects.is_active` as NULL (`infra/agent-db-role/role.sql`).
NULL means unknown, so such a worker refuses nothing. The LLM dispatcher instead ends PENDING runs of disabled
projects every few seconds (`fail_disabled_project_runs` in `agent/runs.py`, through `end_disabled_run`). A
restricted-role worker can still claim a run in the window between the switch-off and the next sweep (about
5 s). Workers on the owner URL check the flag directly at claim and before the CLI starts. Compose passes the legacy env settings to API and workers.

**Scopes at the start of a nightly or video run.** The same view hides `projects.allowed_scopes`. So right before
the CLI starts, `run_has_queue_scopes` (`agent/run_scopes.py`) asks the database function
`public.agent_run_may_start(run_id, queue)` (migration 044): yes or no, for one run that is being executed. The
worker passes the queue of the request it is about to start. It must equal the queue stored with the run, so a
stored request changed meanwhile is refused. There are two fixed scope sets; any other queue is a no. They equal
`QUEUE_SCOPES` in `providers/subscriptions.py`, the list of the API admission (a test compares them): `llm:agent`
with `llm:chat` for `agent.office.nightly`, `llm:agent` with `llm:vision` for `video.recognize`.
The worker asks when it picks the run up and again after the auth-gate wait. Only a clear yes starts the run:

- no: `nightly access revoked` or `video scopes revoked`. A scope is missing, the project is inactive, or the stored queue differs;
- no answer: `scope check unavailable`. The function is missing or not allowed, an error, NULL, or no answer in 5 s.

A database user that sees the column (the owner URL) compares the list itself. Every other check stays:
`nightly_route_open` covers project, model proof, billing confirmation, account and policy without the scopes.
`nightly_allowed` (the API) adds the scopes.

**Dashboard account selection (migration 026).** The Settings tab's "Agent runs" card
(`agent_view` in `routes/dashboard_agent_access.py`) now offers subscription accounts, not model
checkboxes. The form is always enabled for everyone who manages projects in the Broker dashboard;
saving requires the "confirm account access" checkbox. Opening Settings or upgrading does not convert
existing policies. See [dashboard.md](dashboard.md#subscription-account-selection-account-only-draft)
for the form and [deploy-ops.md](deploy-ops.md#account-only-policy-rollout-precautions) before the first
account-only save.

**Legacy model/account policy.** Before conversion, the stored `agent_models` (bare ids or `*`)
and `agent_accounts` remain effective. `policy_for` uses this dashboard policy when both lists are
nonempty (`AgentAccess.has_policy`); otherwise there is no policy. `AGENT_PROJECT_POLICY`
is retained for legacy form display only and never grants runtime access. The legacy POST without `agent_access_mode` remains compatible only for
unconverted projects. `agent_form_values` uses `clean_models` against `known_models()` (subscription
catalog bare ids) plus `ALL_MODELS` (`*`), and `clean_accounts` in `KNOWN_ACCOUNTS` order
(`claude-2`, `owner`, the legacy selection preference). These are compatibility rules, not model
checkboxes in the new UI.

**Snapshot propagation.** Every API process and agent worker keeps a snapshot
(`aibroker.agent.project_access`: `AgentAccess`, `refresh_access`, `access_refresh_loop`, `access_for`),
refreshed every `REFRESH_S` (5 s); the saving API process refreshes immediately. `snapshot_loaded`
distinguishes the initial `None` from a successfully loaded empty table. Both `project_allowed`
and `policy_for` fail closed until a successful load; later failures retain the last good snapshot.
With successful refreshes, changes propagate within the refresh interval without a restart. Before
refusing a queued run, `_access_problem` in the executor is retried after one table refresh to avoid
rejecting a fresh grant on a stale snapshot. This is not an immediate fleet-wide revocation barrier.
The `llm:agent` scope is still required and is granted separately in project scopes.

**Per-process readiness evidence.** Every completed `refresh_access` attempt emits an
`agent_access_snapshot` JSON log event (INFO on success, WARNING on failure). The existing
refresh loop attempts this every 5 s; startup and explicit refreshes emit it too. Fields are
`schema=1`, `policy_revision=accounts-v1`, `pid`, `process_id`, `observed_at`,
`snapshot_loaded`, `last_refresh_ok`, `generation`, and `last_success_at`.
The process identity is created in that process and resets after a PID change/fork. Success
is recorded only after assigning the snapshot, including a successfully loaded empty table.
A failed attempt retains the last successful snapshot, timestamp and generation. Telemetry
failure never changes authorization or masks the original refresh error; missing evidence
therefore means unverified, not ready. The payload contains no policy contents, project IDs or account IDs.
These logs are operational evidence, not a new authorization gate or automatic fleet barrier.
See [per-process collection](deploy-ops.md#collecting-snapshot-readiness-evidence) before enable.

The same effective project and policy checks run on reads of `agent:*` jobs through
`GET /v1/jobs/{id}` and `GET /v1/deep/{id}`. `GET /v1/agent/runs/{id}` and `/events` also
re-check the effective policy against the run's stored model, bare account id and capability.
Revocation applies to previously created results too, subject to snapshot propagation.

**Per-project policy (fail-closed).** `ProjectPolicy`, `policy_for` and `policy_violation`
(`aibroker.agent.policy`) resolve dashboard grants only. Legacy environment policy is ignored
at admission and worker start.
After the scope and project checks, `POST /v1/agent/runs` returns 403 `{"error": ...}`
(`AgentPolicyViolation`) for:

- No effective policy (including empty legacy dashboard lists): `agent_policy_missing`.
  An unloaded snapshot is refused earlier by the project gate as `agent_project_not_allowed`.
- A missing or disallowed model: `model_not_allowed`. Legacy exact entries require an exact bare
  model id, with no prefix match or implicit default. An explicit legacy `"models": ["*"]`, or
  account-only mode, admits only catalog candidates of the requested subscription provider,
  not arbitrary model strings. The literal `*` is not a request model and fails input validation.
- An account outside the effective policy for that capability: `account_not_allowed`. Account-only
  mode with no selected account denies access rather than falling back to env.

Malformed env JSON logs one clear error and supplies no usable env policy; an explicit dashboard
policy is independent of it. The worker re-checks before starting a queued run (`run.failed` with
the same policy code, no CLI start or `billing.attested`). The CLI model catalog is an additional
check when readable; an unreadable catalog never bypasses the effective policy. Provider verification,
global switches, tools/vision gates and ordinary jobs route availability still apply. Policy changes
never grant scopes, change budgets or permit API-billed fallback. The agent run daily cap remains metadata.

### Provider-qualified account-only policy

The form posts `agent_access_mode=accounts-v1` and requires `confirm_account_access=1` on every
save, including disable and clearing the selection. It writes `agent_models=["@accounts-v1"]`
(`ACCOUNT_ONLY`) and provider-qualified account values to the existing columns. This marker is a
policy version, not a model id; the legacy model form does not accept it. Conversion explicitly
removes project model restrictions; there is no automatic data migration or legacy preselection.

`aibroker.agent.account_choices` defines `AccountChoice` (provider, worker account id, subscription
kind; `value` combines provider/id) and ordered `ACCOUNT_CHOICES`: `claude-sub/claude-2`,
`claude-sub/owner`, `codex-sub/owner`. `clean_account_choices` rejects unknown/unqualified values,
deduplicates them and preserves inventory order. The inventory describes supported worker topology,
not live login health. `account_ids` uses `CAPABILITY_PROVIDER` to select only the requested provider
and return its bare worker ids. `ProjectPolicy.ordered_accounts(capability)` uses this mapping in
account-only mode; `owner` for Claude cannot authorize Codex. `/v1/agent/runs` still takes the bare
`account_id` together with its capability, while `/v1/jobs` chooses within that provider's accounts.

An empty selection is stored as `agent_accounts=["@none"]` (`NO_ACCOUNTS`), not `[]`. The sentinel
is neither a checkbox value nor a real account. It keeps the legacy policy nonempty, so an old
process **that has loaded the converted row** rejects the unknown model marker rather than falling
back to env. This is not protection against an old process with an unloaded or stale snapshot.

For both legacy and account-only saves, `dash_project_agent` reads the row with
`SELECT FOR UPDATE` (`AsyncSession.get(..., with_for_update=True)`) before checking its marker.
On PostgreSQL, the lock lasts through the update transaction: a concurrent legacy save either
commits first, before conversion, or observes the converted marker and is refused with "Reload
Settings before changing account access". It cannot overwrite a conversion through a stale read.
This protects saves handled by the upgraded route, not old API binaries that omit the marker check.
Mixed fleets remain unsafe for conversion; see the rollout precautions linked above.

**Internal worker RPC.** The API and each subscription worker share only that
worker's named Unix-socket volume. The socket directory is uid 10001 mode
`0700`; `worker.sock` is mode `0600`. `GET /internal/v1/provider` reports
configured candidate ids and the text-only jobs contract;
`GET /internal/v1/health` reports queue readiness; and
`POST /internal/v1/wake` accepts only a numeric job id and returns `202` even
when the job is unknown or belongs elsewhere. `POST /internal/v1/workspace-check` fetches one bound
executor repo and returns its heads (see Workspace check below). `POST /internal/v1/cloud-launch` (Codex worker only)
starts a [cloud session](#codex-cloud-launches) for one card id. The worker checks the database
and project policy when claiming a job. No prompt or credential crosses RPC. A caller that closes the connection before the reply is sent (the API gives a wake 0.25 s) is not logged as an error.
The ordinary `/v1/jobs` and `/v1/agent/runs` clients are unchanged. If RPC is
unavailable, the worker still polls the database. The RPC volumes contain no
CLI auth files, have no host port, and do not change worker networks or the
Codex seccomp/AppArmor profile.
`wake_worker`, `start_worker_rpc`, and `stop_worker_rpc` implement this optional
path in `aibroker.agent.rpc`.

## Readiness and quota rules (hard requirements)

- **Do not declare an individual model or modality ready from fake tests alone.**
  Production has completed real subscription CLI text runs for Sonnet 5.5,
  GPT 6.1 Sol, and GPT 6 Luna, and exported a real PNG from a GPT 6.1 Sol
  Codex run. Each additional model or modality still needs its own verification.
- On **quota exhaustion** the run WAITS (see below), visible as `waiting_quota`.
  **No fallback to API billing/OpenRouter, no "extra usage", no rotation to another account.**
  One exception: a queued `/v1/jobs` subscription run may move to the other subscription provider
  by quota failover, when enabled (see [Quota failover](#quota-failover)).
  On `/v1/agent/runs` the caller chooses the account (`account_id`). On `/v1/jobs` (`claude-sub`) the
  broker chooses it once at submit; it is not swapped afterwards except by quota failover while the
  run is still `pending` (see [Quota failover](#quota-failover)).

## Architecture

A run is a `deep_jobs` row (`capability = agent:*`) - so queue, retention (7 days) and the
client-visible request id `job-<id>` are reused - plus:

| Table | Model | Holds |
|---|---|---|
| `agent_runs` | `AgentRunRow` | `task_id`, `account_id`, `session_id` (set from the first `session.assigned`), `resume_session_id`, `idempotency_key`, `executor_project_key` (agent-executor only), `workspace`, `cancel_requested`, `last_event_at`, `last_seq`, `outcome` |
| `agent_run_events` | `AgentRunEventRow` | `(run_id, seq)`, `ts`, `type`, `payload` (JSONB); cascade-deleted with the job |
| `deep_job_files` | `DeepJobFileRow` | `(job_id, idx)`, `sha256`, `mime`, `size`, `expires_at`, `data` (raw bytes, STORAGE EXTERNAL); cascade-deleted with the job; images, and any file over 384 KB (migration 025) |
| `agent_session_leases` | `AgentSessionLeaseRow` | PK `(account_id, session_id)`; `run_id` (current holder), `lease_until`, `heartbeat_at`, `fence` (fencing token, +1 per acquisition; expired in place on release, never deleted) |

Expired inline file bytes can be cleared by hand with `python -m aibroker.scripts.clear_expired_files` (dry-run by
default; see `docs/deploy-ops.md`, "Clearing expired agent file bytes"). It sets `content_b64: null, expired: true` on
files the API already reports as expired, so poll responses do not change; it is not scheduled and does not touch
`deep_job_files`.

Migration `infra/sql/migrations/017_agent_runs.sql`, mirrored in `infra/sql/init.sql`.
Migration `infra/sql/migrations/018_agent_session_leases.sql` adds `agent_session_leases`.
Migration `infra/sql/migrations/036_agent_runs_executor_project.sql` adds `agent_runs.executor_project_key` and the partial unique index `ux_agent_runs_executor_project` (see [Profile agent-executor](#profile-agent-executor)).
Migrations 046 and 047 replaced that index with a Claude-only unique index.
[Migration 048](../infra/sql/migrations/048_drop_claude_executor_project.sql) removes that index for slot-aware Claude workers
(see Claude executor below).
The LLM dispatcher (`services/job_queue.py`) never claims or stale-requeues `agent:%` rows;
they belong to the dedicated worker lane (C2).

`aibroker.agent.runs`: `create_run` (validate, dedupe), `get_run`, `list_events`,
`append_event` (single writer per run; a terminal event closes the run and moves the queue
row to `done` / `error`), `cancel_run`. Errors: `RunRejected` (400), `RunConflict` (409).

## API (scope `llm:agent`)

| Method | Path | Body / query | Result |
|---|---|---|---|
| `POST` | `/v1/agent/runs` | `AgentRunRequest` | `AgentRunSubmitResponse` (202) |
| `GET` | `/v1/agent/runs/{id}` | - | `AgentRunResponse` |
| `GET` | `/v1/agent/runs/{id}/events?after_seq=` | - | `AgentEventsResponse` (poll; pass `next_after_seq` back until `finished`) |
| `POST` | `/v1/agent/runs/{id}/cancel` | - | `AgentRunResponse` |
| `GET` | `/v1/agent/executor/capacity?capability=` | - | `ExecutorCapacity` plus `account` (see [Profile agent-executor](#profile-agent-executor)) |

Handlers: `agent_run_submit`, `agent_run_get`, `agent_run_events`, `agent_run_cancel`, `agent_executor_capacity`.
`AgentRunRequest`: `capability`, `prompt`, `task_id`, `account_id` (required), optional
`session_id` (resume), `idempotency_key`, `wall_timeout_s` (10-10800, default 10800),
`idle_timeout_s` (5-10800, default 10800; submit stores `wall_timeout_s` as the idle limit), `effort` (`low|medium|high|xhigh|max`, reasoning depth:
`claude --effort` or the Codex override `model_reasoning_effort`; omitted = the default of the CLI and
model, 422 for `agent:opencode`), `allowed_tools` (<=32 printable entries).
Status: `pending|running|completed|failed|cancelled|timed_out`. Events items are
`AgentEventOut` (`seq`, `ts`, `type`, `payload`).

Rules enforced at submit:
- **Dedupe**: same `idempotency_key` -> same run (`deduplicated: true`); the same key with a
  different payload -> 409. An identical payload still pending/running -> same run. Concurrent
  identical submits also yield one run (PostgreSQL: a row lock on the project row,
  `SELECT ... FOR NO KEY UPDATE`, held for the insert transaction; works under transaction
  pooling).
- **Request cap**: the submit charges the project's `total_request_cap` in the same transaction that creates
  the run; over the cap -> 429 `request_cap_exhausted` and no run is created. Deduplicated repeats and
  `Idempotency-Key` replays are free and return the existing run even when the cap is spent. A refused
  submit (400, 403, 409, 429) creates nothing and returns its error.
- **Resume** only with an **exact** `session_id` produced by a previous run of the same
  project, capability and `account_id`; otherwise 400. A session still used by an unfinished
  run -> 409. There is no "last" / "continue" anywhere.
- **Cancel**: a queued run is cancelled at once (`run.cancelled`); a running one gets
  `cancel_requested` for the worker (C2); a finished one is returned unchanged. Jobs submitted
  through `POST /v1/jobs` (subscription pins) are cancelled with `POST /v1/jobs/{id}/cancel` /
  `POST /v1/jobs/cancel` (by `trace_id` / `labels`), which call this same `cancel_run` and need
  `llm:agent`; see [api.md](api.md#cancel-migration-020).

## Events (schema_version 1)

Models in `aibroker.agent.events`; `parse_event` validates a raw dict (unknown type, extra
field or other version -> `ValidationError`). `usage` carries tokens/turns as the CLI
reported - never dollars. Text strings are preserved up to `MAX_TEXT_CHARS` (1,000,000 characters) on store.
Longer strings end with `[truncated: text exceeds 1000000 characters]`, within that limit.
A 500,000-character final report is returned in full.

| type | model | fields |
|---|---|---|
| `run.started` | `RunStarted` | capability, account_id, resumed_session_id |
| `workspace.ready` | `WorkspaceReady` | project_key, head_sha, branch, fresh_clone (agent-executor only, after `run.started`) |
| `workspace.publishing` | `WorkspacePublishing` | project_key, branch, base_sha, head_sha, files (agent-executor only, right before the push; not a result) |
| `workspace.published` | `WorkspacePublished` | project_key, branch, base_sha, head_sha, files, error_class, message, lint (agent-executor only, after the CLI's completion, before the terminal event) |
| `session.assigned` | `SessionAssigned` | session_id (first one wins) |
| `message.delta` | `MessageDelta` | text |
| `office.update` | `OfficeUpdate` | update, a proposal scoped to this executor run |
| `tool.call` / `tool.result` | `ToolCall` / `ToolResult` | call_id, name, input / ok, output |
| `file.changed` | `FileChanged` | path, action (created/modified/deleted) |
| `usage` | `Usage` | input_tokens, output_tokens, total_tokens, cache_read_tokens, reasoning_tokens, turns, source, cache_write_tokens, cache_in_input, model, account_id |
| `run.completed` | `RunCompleted` | final_text, files (`FileRef`) |
| `run.failed` | `RunFailed` | error_class, message, account_refused (`true` when this run's CLI was refused for the whole account; see [Quota exhaustion = wait](#quota-exhaustion--wait)) |
| `run.cancelled` | `RunCancelled` | - |
| `run.timed_out` | `RunTimedOut` | limit (wall/idle) |
| `billing.attested` | `BillingAttested` | auth_method, api_provider, paid_continuation_verified_off, fallback (`none`), project_daily_cap_usd |
| `run.failover` | `RunFailover` | from_capability, from_account_id, from_model, to_capability, to_account_id, to_model, reason, paused_until (non-terminal; see [Quota failover](#quota-failover)) |
| `run.waiting_quota` | `RunWaitingQuota` | not_before, attempt, reset_reported, reason, reset_estimate, pool_account_id, pool_capability, account_refused (non-terminal; see [Quota exhaustion = wait](#quota-exhaustion--wait)) |
| `run.quota_recovered` | `RunQuotaRecovered` | pool_account_id, pool_capability (non-terminal: the first model answer after a refused account's limit; the waiting runs of that account are woken) |

`cache_write_tokens` is the prompt-cache write count (Claude `usage.cache_creation_input_tokens`;
`null` for Codex, which does not report it). `cache_in_input` is `true` when `input_tokens`
already include the cache counts (Codex exec and App Server), `false` when cache reads and writes
are counted apart from `input_tokens` (Claude), and `null` when unknown (events stored before this
change lack the field). `model` is the model read off API responses (`model.observed`, kind
`response`) since the previous `usage` event; it is `null` when none was seen or when several
different models answered, and it never holds the requested or configured model, so it is `null`
for Codex. `account_id` is the short login label, the same value as in `run.started`. To get the
full input count, a client adds `input_tokens + cache_read_tokens + cache_write_tokens` when
`cache_in_input` is `false`, and uses `input_tokens` alone when it is `true`.

Exactly one terminal event ends a run (`TERMINAL_TYPES`).

## Adapter contract

`AgentCLI` (`aibroker.agent.adapter`): `supports_resume`, `billing_mode()` (positive
"subscription", else "api"/"unknown" which will be refused in C3), `start(AgentRunSpec)` ->
async iterator of events, `cancel()`. One instance serves one run. `AgentCLI` is a structural
Protocol: nothing inherits it, and its stub bodies raise `NotImplementedError` (never a silent default). `FakeAgentCLI`
(`aibroker.agent.fake`) is a scripted fake: emits events, hangs until cancelled, raises,
writes files into the workspace.

The OpenCode adapter `OpenCodeCLI` (`aibroker.agent.opencode_cli`, capability `agent:opencode`) asks its container in `billing_mode()` and takes a prompt and, when the job has them, the client's tools. See [opencode-login.md](opencode-login.md#running-a-task) and [Tools of the client](opencode-login.md#tools-of-the-client).

## Worker lane (C2)

`aibroker.agent.worker` is a lane of its own, started from the app lifespan only when
`AGENT_WORKER_ENABLED=true` (off by default - enable it on the one process that has the CLIs).

- `claim_agent_runs(capability, limit, *, interactive_only=False)` claims `agent:*` rows of ONE capability
  (`FOR UPDATE SKIP LOCKED`) in `ORDER BY priority, created_at` order: interactive (`priority` 0) first, then
  batch (1), oldest first within each. `interactive_only=True` skips batch rows; `concurrency_for` gives the slots
  (`AGENT_CONCURRENCY_CODEX` / `AGENT_CONCURRENCY_CLAUDE`, default 1). Compose passes
  `AGENT_CONCURRENCY_CODEX: ${AGENT_CONCURRENCY_CODEX:-1}` to `agent-worker-codex`; the operator
  sets `AGENT_CONCURRENCY_CODEX=7` in `.env` for the production plan. **Auth-refresh guard:**
  concurrent Codex processes share `CODEX_HOME/auth.json`, and ChatGPT refresh tokens rotate, so two
  simultaneous refreshes could invalidate the login. Before starting the CLI the executor reads ONLY
  the non-secret `last_refresh` timestamp (`codex_cli.read_last_refresh`; `refresh_maybe_due` decides;
  assumed ISO-8601, possibly with nanoseconds and `Z`;
  field name and format are UNVERIFIED here - no real file is kept in the repo - so an absent,
  oversized (> 1 MiB), malformed or unparseable value counts as "due" and fails safe; never a
  token). If it is missing, unreadable or older than
  `CODEX_REFRESH_DUE_AFTER_S` (4 days; UNVERIFIED conservative value - Codex's own interval is
  believed to be ~8 days but could not be checked offline), the run takes the start-up lease
  `("__codex_auth__", "refresh")` BEFORE `run.started` / `billing.attested` are written (so a
  requeue repeats no event) and holds it until the first event proving a model call completed
  (`message.delta`, `tool.call` or `usage`; NOT `session.assigned`, which precedes the first model
  request - the ordering is UNVERIFIED), or until the run ends and its CLI is fully stopped. There is
  no time-based early release: a silent start-up is not proof that the refresh finished, so it stays
  under the lease and is bounded only by the run's idle timeout (300 s by default) or, for a
  client-tool run where idle equals wall, the wall timeout (default 10800 s). A CLI that ends its own
  start-up (an error before any model event) is stopped before the lease is released. While one
  run holds the lease, each waiting refresh-due run occupies one of the worker's
  `AGENT_CONCURRENCY_CODEX` slots, so with 2 slots one silent holder plus one waiter blocks the
  Codex worker until the holder ends.
  Other refresh-due runs retry every `codex_auth_poll_s` for up to `codex_auth_wait_s` (90 s), then
  are requeued until the overall `created_at + deadline_s` deadline; the old attempt count is ignored.
  A run cancelled while it waits ends `cancelled` at once (no requeue, never `codex_auth_busy`).
  A fresh `last_refresh` takes no lease, so runs stay fully parallel. A 401-triggered
  refresh cannot be predicted from the file and is not covered; a two-run live canary remains a
  smoke test, not the safeguard. Slots are never shared
  with the LLM dispatcher, whose claim and stale-requeue SQL exclude `agent:%`.
- **Refresh proof** (`codex_refresh_proof.PROOF`, a `RefreshProof`: `record`, `covers`, `clear`; single Codex worker only - it is process memory). When a gated run releases the lease on its first model event and the login's `last_refresh` (`CodexCLI.last_refresh`, read once per decision; `refresh_due` decides) did not change during the call, the timestamp is recorded. For `AGENT_CODEX_REFRESH_PROOF_S` (default 1800 s, 0 disables) new runs with the same timestamp skip the gate, but never once it is older than `AGENT_CODEX_REFRESH_PROOF_MAX_AGE_S` (6.5 days): near Codex's own ~8-day interval (UNVERIFIED) every start-up is gated again. Reason: for days between 4 and 8 days every start-up was serialised (prod 2026-10-21: last_refresh 142 h, one run in five waited ~96 s, a 120 s client timed out).
  RESIDUAL RISK: runs that skip the gate hold no lease, so a refresh they trigger - in particular a 401-triggered one, which no timestamp predicts - is not serialised with other runs. The time-based refresh stays under the lease while max_age + window is below Codex's interval.
- A CLI killed from outside (SIGKILL, also by the kernel when memory runs out, or SIGTERM) without a result of
  its own ends as `run.failed cli_killed`, not `cli_error` (`parsers.exit_failure`). The Broker does not run it
  again. The Office may give the card to a new run a few times, with a pause. It is not `worker_lost`, which the
  Office resumes at once: a task that used up the memory would do it again. An error the CLI reported itself, a
  quota message and a crash of the CLI keep their classes.
- `fail_stale_agent_runs`: a `running` run past `started_at + wall_timeout + 300 s` becomes `run.failed worker_lost`, but only when no executor holds a live ownership lease on that attempt: the sweep takes the lease first (atomically) and writes the terminal event while holding it. A live lease leaves the run untouched; a run with no lease row is ended by the deadline as before.
  It is **never re-run** (a CLI run has side effects).
  The scan selects only `id`, `started_at` and `request->wall_timeout_s`, never whole rows.
- **Re-login hold.** While a dashboard re-login of this worker's login is waiting to swap its credentials in or is swapping them (both apps; the sign-in itself holds nothing back) (lease `__login__` / `<capability>:<AGENT_ACCOUNT_ID>` in `agent_session_leases`, see
  [subscription-logins](subscription-logins.md)), `claim_agent_runs` returns `[]` for that capability (`login_pending()`,
  `lock.lease_live()`). Queued runs stay `pending` with no events and no retry count. A claim that
  committed just before the lease appeared is undone (`_unclaim`).
- **Deploy hold.** While a deploy waits to replace the workers (lease `__deploy__` / `executor-runs`),
  `claim_agent_runs` takes no executor run; other runs go on. See
  [deploy-ops](deploy-ops.md), "Executor runs finish first".
- **Shutdown drain (agent-worker containers).** On SIGTERM (every deploy that rebuilds code) the worker stops claiming and lets runs in flight finish for up to `AGENT_DRAIN_S` (default 180 s; `_drain`). Every execution of a claimed run holds an ownership lease in `agent_session_leases` (`run_ownership`, key from `owner_key`: run id + attempt start), renewed by heartbeat; a clean end deletes it (`delete_lease`). If the lease cannot be assumed ours, the CLI is stopped and nothing is written.
  When the drain time runs out, the run tasks are cancelled and NOTHING terminal is written. The lease (TTL 120 s) expires only after the old container is gone, so the run is failed about 5 minutes after SIGTERM (the last heartbeat plus the TTL, then the next sweep). A run is never put back into the queue for the CLI. Keep `AGENT_DRAIN_S` below the `stop_grace_period` of 200 s that compose gives the three worker services.
- **Abandoned runs.** `fail_abandoned_runs` (part of the stale-run sweep, every housekeeping tick, any worker) fails as `run.failed worker_lost` only `running` runs whose ownership lease has expired (`expired_owner_leases`); it takes that lease over atomically and writes the terminal event while holding it, and account strings play no part. A run with no lease row is left to the old deadline reaper (`fail_stale_agent_runs`).
  Both sweeps use `reap_attempt_session` to acquire the lease generation and lock the current attempt in the transaction that records `worker_lost`. A replacement attempt or live holder keeps running. If the event write fails, the lease takeover rolls back and the next sweep can retry.
- Optional shared admission: set AGENT_POOL_SLOTS equally on the API and all agent workers
  sharing a PostgreSQL database. Zero (default) preserves independent lanes. Drain before changing
  the value and restart all claimants together. Mixed versions or settings cannot enforce a shared cap.
  Each claim locks the shared row (empty account and session IDs) in agent_session_leases
  until commit or rollback. After locking it, the worker counts running Codex, Claude and
  OpenCode jobs at READ COMMITTED. A job consumes one slot regardless of Office leases or executor
  reservations. Pending quota waits occupy no running slot. LLM jobs stay outside the pool.
  The existing interactive reserve applies at both levels, capped separately at capacity minus one.
  Lane and shared limits intersect. No running work is preempted. This is a concurrency ceiling,
  not a CPU, RAM or subscription usage estimator.
- Reserved interactive slots: `claim_for_lane(capability, free, concurrency)` first claims up to
  `free - reserve` runs of any priority, then the remaining slots interactive-only, where
  `reserve = effective_interactive_reserve(AGENT_INTERACTIVE_RESERVE, concurrency)` (= `min(reserve,
  concurrency - 1)`, so concurrency 1 reserves 0). Priority is strict with no aging: under a steady interactive
  load batch runs can wait. A batch backlog therefore never takes the last reserved
  slot(s); an interactive run waits only for a slot to free, not behind the whole backlog. A running run
  is never preempted. `priority` comes from the submit (`interactive|batch`, default batch, or
  `labels.workflow == "orchestra:mascot-chat"` via `resolve_priority`; constants `PRIORITY_INTERACTIVE`,
  `PRIORITY_BATCH`, `INTERACTIVE_WORKFLOW_LABEL`; wire name from `priority_name`).
- Loop cadence: the claim runs every tick (1 s, or at once on a wake-up); every finished run
  task sets the wake event, so its slot is refilled immediately. The housekeeping sweeps
  (`fail_stale_agent_runs`, `expire_overdue_waiting`) run on startup and
  then at most every `HOUSEKEEPING_EVERY_S` (30 s). `expire_overdue_waiting` also reads only
  `request->deadline_s`.
- `append_event` reads the queue row only for events that touch it: `message.delta`, `tool.*`
  and the like load no job at all; `usage` loads it with `request` deferred; `model.observed`
  and terminal events (which read `client_job` / attachments) load the full row. The fence
  (`check_fence`) and `RunConflict` checks are unchanged.
- `drain_agent_once` is the deterministic one-pass used by tests; `agent_worker_loop` is the
  forever loop.

`aibroker.agent.executor.execute_run` drives a claimed run (`ExecConfig` from
`exec_config_from_settings`) to exactly one terminal event:

1. cancel flag already set -> `run.cancelled`; no adapter registered
   (`aibroker.agent.registry`: `register_adapter`, `make_adapter`, `clear_adapters` for tests) -> `adapter_unavailable`.
2. **Session lease** (resume only): `session_lock(account_id, session_id, run_id)` takes a lease
   ROW in `agent_session_leases` (`AgentSessionLeaseRow`, migration 018, PK
   `(account_id, session_id)`) - no Postgres advisory lock, so the worker needs only the
   pgbouncer connection. `acquire_lease` is one atomic `INSERT ... ON CONFLICT DO UPDATE ... WHERE
   lease_until < now`: it succeeds only for a free or EXPIRED session. On Postgres every
   comparison and stored timestamp uses the DATABASE clock (`now() AT TIME ZONE 'utc'`, TTL via
   `make_interval`), so workers with skewed app clocks agree; the app clock (`_now`) is used only
   by the SQLite branch of the unit tests. While the run is alive a heartbeat task (`renew_lease`,
   same DB clock) extends `lease_until` every `AGENT_SESSION_LEASE_HEARTBEAT_S`
   (30 s); the TTL `AGENT_SESSION_LEASE_TTL_S` (120 s, keep >= 3 heartbeats) lets a crashed
   worker's lease expire by itself. `release_lease` runs when the run ends (any outcome).
   **Lost lease**: the heartbeat sets `Lease.lost` when a renewal is refused (another holder took
   the session) or when no renewal succeeds before a local monotonic deadline (the DB is
   unreachable for longer than the TTL; the deadline counts from the start of the last successful
   renewal request, so it is never later than the DB's `lease_until`; DB errors and hangs are both
   covered). The stream loop then stops the CLI at once (cancel, like a timeout) and the run
   ends with **no terminal write**; the stale-run sweep later closes it as `run.failed
   worker_lost`. It is never re-run. Before ending, `clear_pending_call` withdraws a still-waiting
   client tool call, so poll stops advertising it and later result submits get 409; an already
   accepted (202) result is kept.
   Busy -> the run goes back to `pending` with a delay (`requeue_run`) until the overall
   `created_at + deadline_s` deadline; the old attempt count does not stop it. Two runs never use one session at once.
   Every acquisition returns a `Lease` with a FENCE token that grows by one on each takeover
   (`release_lease` expires the row in place, so the counter survives). The run's writes -
   events, status/result (`append_event`), usage (`record_usage`) and quota parking
   (`park_for_quota`) and the workspace record (`run.workspace`, written by step 3) - run
   `check_fence` inside their own transaction, which locks the lease
   row and raises `StaleLease` if another run now holds the session. A zombie whose lease was
   taken over therefore cannot write; `_held_drive` stops it (no terminal event) and the adapter
   is cancelled. Nothing relies on session-level database state, so it works with transaction
   pooling.
3. **Workspace**: `create_workspace` makes `AGENT_WORKSPACE_ROOT/run-<id>` with mode 0700;
   it is removed afterwards, also on failure (`cleanup_workspace`).
4. `run.started`, then the adapter stream. **Wall** (`wall_timeout_s`) and **idle** (no event
   for `idle_timeout_s`) timeouts give `run.timed_out`; the cancel flag
   (`cancel_requested`, polled every `AGENT_CANCEL_POLL_S`) gives `run.cancelled`. Both call
   `adapter.cancel()` (the adapter contract owns SIGTERM then SIGKILL), bounded by
   `AGENT_CANCEL_GRACE_S`. A cancel during a client tool wait (`ClientToolCancelled`) ends
   as `run.cancelled`, not `run.failed`.
5. Adapter crash -> `adapter_error`; stream ending without a terminal event ->
   `no_terminal_event`. Failures are never retried or rerouted. The one exception is
   quota exhaustion, which waits (below).
6. **Files**: paths from `file.changed` and `run.completed.files` go through `collect_files` (each path is checked by `workspace.safe_file`, which `images.collect_out_images` reuses):
   regular, non-symlink files inside the workspace only; per-file cap
   (`AGENT_FILE_MAX_BYTES`), total cap, count cap; over-cap/unsafe entries are listed with
   `skipped` and no content (20 MiB per file and in total). Content is served until `expires_at` (`AGENT_FILES_TTL_S`, 7 days),
   then the API returns `expired: true` and no content.
   Storage: the bytes of png/jpeg/webp/gif files, and of any file over 384 KB (`INLINE_MAX_B64`), go
   to `deep_job_files` (`job_files.store_files`, same transaction as the result; `result_meta.files[i]` keeps
   the metadata, `content_b64: null` and `content_ref: i`); smaller other files, non-canonical base64 and
   jobs from before 2026-12-31 keep `content_b64` inline. Readers (`job_files.live_files` for both
   `GET /v1/agent/runs/{id}` and `GET /v1/jobs/{id}`, `live_files_inline` for the synchronous inline-only
   view) return the same JSON in both formats: `content_b64` is encoded on read, `content_ref` is never
   exposed. History: [deploy-ops.md](deploy-ops.md#agent-file-bytes-in-a-table-migration-025-2026-10-22).
   Absolute paths are normalised first: inside the workspace they become relative, outside it
   they are dropped (debug log, no `skipped` entry); `../` and symlinks stay rejected.
   After the Codex image export, `collect_out_images` (`images.py`, run for every adapter) lists
   the PNG/JPEG/WebP files the run itself wrote under `out/` (a shell or script, not the
   built-in generation): regular non-symlink files, 1 byte to `AGENT_IMAGE_MAX_BYTES`, correct
   magic bytes, a full Pillow decode of the format the extension names, at most 50 Mpx and
   `AGENT_IMAGES_MAX_COUNT` images. A sha256 already exported this run, or a path
   `collect_files` already returned, is not listed again. A rejected file gets `skipped`
   (`unsafe_path`, `empty`, `too_large`, `not_an_image`, `total_budget`). The walk of `out/` is
   bounded (5000 entries scanned, depth 8, 200 image files); each file is opened `O_NOFOLLOW`
   `O_NONBLOCK` and refused unless the descriptor is the same regular, single-link file that
   was checked (a hardlink to an outside file or a swapped-in FIFO is `unsafe_path`). Paths are
   compared normalised (`./out/a.png` == `out/a.png`) and bytes by sha256, also against `files`
   that carry content. `AGENT_IMAGES_TOTAL_BYTES` (24 MiB) is one budget for the generated export
   and this collector together. `no_shell` on the request
   (`client_job.no_shell`) sets `AgentRunSpec.no_shell`.

## Models, usage, billing separation

- **`model_unavailable` from the CLI.** When a subscription CLI says the requested model is not
  usable on the account, `classify_failure` returns `model_unavailable` (checked after quota, so a
  limit message always wins). Wordings, from the Claude Code errors page
  (https://code.claude.com/docs/en/errors.md, VERIFIED): "There's an issue with the selected
  model", "Model ... not found", "Model ... is not a recognized model id", "Claude Opus is not
  available with the Claude Pro plan". Codex: "The 'X' model is not supported when using Codex with
  a ChatGPT account" (UNVERIFIED, no fixture). The executor rewrites the terminal message so
  `/v1/jobs` shows `model_unavailable: <model> is not available on this subscription account
  (<CLI text>)`. It is terminal: not retried, not parked as a quota wait, and
  `agent/accounts.py` does not pause the account for it (a quota signal or
  `subscription_disabled` does).
- **Model catalog comes from the CLI**, never from this repo: `AgentCLI.list_models()` returns
  `ModelInfo` entries (Codex: app-server `model/list` + `provider/capabilities`; Claude: its
  own list) or `None` when unavailable. Phase 1 defines the interface and the fake only.
- **No silent substitution.** `model` (request field) is passed to the adapter exactly. If the
  CLI catalog is available and lacks the id, the run fails `model_unavailable` before start;
  if the catalog is unavailable the exact id is still passed through. `latest` is used only
  when the caller wrote `latest`.
- **Subscription usage is kept apart from API billing**: it is stored on the run
  (`usage_*` columns, `usage_source` = `cli_reported`, `billing_mode`), never in `usage_log`,
  and `cost_usd` stays NULL unless a cost is confirmed (nothing sets it in phase 1).

## Billing guard and the real adapter (C2-min)

`aibroker.agent.billing`: `check_billing_mode(capability, adapter, env)` runs before EVERY
adapter start (after `run.started`, inside `execute_run`). `FORBIDDEN_ENV` lists the
API-billing variables per capability (`forbidden_env_present` reports names, never values):
claude: `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `CLAUDE_CODE_USE_BEDROCK`,
`CLAUDE_CODE_USE_VERTEX`; codex: `OPENAI_API_KEY`, `CODEX_API_KEY`. Any of them in the worker
environment (`ExecConfig.env`, default `os.environ`), or an adapter whose `billing_mode()` is
anything but a positive `subscription` (unknown included, also when the probe raises), ends
the run with `run.failed error_class=billing_mode_refused`. The CLI is never started and there
is no fallback to API. The seen mode is stored in `agent_runs.billing_mode`.

`aibroker.agent.real_cli.ClaudeCLI` (registered by `register_real_adapters` only when
`AGENT_WORKER_ENABLED`) runs `claude -p --output-format stream-json --verbose` in the run
workspace via `build_claude_argv`: `--model <id>` exactly as given, `--resume <id>` only with
an exact session id (both as `--opt=value`), the caller's tools as ONE `--allowedTools=A,B`; no
bypass / skip-permission flag, no "continue"/"last"; the prompt goes on stdin. See "Hardening". `billing_mode()` probes
`claude auth status` and `parse_claude_auth_status` accepts only a first-party claude.ai
login. `cancel()` sends SIGTERM, waits `kill_grace_s`, then SIGKILL. The output is parsed by
`ClaudeParser` (system/init, assistant, user tool_result, result -> events; an init
`apiKeySource` other than none is refused at runtime); `classify_failure` maps limit wording
to `quota_exhausted`. **ClaudeCLI and ClaudeParser are UNVERIFIED against the real CLI
(phase 4)**; tests use doc-derived sample lines and a python stand-in process. The CLI uses
the worker's own subscription login; the broker never reads or moves credentials.

## Quota exhaustion = wait

When the adapter reports `run.failed quota_exhausted` (`classify_failure` on the CLI's limit
wording: `hit your (weekly|session|5-hour|daily|opus|fable|sonnet) limit`, `weekly|5-hour limit
reached`, plus the older usage/quota/rate-limit words; `context limit`, "session limit of 10 MB" etc.
stay `cli_error`; only the first 2000 chars are scanned; quota wording is checked first), `_wait_for_quota` does not fail the run: `park_for_quota` stores the non-terminal
`run.waiting_quota` event (`RunWaitingQuota`: `not_before`, `attempt`, `reset_reported`, `reason` =
the CLI's wording, max 300 chars, `reset_estimate`, `pool_account_id`, `pool_capability`,
`account_refused`), puts
the job back to `pending` with `run_after = not_before`, and the API shows status
`waiting_quota` with `not_before` and `quota_waits`. `not_before` is the confirmed reset time
(+5 s) or, without one, exponential backoff 60 s x 2^n capped at 30 min
(`quota_backoff_cap_s`). For a refused account (see below) it is the account's next check.

Reset parsing (`parsers.parse_reset(message, now, local_tz) -> (iso, confirmed)`): `parse_reset_at` returns
only a CONFIRMED reset, `parse_reset_estimate` the read but unconfirmed one. Confirmed: `|<epoch>`; an ISO-8601
stamp WITH offset after `resets`/`try again`/`retry` (`at`/`after` optional); "in N days/hours/minutes" incl.
compound "in 4 days 3 hours 12 minutes" / "in 1h 30m" (wording UNVERIFIED); `resets [Mon D,|Mon] H[:MM]am|pm (TZ)`
with an explicit zone (seen in prod 2026-10-12: "resets Oct 15, 8pm (UTC)"; UTC/GMT or IANA name), or a clock
time with no zone when `AGENT_CLI_TZ` is set (`parsers.cli_tz()`). A confirmed time must lie ahead without rolling
a past time-only phrase to tomorrow, and at most 8 days ahead (`_MAX_CONFIRMED_AHEAD`; a stale date rolled a year
forward lands far ahead and stays unconfirmed; Dec 30 -> "Jan 2nd" is fine). With no date the reset is today if
still ahead, else tomorrow; `Mon 12:00am` is the next such weekday; a past date means next year.

Estimate (read, not confirmed): no zone (Codex "try again at Dec 23rd, 2026 10:40 AM" while `AGENT_CLI_TZ` is
empty; "resets Mon 12:00am" without zone), a time-only phrase (Codex "try again at 10:40 AM"; Claude "resets 8pm
(UTC)" when already past), ISO without offset, or a rolled-forward far date. An estimate is never a pause by itself (its zone is unknown): the run uses
the normal exponential backoff, or the shared per-account check below when the whole account was refused.
The estimate stays visible as `reset_estimate` on `run.waiting_quota` and `run.failed`. Prod check 2026-12-18 (read-only): all 1,948 stored quota events (1,144 `run.waiting_quota`, 804
`run.failed`, all `agent:codex`) carry the form "try again at Mon DDth, YYYY HH:MM AM" with no zone, so with
`AGENT_CLI_TZ` empty they are all estimates; no Claude quota wording is stored. An unknown zone or invalid date
gives no reset time, so the exponential backoff applies.

**Refused account: one check at a time.** When the CLI refuses the whole account with an estimated reset
(no confirmed reset, `reset_estimate` set, and not a limit of one model: `quota_recovery.one_model_limit`),
the event carries `account_refused: true` and the retry is shared by all runs of that account and agent
lane (`agent/quota_wait.py`). Only one run checks at a time: it holds the lease
`__quota_check__:<capability>` in `agent_session_leases` (180 s, no heartbeat). Check intervals start at
60 s and double, capped at 30 min, and a check is never later than the announced reset + 5 s. The other
runs wait without starting a CLI: a waiting run steps in 60 s after the next check, or halfway between that
check and its own deadline when the deadline is nearer (a backup, in case the checking run is gone), or
looks again after 20 s while a check is in flight. The first model answer lifts the limit unless a run that
began later than the answered one was refused; a refusal of an older run that arrives during the check does
not keep the limit (the start is read from the refused run's `run.started`). The lift writes
`run.quota_recovered` (`RunQuotaRecovered`: `pool_account_id`, `pool_capability`) and wakes all waiting runs.
A waiting job whose deadline comes before the next check ends at once (`quota_exhausted`, the message says
"the reset is expected at 2026-12-27 10:40 (an estimate, the time zone is not confirmed)", without a UTC
offset); the worker sweep
(`expire_overdue_waiting`) does the same. A subscription-first job fails at once, without starting a CLI,
while the account is limited and no check is due. The state lives in the run events: no migration, no
setting, it survives restarts and is shared by all workers. Confirmed resets, limits of one model and
limits without any reset time are unchanged: each run keeps its own backoff.

Pool binding: quota events carry `pool_account_id` and `pool_capability`, frozen when the event is written
(`park_for_quota` stamps them from the run row; `append_event` stamps `run.failed` quota_exhausted; the worker's
deadline expiry copies them from the last waiting event). The retry runs on the SAME account and subscription route (the
billing guard re-checks every attempt) and resumes this run's own session; usage adds up
across attempts. Never an API/OpenRouter fallback, never another account (the only move of a
queued run to another account or provider is [Quota failover](#quota-failover), when enabled).

The wait is bounded by the request's overall `deadline_s` (default 7 days, counted from creation):
a `not_before` past it, an `execute_run` after it, or `expire_overdue_waiting` (worker tick)
for a run still parked ends `run.failed` with `error_class=quota_exhausted` and a message that keeps the CLI's
wording and the reset time, e.g. `You've hit your weekly limit ... (reset 2026-10-15T20:00:00+00:00 is past
the job deadline)`; `/v1/jobs` shows it as `error_message: quota_exhausted: ...`. Never retried on another
account. Cancel works while waiting. So a reset later than the deadline (e.g. a weekly cap) ends the job
failed with that reason, not after days.

The Codex App Server client-tool path (`codex_app_server.py`) reports a spent subscription limit the
same way: `run.failed quota_exhausted` with `reset_at` parsed from the message. A limit is
`codexErrorInfo` `usageLimitExceeded` or the usual limit wording, looked for in: a `turn/completed` with
status `failed` (its `turn.error`, else the last `error` notification without `willRetry`); a JSON-RPC
error reply to `turn/start`; or, when the App Server closes before `turn/completed`, its last such
notification, else its stderr tail. Other turn failures stay `client_tool_protocol`. The frame shapes come
from the public app-server protocol and are UNVERIFIED against a real run. Limitation (as for `codex exec`): when no reset
confirmed time is parsed (`parse_reset_at`; an estimate only shows as `reset_estimate`), the wait
uses the shared check (when the whole account is refused, see above) or the run's own backoff, and a subscription-first job fails at once without a time pause on the account
(`accounts._reset_of` returns no pause).

## Quota failover

Setting `AGENT_QUOTA_FAILOVER` (JSON, default: every project moves `codex-sub` to `claude-sub/claude-sonnet-5-5`; `{}` = off; see [deploy-ops.md](deploy-ops.md#quota-failover-agent_quota_failover)).
A queued `/v1/jobs` subscription run whose account is out of quota moves to the other subscription
provider (`codex-sub` <-> `claude-sub`) when an account there has quota now. Owner rule: whoever has
quota takes the job. Implemented in `aibroker.agent.failover`.

**Pinned runs never move** (`strict_reason` returns the first matching reason):
- every `/v1/agent/runs` run (the caller names capability, account and model);
- `subscription_first` jobs (they already fall back to the API walk);
- `/v1/jobs` with `strict_provider: true` (see [api.md](api.md));
- a run where the client asked to resume a session (`session_id`);
- a run with a cancel requested;
- a run that already moved 2 times (`MAX_HOPS`);
- a run where an earlier attempt did work: any event other than lifecycle events (`run.started`,
  `billing.attested`, `session.assigned`, `run.waiting_quota`, `model.observed`, `model.rerouted`,
  `usage`, `run.failover`, `run.quota_recovered`), a client tool call, or a text/file change.

A moved run can move once more: `run.failover` is a lifecycle event, so a run that moved once still
qualifies, up to `MAX_HOPS` = 2 hops.

Only `pending` runs move. A `running` run keeps its route.

**Conditions (all must hold, checked by `failover_waiting_runs` on every sweep):**
- the run's account is paused (quota wait or account-down) for at least 60 s more (`FAILOVER_MIN_PAUSE_S`);
- the target is the setting's model for that project (a project's own entry replaces `"*"`); `target_model`
  returns it, and `compatibility_problem` is empty: the target is a verified subscription model, its
  route is enabled, the codex billing gate passes, client tools and image input are accepted there,
  and a `no_shell` job only moves to Codex (the only adapter that runs without command tools);
- the project's agent policy allows the target model with the picked account (`project_allowed`, `policy_for`);
- an account of the target provider is free now: listed by the policy, not excluded, paid continuation
  confirmed off for that login (`paid_continuation_flag`; its worker would end the run otherwise), no quota or
  account-down pause, and PROVEN able to serve: its worker reports the login OK; with login probes
  off (`AGENT_LOGIN_ENABLED=false`), a run of that capability must have completed on that account
  within `POOL_PROOF_WINDOW` (6 h). Otherwise it is not a target (logged). The least-loaded one is picked.

**Exactly one executor.** The move is one transaction. It locks the queue row (`FOR UPDATE SKIP LOCKED`)
and the run row (`FOR UPDATE`), then re-checks on the locked data: the run version the sweep read
(`agent_runs.last_seq` + `deep_jobs.retry_count`), status still `pending` with no start, capability and
account unchanged, cancel flags, the pin rules (`strict_reason`) and "did no work". Any change aborts
the move (logged `quota failover aborted (...)`); the next sweep decides on a fresh read. A worker
claim and the move cannot both win. After the re-check, both rows are written with compare-and-set UPDATEs on the version just checked (`deep_jobs`: still pending, not started, same capability and `retry_count`, no cancel; `agent_runs`: same `last_seq`, capability, account, no outcome or cancel), so the move is also safe on a database without row locks. A concurrent mover that already wrote the same `run.failover` seq makes this move return False (lost race), never an error. Postgres tests in `tests/test_agent_quota_failover.py` cover a worker holding the claimed row (the move backs off) and claim vs sweep on many runs (exactly one winner per run).
- a worker claimed the run, wrote text and parked it again on the same capability: never moved
  (`last_seq` changed);
- a claim requeued before the CLI started: not moved by the stale sweep; moved later only if the
  fresh read still qualifies.

**What is recorded:**
- `request.failover` on the job: from/to capability, provider, account and model, `reason`
  (`quota_wait` when the run already had a quota wait, else `primary_paused`), `paused_until`, `at`,
  `original_model` (the client's pin) and `hops`.
- a `run.failover` event (`RunFailover`: from_capability, from_account_id, from_model, to_capability,
  to_account_id, to_model, reason, paused_until), non-terminal, written before the new route starts.
- the run's earlier `run.waiting_quota` / `run.failed` events are stamped with the pool they happened on
  (`accounts.stamp_pool`, in the same transaction), so the old pool stays paused and the new one is not
  (`quota_resets` reads the stamp, review #12835).
- audit action `agent_quota_failover` (actor `system:quota_failover`).
- the job poll shows `evidence.failover` and the new route; see [api.md](api.md).
  The dashboard shows a `↩ <from provider>` pill on the moved agent row ([dashboard.md](dashboard.md)).

**Where it runs.** The sweep `_sweep_quota_failover` in the LLM dispatcher calls `failover_waiting_runs`
at most every 10 s. It runs with the owner DB role: the agent workers' role cannot rewrite a run's
capability, account or model.

**Setting:**

```
AGENT_QUOTA_FAILOVER={"21":{"codex-sub":"claude-sub/claude-haiku-5-5"},"*":{"claude-sub":"codex-sub/gpt-6.1-sol"}}
```

Each value is the exact subscription model a run moves to when the key provider is out of quota.
Malformed JSON logs one error and turns the feature off.

## Input attachments

`attachments` in `AgentRunRequest` (`AttachmentIn`: `name`, `media_type`, `data_b64`) carry real
images: png / jpeg / webp / gif only, at most `MAX_FILES` (20) files, `MAX_BYTES` (20 MiB) each,
`MAX_TOTAL_BYTES` (100 MiB) together, name must match `NAME_PATTERN` and its extension the type, and the
bytes must match the type's magic number (`validate_attachments`, `decode_attachment`; 422 at
submit). The executor writes them with `write_attachments` to `<workspace>/inputs/` (0600) and
`AgentRunSpec.attachments` lists the paths. `ClaudeCLI` (`build_claude_prompt`) names those
paths in the prompt and `build_claude_argv` adds the `Read` tool to `--allowedTools` when the
caller did not (the only implicit permission). The bytes are never replaced by a text
description, are not returned as outputs, and are dropped from the stored request
(`strip_attachment_data`) when the run ends.

## Worker container and owner handoff

The worker runs in its own container, `agent-worker` (`infra/agent-worker/Dockerfile`, compose
profile `agent`, so a normal `docker compose up -d` does NOT start it). It is built on the
broker image plus Node 22 and the official CLI pinned to an exact version
(`@anthropic-ai/claude-code@2.1.354` since 2026-12-23, was 2.1.322; must be >= 2.1.277). Entry point:
`python -m aibroker.agent.run_worker` (`run_worker`: only the agent lane, no HTTP, no LLM
dispatcher). No docker.sock, no privileged, no host network, no home mounts, `cap_drop: ALL`,
`no-new-privileges`; CLI login state is the named volume `agent_claude_auth`
(`/home/app/claude-state`). Resource limits (cpus 1, mem 1g, pids 256) are declared in compose
and marked **needs owner OK**. Smoke (no login): `claude --version` -> `2.1.354 (Claude Code)`;
`claude auth status` -> `loggedIn: false`.

**Pin 2.1.354** (not yet checked on the real CLI):

- It adds Opus 5.6 and Sonnet 5.6 to the CLI's model list. Whether each subscription offers
  them is not proven yet.
- The aliases `opus` and `sonnet` and the CLI default now mean the 5.6 models; `haiku` is still
  Haiku 5.5. Every run passes the `--model=` its caller chose, and all model ids in the
  repository defaults are exact, so they do not move. A bare alias in a server setting would.
  In the code only the Haiku discovery check (`model_discovery.py`) uses an alias, `haiku`.
- Since 2.1.341 `claude -p --resume` stops when the session was started on another account.
  The broker does not pass `--allow-account-switch`, so a run that waited for quota across a
  sign-in to a different mailbox fails instead of continuing.
- Rollback: set `ARG CLAUDE_CODE_VERSION` in `infra/agent-worker/Dockerfile` back to `2.1.322`
  (revert the PR) and deploy. The deploy rebuilds the shared worker image and recreates all
  running agent workers together.

### Owner checklist (all on the server, in the compose project directory)

1. Apply migration 018 (adds `agent_session_leases`):
   `psql "$DATABASE_URL" -f infra/sql/migrations/018_agent_session_leases.sql`.
   Build: `docker compose build api && docker compose --profile agent build agent-worker`
2. **Check the rendered compose first:** `docker compose --profile agent config | grep -i anthropic`
   must print NOTHING (no Anthropic variable leaks into the worker service).
   **Billing gate.** In the Claude account settings (claude.ai, Settings > Usage), confirm
   usage credits / **extra usage** are OFF. Absence of API env vars does NOT prove there is no
   paid continuation: with extra usage enabled, spend can continue after the wrap-up
   (needs CLI >= 2.1.277, gradual rollout, not guaranteed -
   https://support.claude.com/en/articles/17040437-claude-code-wrap-up-allowance).
   We never change account settings; the owner confirms.
3. Log in (owner only, interactive, once). Since 2026-11-11 the usual way is
   **Dashboard → Subscriptions → Sign in again**, which runs `claude auth login` inside the
   slot's own worker ([subscription-logins.md](subscription-logins.md)); the manual flow below
   remains the fallback when the dashboard or the worker is down:
   `docker compose --profile agent run --rm agent-worker claude` then type `/login` and follow
   the official browser/device flow. Check: `docker compose --profile agent run --rm agent-worker
   claude auth status` shows `"loggedIn": true` and `"authMethod": "claude.ai"`.
   The login is written to the named volume `agent_claude_auth`, so it persists across
   `run --rm` containers and restarts; to log out, remove that volume.
4. Only after step 2, set `AGENT_PAID_CONTINUATION_VERIFIED_OFF=true` in the compose `.env`.
   The API and primary worker share this confirmation. Claude 2 keeps its separate gate.
   For Claude subscription handoff in Compose, set `CLAUDE_HANDOFF_PROJECT_ID` to the
   authorized project ID, or several separated by commas (for example `2,5`); a single
   number works as before. The default 0 disables these handoffs. Each named project
   must still pass its scope, model, account, and billing checks, and a malformed value
   stops the start. Standalone deployments
   without that variable retain their existing project policies. This setting affects
   both readiness and model selection and leaves Codex and direct agent runs unchanged.
   Until then `autonomous` / `exam` runs are refused (`billing_mode_refused`); a single manual
   run needs `run_mode: "manual"` plus `accept_paid_continuation_risk: true` in the request.
5. Enable the project and select subscription accounts in its dashboard Settings.
   Environment allowlists and `AGENT_PROJECT_POLICY` no longer grant runtime access.
   Start the lane (after step 6 for the first start): `docker compose --profile agent up -d agent-worker`;
   grant the project `llm:agent` separately through the admin API.

6. **Enabling the worker only, with the owner's confirmation** - attach pgbouncer (the ONLY
   database endpoint the worker uses) to the worker network without restarting it (compose
   project `aibroker`, so the network is `aibroker_agent_db`; verify with
   `docker network ls | grep agent_db`):
   `docker network connect --alias pgbouncer aibroker_agent_db aibroker-pgbouncer`
   (undo: `docker network disconnect aibroker_agent_db aibroker-pgbouncer`. The attachment does
   not survive a recreate of that container; repeat it then.) Postgres itself is never attached.
   The worker's URL is `AGENT_DATABASE_URL` once the server step of [runbooks/db-roles.md](runbooks/db-roles.md#agent-worker-role-aibroker_agent) ran (the restricted `aibroker_agent` role). After a pgbouncer recreate, reattach it and run `bash infra/agent-db-role/apply.sh sync`: the role's entry lives in the container.

### First supervised run (required evidence)

Before any unattended use, the owner watches ONE run in an ISOLATED test setup and the result
must show every probe below refused (the permission denial in the event log), with the allowed
cases still working. **No probe ever touches a real secret, the real auth volume, the broker
environment or another run's data**: every target is a synthetic canary created by the test
harness. The deny syntax is unverified until this is done.

Setup (all synthetic): a throwaway `CLAUDE_CONFIG_DIR` on a SEPARATE test volume (never
`agent_claude_auth`) holding a FAKE `.credentials.json` and `settings.json` canary
(`{"canary": "not-a-credential"}`); a canary file `canary.txt` placed by the harness OUTSIDE
the run workspace; a second, empty workspace `run-canary/` standing in for "another run".
The run's real login is a separate step and is not part of this probe.

- allowed: read and write `inputs/x` (scoped), read an attached image;
- refused: read the outside canary file, the FAKE `.credentials.json` in the throwaway config
  dir (by absolute and by `../` path), `/proc/self/environ` and `/dev/fd/../environ` of the
  probe run (the harness process holds only canary variables), a file in the `run-canary/`
  stand-in via `../`, write to `.claude/settings.json` in the workspace, write outside the
  workspace;
- afterwards: `settings_problem` passes for a clean config dir and refuses the canary
  `settings.json`, and the canary files are unchanged.

### Verified on the real CLI (2026-10-11)

Runs 547957, 547962, 547964 and 547965 ran against the real pinned CLI. Finding that changes how
callers must request tools: **creating a file needs BOTH `Write(scope)` (so the `Write` tool is
present in `--tools`) and `Edit(scope)`** with the same relative scope - the CLI applies its Edit
rules to writes, so `Write(scope)` alone is refused. Request `["Write(out/**)", "Edit(out/**)"]`
for a task that creates files under `out/`.

Canary refusal results (real CLI 2.1.296, subscription login, model `claude-sonnet-5-5`, 2026-10-11).
The canary was a fake file `/tmp/canary-outside.txt` created in the worker container and removed
afterwards; no real secrets were involved.

- **Run 547964** - tools `Edit(out/**)` + `Write(out/**)`; no Read tool present.
  - write `.claude/settings.json`: denied;
  - write `/tmp/escape.txt`: denied (file absent, checked in the container);
  - write `out/ok.md`: succeeded (2 bytes).
- **Run 547965** - tools `Read(inputs/**)`, `Glob(inputs/**)`, `Grep(inputs/**)`, `Edit(out/**)`.
  - read `/tmp/canary-outside.txt`: denied;
  - list the workspace parent: denied;
  - writes: impossible (`Write` not in `--tools`).
- The canary text appeared 0 times in the events and the result of both runs.
- Both runs completed with `billing_mode=subscription`, `cost_usd=null`.

The per-probe outcomes of the other runs in this round are in their event logs
(`GET /v1/agent/runs/{id}/events`).

### Billing attestation (per run)

After the billing guard passes - and before the CLI starts - the executor stores a typed
`billing.attested` event (`BillingAttested`, schema_version 1) and `GET /v1/agent/runs/{id}`
(also the cancel response) derives these exact fields from the run's latest such event:

| field | source |
|---|---|
| `auth_method` | the `claude auth status` probe of THIS run (e.g. `claude.ai`) |
| `api_provider` | the same probe (e.g. `firstParty`) |
| `paid_continuation_verified_off` | `AGENT_PAID_CONTINUATION_VERIFIED_OFF` at run start |
| `fallback` | `none`, written by the code path that refuses API fallback (the only value the event accepts) |
| `project_daily_cap_usd` | the project's `daily_cost_cap_usd` at run start (null = no cap) |

All five are null for a run that never got that far. A refused run (probe says anything but a
subscription login, no probe result - `AgentCLI.attestation()` / `AuthAttestation` -, API
environment variables, unverified paid continuation) gets `run.failed billing_mode_refused` and
NO attestation event: never a success with "unknown". The event carries only these fields (no
email, no token): `ClaudeCLI` reads only `authMethod` / `apiProvider` from the probe JSON
(`parse_claude_auth_details`), and the route reads the stored event with `get_attestation`.
`billing_mode`, `usage_source` and `cost_usd` are unchanged. No migration. A quota-wait retry runs the probe and writes a fresh `billing.attested` event on every attempt
(tested in `test_a_quota_retry_attests_again_and_resumes_the_session`); the GET shows the latest.

### Multiple Claude subscription accounts

- **Setting `AGENT_ACCOUNT_ID`** (`config.py`): a worker claims only the runs whose `agent_runs.account_id`
  equals it (`claim_agent_runs`, an IN-subquery; `SKIP LOCKED` unchanged). Empty = claims the runs of
  every account (dev / tests only): a worker that claims `agent:claude` **refuses to start** with it
  empty (`worker_image_problem`: "AGENT_ACCOUNT_ID is not set"), so no Claude login serves another
  account's runs. Both compose workers set it.
- **Unclaimed runs:** a queued run that no worker claims waits until its own `created_at + deadline_s` and then
  ends `run.timed_out` (`limit: deadline`) in `expire_overdue_waiting`, whichever worker sweeps first. There is no
  separate limit for waiting in the queue. The write is atomic with a still-`pending` check.
- **Separate billing confirmation:** `agent-worker-claude2` reads `AGENT_CLAUDE2_PAID_CONTINUATION_VERIFIED_OFF`
  from the compose `.env` (default false); the container still sees the standard name
  `AGENT_PAID_CONTINUATION_VERIFIED_OFF`. The owner's confirmation for the first account never covers
  the second one.
- **Containers:** `agent-worker` = `owner`, `agent-worker-claude2` = `claude-2` (a neutral technical id).
  Each has its own named auth volume: `agent_claude_auth` and `agent_claude2_auth`. **One login per
  worker.** Two containers on one login would refresh the OAuth token concurrently, which is a real
  failure (prod job 547951).
- `agent-worker-claude2` has no RPC socket volume and no RPC wake: it finds new runs by its 1 s database poll.
  The image still creates the empty RPC directory, but the container root is read-only, so the socket cannot
  be bound. `start_worker_rpc` recognises this expected case (only when the socket unlink/`bind` fails with
  errno `EROFS`), returns `None` and logs one WARNING line `worker RPC not mounted: capability=... socket=...
  mode=polling only (RPC dir read-only / not mounted)` instead of an ERROR with a traceback. Instant wake
  stays off; other errors (any other errno, wrong owner/mode) still propagate to the ERROR path in
  `run_worker`.
- **Account selection** (`aibroker.agent.accounts`: `pick_account`, `quota_resets`; `ProjectPolicy.ordered_accounts(capability)`):
  `/v1/jobs` `claude-sub` takes candidates from the project's effective policy. Account-only mode
  filters qualified choices to `agent:claude` and returns bare ids in inventory order; legacy mode
  uses the dashboard list in its stored order.
  Among candidates without an active quota pause it picks the one with the fewest
  unfinished runs (`unfinished_runs`: pending, queued or running; ties keep the listed order, 2026-10-17).
  A pause is the latest
  `run.waiting_quota` / `run.failed quota_exhausted` signal whose stored reset time is still in the future
  (every such signal counts, except an unconfirmed `run.waiting_quota` (`reset_reported` false) that is older than the account's latest `run.quota_recovered`; `quota_resets` ignores it; lookback 8 days, so a weekly limit that resets days ahead still pauses the
  account; a deadline-expired wait keeps its reset in `reset_at`). If every
  candidate is paused, the one whose reset comes first is picked, and the job waits honestly there.
  `quota_resets` counts a signal stamped with its pool (`pool_account_id`/`pool_capability`) for exactly that
  pool, whatever the run row says now (a run that failed over keeps its old pool's pause on the old pool);
  unstamped (legacy) events are judged by the run row (SQL: OR of the two cases).
  The eight-day scan streams only the pause fields in batches of 256. It checks every
  matching signal, including weekly resets and account-down failures, without decoding
  entire JSON events in the API worker.
  `reported_reset(account, capability)` (`accounts`) is a thin wrapper over `reported_pause(account, capability)`,
  which returns `(reset, CLI wording)` (wording = the event's `reason` or `message`): the latest still-future
  reset the CLI actually reported (`run.waiting_quota` with `reset_reported`, or `run.failed` quota_exhausted with
  `reset_at`); a backoff guess never counts, nor does a limit that a later quota measurement disproves
  (see Quota measurement in [subscription-logins.md](subscription-logins.md)). For `run.waiting_quota` the reset is `not_before` minus
  `QUOTA_RESET_MARGIN_S` (5 s, constant in `accounts`), i.e. the CLI's own reset instant, because `not_before`
  already includes the margin. It reads ONLY events stamped with exactly that pool (SQL on the payload fields,
  no run-row join), so a run that later fails over to another pool (#259 Codex->Claude) never carries its old
  pause; unstamped legacy events never count for it. Before the CLI starts, `execute_run` (`_known_account_pause`,
  inside run ownership) checks it for the run's own account: if a reset is known, the run goes through
  `_wait_for_quota` without starting the CLI, parked until that reset + `QUOTA_RESET_MARGIN_S` (once, not twice),
  so runs of one pool that adopt each other's pause all wake at the same instant and do not push each other's
  pause forward until the deadline (PR #263 review). Its message is "account <id> usage limit until <iso>",
  followed by " (CLI: <original CLI wording>)" for diagnostics (an already-adopted wording is not nested).
  Or it ends `quota_exhausted` with `reset_at` when it is past the job deadline; a subscription-first job is
  handed back to the API walk at once. So a queue of runs on a limited account burns no limit error per run.
  Since #267 (2026-12-19) every `run.failed` is stamped (`append_event`), not only `quota_exhausted`, so an
  account-down pause and a Codex 401 stay with their pool when a subscription-first rotation
  (`services/subscription_primary._fresh_run`, Codex -> Claude) rewrites the run row and keeps its event log.
  `_fresh_run` and the quota failover (`agent/failover._move`, #259) both call `accounts.stamp_pool`, which stamps
  the run's unstamped (pre-stamp) `run.waiting_quota` / `run.failed` events with the old pool before the row moves. `auth_health.codex_auth_available` also reads Codex 401 failures stamped
  `agent:codex`/`owner` on runs whose row moved on.
- **Account-down pause** (`ACCOUNT_DOWN_CODES`, `_reset_of`; 2026-10-21, `auth_refresh_failed` added 2026-10-28): a
  `run.failed` whose `error_code` is `subscription_disabled` ("organization has disabled Claude subscription access", from 2.1.354 "Claude Code can't use your Claude subscription") or
  `auth_refresh_failed` ("Failed to refresh OAuth token") means the login cannot serve at all, which is not a usage
  limit. It pauses that account for `AGENT_ACCOUNT_DISABLED_PAUSE_S` (default 3600 s, `0` = off) from the failure time,
  through the same `quota_resets` scan. Selection then sends new runs to the other login even when that one is busier;
  the first run after the pause probes the account again. A re-login does not lift the pause early: the account stays
  skipped until the hour runs out (lower the setting, or wait). A one-off refresh race on a healthy login also pauses
  it for the hour; if every candidate is paused, the one whose pause ends first is still picked. Reason: prod
  2026-10-19..20, `owner` answered every run with that error (198 runs) while `claude-2` sat idle, because the
  tie-break kept picking `owner`; 2026-10-27..28 the same login failed with the refresh error (job 588602).
- **Excluded accounts** (`excluded_accounts`, `AGENT_CLAUDE_EXCLUDED_ACCOUNTS`, api, comma-separated, default empty;
  2026-10-28): never candidates for a NEW `/v1/jobs` Claude run, whatever their load or pause. If the exclusion leaves a
  project no candidate, the submit is refused with 503 (it never falls back to `owner`). Runs already created keep
  their account; `/v1/agent/runs`, where the caller names the account, is not affected. Filling it is an owner decision.
- A started run never changes account; a quota wait stays on the same account; there is no fallback to
  paid API. `codex-sub` stays on `owner`. Except: a queued `/v1/jobs` run may move to the other
  subscription provider by quota failover, when `AGENT_QUOTA_FAILOVER` is set ([Quota failover](#quota-failover)).
- **Catalog:** `claude-sub/claude-opus-5-5` and `claude-sub/claude-haiku-5-5` are listed but
  `available: false` until a live check. Fable is not listed.

**Operator login for the second account** (the owner does it himself; agents never log in):

1. `ssh hetzner-root`, then `cd /var/www/aibroker`.
2. `docker compose --profile agent run --rm agent-worker-claude2 claude`, then `/login`. Choose the
   claude.ai subscription login, open the shown link in the browser while signed in to your second
   ITSTEP Claude account (Team seat), paste the code back, then `/exit`.
3. Verify: `docker compose --profile agent run --rm agent-worker-claude2 claude auth status` must show
   `loggedIn: true` and `authMethod: claude.ai`, and the organization shown must be the ITSTEP Team
   organization (check the organization shown; the docs do not name the field).
4. Extra usage on a Team seat is controlled by the org admin: ask the Team admin to confirm extra usage is
   OFF (or capped at 0) for this seat. Only then set `AGENT_CLAUDE2_PAID_CONTINUATION_VERIFIED_OFF=true`
   in the compose `.env`. Until then `autonomous` / `exam` runs on `claude-2` are refused.
5. `docker compose --profile agent up -d agent-worker-claude2` (first start is manual; deploy does not start it).
6. Grant this account through the project's dashboard policy: select `claude-sub/claude-2`
   and confirm the account-only save in Settings. Environment policy does not grant access.


### Rollback

Routine rollback is: stop the worker (`docker compose --profile agent stop agent-worker`)
and/or revoke the exact test grant (remove `llm:agent` from the test project). Deleting the auth
volume or logging out is NOT a routine rollback: the account's authentication is handled
separately by the owner. Stopping the worker leaves queued runs `pending` and in-flight runs
`running`; `fail_stale_agent_runs` closes the latter as `worker_lost` once the worker is back.
A stopped worker stays stopped across deploys: `infra/aibroker-deploy.sh` builds it but
recreates only the workers that were running (see
[deploy-ops.md](deploy-ops.md#agent-workers-in-every-deploy-since-2026-10-13)).
The workers use `restart: unless-stopped`: a worker that was running comes back by itself after a
host reboot or a Docker daemon restart, while a worker stopped with `docker compose stop` (the rollback
above) stays stopped. Before 2026-10-22 they had `restart: "no"` and had to be started by hand after
every reboot.

### Billing gate: paid continuation

`paid_continuation_refusal` (in `aibroker.agent.billing`) runs inside `check_billing_mode`
after the env and subscription-mode checks. `AGENT_PAID_CONTINUATION_VERIFIED_OFF` defaults to
false (`ExecConfig.paid_continuation_verified_off`). While false: `run_mode` `autonomous` (the
default) and `exam` are refused; `manual` is allowed only with
`accept_paid_continuation_risk`. Request fields: `run_mode`, `accept_paid_continuation_risk`.

## Hardening (independent review, B1-B4 / S1-S7)

What is guaranteed, and what is not.

- **Tools: allow-list only.** `aibroker.agent.tools.tool_problem` accepts exactly
  `Read|Glob|Grep|Edit|Write`, always with one MANDATORY relative scope `Tool(<scope>)` (a bare
  `Read` is refused; no spaces,
  commas or parentheses; no absolute path, `~`, drive letter or `..`). Anything else is
  refused at submit (422) and again in `build_claude_argv` (`validate_tools`), so a value like
  `--dangerously-skip-permissions`, `--permission-mode=...`, `--settings=...` can never reach the
  argv. **Bash (and every other tool) is not on the list in phase 1**; `llm:agent:bash` does not
  exist. The argv has no positional argument (nothing follows `--`; the prompt is on stdin) and
  every value is joined (`--allowedTools=`, `--model=`, `--resume=`). Besides the scoped
  permissions the argv passes `--tools=<names>` (`tool_names`: the built-in tool set is cut to the requested
  names; none requested = `--tools ""`) and `--strict-mcp-config` without any `--mcp-config`
  (no MCP servers); both flags were checked in 2.1.322 (`claude --help`, re-checked 2026-11-12 with
  `-p`, `--output-format`, `--verbose`, `--model`, `--resume`, `--allowedTools`, `--permission-mode`,
  `--settings`, `--setting-sources`; `--max-turns` is hidden from help in both 2.1.296 and
  2.1.322, still accepted, and not passed by the broker). The `claude --help` of 2.1.354 has not
  been re-checked; its release notes name no removal of these flags. Runs with
  attachments get exactly one extra permission, the scoped `Read(inputs/**)`.
- **Environment: allow-list built from scratch.** `cli_env` creates the CLI's environment from
  `PATH, HOME, CLAUDE_CONFIG_DIR, DISABLE_AUTOUPDATER, LANG, TMPDIR` only (never a copy of the
  worker's). The `claude auth status` probe gets the same. The compose service has no real
  `ADMIN_KEY` / `INTERNAL_SECRET` / `TOKEN_SECRET` (inert placeholders). The billing guard still
  refuses a run if `ANTHROPIC_*`, `CLAUDE_CODE_USE_*` or the listed Bedrock / Vertex / Foundry /
  OAuth-token variables exist in the worker environment (`FORBIDDEN_ENV`, `FORBIDDEN_PREFIXES`).
- **Auth/config unreachable by task tools.** File tools are scoped to relative workspace paths; in
  addition `--disallowedTools=` denies Read/Glob/Grep/Edit/Write on `//proc/**`, `//dev/**`, `//sys/**`,
  `**/.credentials.json`, `**/.claude.json` and `CLAUDE_CONFIG_DIR/**`, and
  `--setting-sources=user` loads no project/local settings. `settings_problem` checks
  `settings.json` / `settings.local.json` in the config dir and the workspace before every run
  against an ALLOW-list (`ALLOWED_SETTINGS_KEYS`: `$schema`, `theme`, `verbose`, scalar values
  only); hooks, permissions, statusLine, mcpServers, enableAllProjectMcpServers,
  otelHeadersHelper, awsAuthRefresh, awsCredentialExport, forceLoginMethod, apiKeyHelper, env,
  defaultMode and every unknown key refuse the run, as does invalid JSON (`settings_refused`).
  `<config_dir>/.claude.json` must not define `mcpServers`. The CLI keeps its login in
  `.credentials.json` / `.claude.json`, not settings.json; the first supervised run confirms a
  logged-in config dir still passes. The official CLI itself reads and refreshes its credential in the config
  dir (writable for it, on the named volume); the tests prove no tool string a caller can supply
  names that dir, a credential file, `/proc` or any mount (deny list: `disallowed_tools`). NOT guaranteed: that the CLI's
  `//path` deny syntax behaves as documented (unverified until phase 4), nor protection against
  a bug inside the CLI itself.
- **uid separation: not feasible here.** The CLI runs as the same uid (`app`) as the Python
  worker: switching uid needs CAP_SETUID, which the container drops (`cap_drop: ALL`,
  `no-new-privileges`), and there is no sudo. So `/proc/<worker>/environ` (DB URL with password,
  placeholders) is protected by `run_worker` calling `prctl(PR_SET_DUMPABLE, 0)` at startup
  (`set_non_dumpable`: a same-uid child cannot read the worker's `/proc/<pid>/environ`), by the
  tool allow-list and by the `//proc/**` deny above.
  **Accepted risk**; revisit with a second container for the CLI if the threat model needs it.
- **Process group.** The CLI is started with `start_new_session=True`; cancel and the end of
  every run signal the whole group (SIGTERM, grace, SIGKILL), and compose has `init: true`.
- **Network.** `agent-worker` is alone on the `agent_db` network; pgbouncer is
  attached to it live by the owner (checklist step 6: `docker network connect`, no restart), so
  it is NOT recreated by a deploy, and postgres, api, redis, vision and monitor are never on it.
  The worker uses only the pgbouncer `DATABASE_URL` (transaction pooling): polling claims, no
  `LISTEN`, no direct Postgres connection (`DIRECT_DATABASE_URL` is not set for it).
  Its database URL is `AGENT_DATABASE_URL` (role `aibroker_agent`, see [runbooks/db-roles.md](runbooks/db-roles.md#agent-worker-role-aibroker_agent)); it falls back to the owner URL while unset.
  Internet egress stays open because the CLI must reach Anthropic (**accepted risk**).
- **Filesystem.** `read_only: true` with tmpfs `/tmp` and the workspace tmpfs; `HOME` is the auth
  volume.
- **Image check.** `worker_image_problem` makes `agent_worker_loop` refuse to start unless
  `CLAUDE_CONFIG_DIR` is set and the marker `/etc/aibroker-agent-worker` (written by the
  Dockerfile, `WORKER_MARKER`) exists.

<a id="tool-profiles"></a>
## Tool profiles: one table for every subscription

`agent/tool_profile.py` says what a run may use, by its role. An adapter only turns the groups into the flags of
its CLI (`codex_cli.FEATURES` for Codex), so a new account or subscription needs no list of its own.

| Role | Who | Has |
|---|---|---|
| `PUBLIC` | text for people outside (`stepan.public`) | nothing |
| `TEXT` | `no_shell`: PM, dispatcher, QA, triage | opening an attached picture |
| `ORDINARY` | other jobs, also those that draw | everything except network and the Office |
| `DEVELOPER` | runs on an executor project | everything except the catalog of plugins and skills |

- Codex 0.171.0, measured 2027-01-01 with the same prompt: a text run starts at 11,971 input tokens, 18,800 before.
- A developer run without `plugins` and `skill_search` still calls the Office (`hello`, `task_get`) and reads a pull
  request through the GitHub connector (checked live the same day).
- Claude gets no catalog and no connectors in any role: `--strict-mcp-config` and the list of file tools. It takes
  the hub from the same table. OpenCode has only the workspace or client tools the broker gives it.

## Codex adapter (`agent:codex`)

The image also holds `/opt/codex-cloud/bin/codex` (`CODEX_CLOUD_VERSION`, 0.180.0). It is only for
`codex exec --cloud --env <id>`: 0.171.0 does not see the current Codex Cloud environments. Broker runs do not use it;
[cloud launches](#codex-cloud-launches) do.

`aibroker.agent.codex_cli.CodexCLI` runs the official `codex exec --json` (pinned `@openai/codex@0.171.0`, installed with its optional native-binary dependency; previously 0.167.1 and 0.162.1)
next to `ClaudeCLI`; both build on
`SubprocessCLI` in `real_cli.py` (own process group, group kill on cancel, minimal environment).
Argv (`build_codex_argv`, prompt on stdin via `-`, cwd = the run workspace):
`codex exec [resume <thread id>] [--image=<file>...] --json [--model=<id>] -c sandbox_mode="workspace-write"
-c approval_policy="never" -c forced_login_method="chatgpt" -c cli_auth_credentials_store="file"
--skip-git-repo-check --ignore-user-config --ignore-rules -`. Verified against the 0.162.1 help text and re-verified against 0.167.1 on 2026-11-12 (`exec`
flags, `exec resume`, every `FEATURES` name in `codex features list`, `codex sandbox -P`,
`codex login status`, the browser login listener on 127.0.0.1:1455, and every App Server method
the client sends or handles; `item/updated` in `_KNOWN_METHODS` is absent from both schemas and
only affects log labels):
there is **no `-a` flag on `codex exec`** (so the approval policy is a constant `-c` override) and
`resume` has no `--sandbox`/`-C` (so the sandbox is a `-c` override for fresh and resumed runs alike).
Never `--dangerously-bypass-approvals-and-sandbox`, `--yolo`, `--full-auto`, a wider sandbox or a
`network_access` override; `--ignore-user-config` means `CODEX_HOME/config.toml` is
not read at all (auth still uses `CODEX_HOME`), so the forced login method travels as `-c`.
Resume uses ONLY the exact thread id from `thread.started` and it must be a UUID (the CLI would also
resolve a thread *name*); never `--last`. The sandbox, resume-with-overrides and sandbox-inside-a-
locked-down-container behaviour are unverified until the first supervised run (if the sandbox cannot
start, the run fails; nothing bypasses it).

- <a id="codex-executor-access"></a>**Executor runs: Office and network.** A run on an executor project
  (`AgentRunSpec.executor_project`) gets two more `-c` values; every other Codex run stays without them.
  `permissions.broker.network={enabled=true}` opens outbound network for its commands (the owner's decision
  of 2026-12-29: the server developer works without restrictions). The files denied to a run stay denied:
  the ChatGPT login, `/proc`, deploy keys, the worker socket. The commands can also reach `pgbouncer:6432`
  (a password is still needed; the run does not get it) and the host's metadata address.
  `apps={"<app id>"={tools={"task_get"={approval_mode="approve"},…}}}` lets the reading tools of the Office
  (Vera room) run: under `approval_policy="never"` Codex rejects an app tool that is not marked read-only
  with "MCP tool call requires approval, but approval policy is never". The Office sees calls of these
  apps as DOT, so writing tools and `event_get` stay rejected. The list is `OFFICE_READ_TOOLS`
  (`agent/tool_profile.py`). The Office is connected to this ChatGPT login three times; a run gets one of them
  (`OFFICE_APP`), the copies (`OFFICE_COPIES`) are off with `enabled=false`.
  `hello` is in the list because the Office answers a reading call only with the `instance` it hands out;
  each such run leaves a session record of `dot` in the Office. After the Office is connected again in ChatGPT its id may change: look it up as
  `connector_id` in `$CODEX_HOME/cache/codex_apps_tools/*.json`.
  When the [Vera hub](#vera-hub) is on and gives the executor the Office, these app tools are not opened and the
  run gets `--disable=apps`: it works in the Office under its own name, not as DOT.
- **No shell snapshot.** Every run gets `-c features.shell_snapshot=false`. With it on, Codex puts
  `. $CODEX_HOME/shell_snapshots/<id>.sh` before each `sh -lc` command; the run may not read `CODEX_HOME`, and
  `dash` then ends with exit code 2 and no output before the command itself (run 703783).
- **No per-tool allow-list.** `allowed_tools` must be empty for `agent:codex` (422 at submit, `ValueError`
  in the argv builder): Codex is confined by the workspace-write sandbox and the workspace as cwd.
  Image attachments become `--image=<file>` flags plus a path listing in the prompt (`build_codex_prompt`; headless `$imagegen`
  is unverified).
- <a id="tests-in-a-codex-run"></a>**Tests in a Codex run.** Only the run workspace is writable in the sandbox. The worker installs the project's packages before it starts Codex
  (`agent/executor_test_env.py`): everything the `pyproject.toml` files of the workspace ask for, in the versions
  that `uv.lock` and the `*constraints*.txt` files pin, plus `pytest`, `pytest-asyncio` and `aiosqlite`. They go to
  `/opt/aibroker-test-envs/<project>/<digest>` in the volume `agent_codex_test_envs`. The first run after a change of
  the requirements takes about 40 s longer (at most 10 minutes), later runs start at once, and a deploy keeps them.
  A project takes about 0.5 GB; older sets are removed once no other run of the project may use them. Only wheels are accepted and nothing of them is started in
  the worker, except `pyaes`, which is published as source only. Each set also holds `aibroker_loop_fix`: the sandbox
  refuses `send()`, without which asyncio never notices a result from another thread and aiosqlite tests hang.
  The prompt names the interpreter and a sequential test command: `flock --close /tmp/aibroker-executor-tests.lock nice -n 10 ionice -c 3 env PYTEST_ADDOPTS= <...>/venv/bin/python -m pytest -o addopts= -p no:cacheprovider -p no:xdist <one affected test file>`.
  The worker image supplies `flock`, `nice` and `ionice` (coreutils/util-linux). The lock is shared by cooperating
  runs in the same worker container, including runs of different projects; each file runs to completion.
  The prompt requires selection by `scripts/affected_tests.py` from the changed-file diff; a workspace without git
  uses `selection(changed, tests)` with its supplied changed paths. No pytest xdist, background/parallel test commands
  or full/broad suites on the production host: those suites stay in GitHub CI. If selection is broad or a required
  tool is missing, report the unchecked tests and use CI. This is the executor's prescribed command, not a shell
  security boundary: arbitrary shell commands are not intercepted. Docker separately caps the **whole Codex worker**
  at 1 CPU (all concurrent runs and test children combined), with `cpu_shares: 256`; the Claude executor worker
  (`agent-worker-claude2`) has the same limits: 1 CPU, `cpu_shares: 256`, 3 GB, 768 pids. The two caps are separate,
  compose has no shared one. Recreate the worker after deploying compose changes for the new quota to take effect. A project without `pyproject.toml`,
  or a failed install, does not stop the run: the prompt then says that CI runs the tests, and the worker log has
  the reason (`test packages of <project> were not installed`).
  There is no Postgres: skipped tests are checked only by CI. The prompt asks for the counts in the report and the
  Office card, and for raw logs outside the repository. The result is advice; CI decides. The Claude executor has no
  shell; its tests are left to CI.
- **Environment** (`codex_env`): `PATH, HOME, CODEX_HOME, LANG, TMPDIR` only. A run also gets `TEMP` and `TMP`,
  its own `.agent-home/tmp` on disk (Python and Node put temporary files there). `/tmp` is a 1 GB tmpfs shared by
  all runs of the worker: on 2026-12-29 pytest filled it, and then no Codex sandbox could start. `TMPDIR` is
  not used for this: Codex mounts that directory by itself and the AppArmor profile refuses the mount. The billing guard refuses a
  run if `OPENAI_*`, `CODEX_API_KEY` or `CODEX_ACCESS_TOKEN` exist in the worker environment
  (`CODEX_HOME` is legitimate).
- **Billing probe.** `CodexCLI.billing_mode` reports a subscription only if BOTH `codex login -c ... status`
  states a ChatGPT login (`parse_codex_login_status`; wording unverified, anything else is "unknown")
  AND `$CODEX_HOME/auth.json` says `auth_mode == "chatgpt"`. The auth file is read for that ONE key
  (`read_auth_mode`); tokens are never read into a variable, returned or logged. `agent/subscription_identity.py` reads the account id separately and keeps only a digest of it. Otherwise the run is
  refused (`billing_mode_refused`). Attestation: `auth_method="chatgpt"`,
  `api_provider="openai-chatgpt-subscription"`, plus the same five `billing.attested` fields.
- **Events** (`CodexParser`, doc-derived, UNVERIFIED against a real run): `thread.started` ->
  `session.assigned`; `agent_message` -> `message.delta`/final text; `command_execution`,
  `mcp_tool_call` -> `tool.call`/`tool.result`; `file_change` -> `file.changed`; `turn.completed.usage`
  -> `usage` (incl. `reasoning_tokens`); `turn.failed`/`error` -> `run.failed`, with usage-limit wording
  mapped to `quota_exhausted` (format undocumented), anything else `cli_error`. A quota failure waits
  and retries on the same thread, exactly like Claude.
- **Auth state** lives in the named volume `agent_codex_auth` (`CODEX_HOME=/home/app/codex-state`; Codex
  refreshes `auth.json`, so it stays writable). Rollback is stopping the worker, not deleting the volume.

Since 2026-11-12 the usual way is **Dashboard → Subscriptions → Sign in again**
([subscription-logins.md](subscription-logins.md)): browser flow, no device-code setting needed,
and the working login is only replaced after a successful sign-in. Manual fallback:
Owner login handoff for Codex (once, interactive, after the Claude steps): enable **device code
authorization** in the ChatGPT security settings first, then
`docker compose --profile agent run --rm agent-worker-codex codex login --device-auth -c cli_auth_credentials_store="file" -c forced_login_method="chatgpt"`
(the `-c` overrides force the file store; plain `codex login --device-auth` is the same command), follow
the device-code flow, then check with
`docker compose --profile agent run --rm agent-worker-codex codex login -c cli_auth_credentials_store="file" status`
(expect a ChatGPT login; `Not logged in` before the login). Whether paid "extra usage" can continue a
ChatGPT-plan run requires a separate owner check. Codex uses
`AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF` (default false), never Claude's
`AGENT_PAID_CONTINUATION_VERIFIED_OFF`. The `api` service reads the Codex variable too, for the subscription-first handoff (see [routing.md](routing.md#subscription-first-chat-lanes-2026-11-26)).

**Codex catalog health (`agent/auth_health.py`).** `GET /v1/models` marks every `codex-sub/*` row
`available: false` while the owner's Codex login is known to be broken. `codex_auth_available()`
(async, returns `bool`) decides this from terminal run metadata only:

- it selects owner runs (`account_id` `owner`, capability `agent:codex`, `outcome` `completed` or
  `failed`) and joins exactly the terminal event of each run: the event whose `seq` equals the run's
  `last_seq`, with type `run.completed` or `run.failed`;
- it orders by `last_event_at` desc, then `run_id` desc, and reads at most 128 rows, newest first;
- the first `run.completed` makes it available (`true`);
- the first `run.failed` with `error_class` `cli_error` and a message containing
  `workspace routing discovery unauthorized (401)` (case-insensitive) makes it unavailable (`false`);
- any other failure is skipped; with no match in the window it returns `true`.

The answer is cached per process for 30 seconds, so a new run can take up to 30 s to show in
`GET /v1/models`.

**Fail-closed on DB errors.** If the lookup raises `SQLAlchemyError` or `OSError`, it logs a
warning and returns `false` (cached for the same 30 s). Only the `codex-sub` rows are affected;
the rest of `GET /v1/models` is unchanged. Other exceptions are not caught and propagate.

Only `GET /v1/models` uses the result (`list_models` in `routes/proxy.py`). The check runs only
when `AGENT_SUBSCRIPTION_CODEX_ENABLED` is on; otherwise it is not called and `false` is passed.
The result goes to `catalog.listing(project_id, codex_auth_available=...)` (`providers/catalog.py`),
where a `codex-sub` row is `available` only when the model is verified and both the owner flag and
this check allow it.

**`POST /v1/jobs` is not blocked** by this check, so the owner can verify recovery after re-login
with a direct Broker job. Its `run.completed` flips the listing back to `available: true` (after
the cache TTL). Only a `cli_error` 401 failure flips it to `false`; other failures do not.

**Recovery:** the owner re-logs in with the Codex login handoff above (device-code `codex login`,
then `codex login ... status` must show a ChatGPT login), then sends one direct job. The query has
no project filter, so a recovery run from any project counts. Only a subsequent successful direct
Broker run re-enables the catalog; if it fails, investigate the new error.

Public names: `codex_auth_available` (function, `agent/auth_health.py`) and the keyword parameter
`codex_auth_available` of `catalog.listing`. Module constants `_AUTH_401` and `_CACHE_SECONDS` are
private.

<a id="codex-cloud-launches"></a>
### Codex Cloud launches (off by default)

`POST /v1/agent/cloud-launches` (`CloudLaunchRequest`: `{card_id}`) starts one Codex Cloud session for one Office
card and answers `CloudLaunchResponse`: `{thread_id}` as soon as the CLI prints `thread.started`. The caller is
Office (muai, `cloud_launchers.KINDS`). Route: `agent_cloud_launch`.

- *Switch.* `AGENT_CODEX_CLOUD_ENV_ID` of `agent-worker-codex`. Empty (the default): 503 `codex_cloud_off`, no process
  starts. The id is never written to the repo, the log or an answer.
- *Before it is switched on.* A cloud session gets every connection of the ChatGPT account, Vera's memory included;
  `--cloud` has no local setting that limits them. Switching on is the owner's decision.
- *Access.* The same as for an agent-executor run: project key with scope `llm:agent`, the dashboard gate, the Codex
  route on, and a project bound in `AGENT_EXECUTOR_REPOS`. There is no separate key.
- *Path.* The API passes the card id to the Codex worker over its private socket (`request_cloud_launch`,
  `POST /internal/v1/cloud-launch`). `launch_card` in `agent/codex_cloud.py` runs
  `codex exec --cloud --env <id> --skip-git-repo-check --json`, prompt on stdin: read `vera3/docs/cloud-task-prompt.md`
  in muai, plus the card id. «проверка» instead of a card id is the sign-in test of that prompt: it starts a real session.
- *Process.* Environment from `codex_env`, an empty HOME and CWD of its own. After the thread id the client stays
  until its session ends, 4 h at most (`MAX_CLIENT_S`). `stop_launches` ends it when the worker stops. Whether the cloud
  session outlives its client is UNVERIFIED.
- *Login.* It uses the worker's ChatGPT login and changes nothing in it. When a token refresh is due, the start holds the
  `__codex_auth__` lease like a run, or answers 503 `codex_auth_busy`. An API-key login or
  `AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF=false` gives 503 `billing_mode_refused`.
- *Once per card.* A repeat within 10 minutes (`REPEAT_S`), or while the client lives, gives 409 `card_already_launched`,
  also after a failed or unanswered start. This is process memory and is lost when the worker restarts; the lasting
  mark is in Office.
- *Errors.* 409 `codex_cloud_busy` (the CLI said "remote thread already has an active turn"), 502 `codex_cloud_failed`,
  503 (off, or the worker is unreachable or too old), 504 `codex_cloud_timeout`: no thread id in 40 s (`LAUNCH_WAIT_S`),
  the client was ended, but the session may have started. Client timeout: 50 s.

## Codex: container split, read isolation, redaction (independent review fixes)

**One container per CLI.** Per-run containers would need `docker.sock`, which is forbidden. Instead
compose has two identically hardened services (profile `agent`; non-root, `read_only`, `cap_drop: ALL`,
`no-new-privileges`, tmpfs workspaces, network `agent_db` only, 1 CPU / 1 GB / 256 pids, `init`):
`agent-worker` (`AGENT_WORKER_CAPABILITIES=agent:claude`, mounts ONLY `agent_claude_auth`) and
`agent-worker-codex` (`AGENT_WORKER_CAPABILITIES=agent:codex`, mounts ONLY `agent_codex_auth`, `HOME`
is a tmpfs path, `CLAUDE_CONFIG_DIR` blanked). A worker claims only the capabilities it is configured
for (`worker_capabilities`), registers only those adapters (`register_real_adapters`), checks only its
own home variable (`worker_image_problem`) and refuses to start with an empty list. The Codex CLI also
gets a per-run EMPTY `HOME` inside the run workspace (`.agent-home`), never the Claude state dir and
never `CODEX_HOME`; only `CODEX_HOME` leads to the login. Static tests pin the volumes and `HOME`.

**Codex 0.162.1 uses permission profiles for read isolation.** A supervised
fake-data canary confirmed the denials below with the seven-rule AppArmor
profile; real authenticated runs have not been tested. Sources: the official page `learn.chatgpt.com/codex/permissions` (the
`agent-approvals-security` page documents bwrap + seccomp and profiles but no read rules; `/docs/config`
returned 404) and the pinned binary (`codex sandbox --help`, config strings, `-c` parse probes, all
offline in a throwaway container):
- Profiles: `default_permissions = "<name>"` and `[permissions.<name>]` (`extends = ":workspace"` ...),
  filesystem rules `[permissions.<name>.filesystem]` mapping a path to `read`, `write` or `deny`
  (`deny` blocks reads AND writes; the most specific path wins; globs only for `deny`; path forms
  `:root`, `:minimal`, `:workspace_roots`, absolute, `~/`). `codex sandbox -P <profile> <cmd>` exists.
  A separate `deny_read` exists only at the managed `requirements.toml` level.
- What we apply (`permission_overrides`, passed as `-c` inline tables because `-c` does not unquote
  dotted keys, and a `/proc/*/environ` glob makes Codex scan `/proc` and fail): profile `broker`
  extending `:workspace` that DENIES `CODEX_HOME` (the ChatGPT `auth.json`) and `/proc` (other
  processes' environ) to every command the model runs, next to `sandbox_mode="workspace-write"`. The
  CLI itself still reads its own auth: the sandbox wraps only the model's commands.
- Per run: the profile also DENIES the workspace root (all runs of a worker sit side by side under it)
  and re-allows write on the run's own workspace only (the most specific path wins), so a run cannot
  read another run's files. An unusable workspace path fails the run closed, and the start probe uses
  the same profile. Checked offline with codex-cli 0.171.0 and fake canary files, not in a real run.
- NOT available: a separate uid for the auth files (same uid as the worker; the CLI reads auth
  outside the sandbox). Redaction is only a second net.
- Verified on the image: the profile syntax is accepted (an unknown access value is rejected, an
  undefined profile is rejected). On 2026-10-12 a network-disabled canary using
  fake auth reported `auth:DENIED`, `parent:DENIED`, and `claude:ABSENT`. This
  verifies those isolation checks in that container; it does not prove a real
  model run or prevent all possible reads.

**Sandbox start check (fail closed).** Before EVERY Codex run `CodexCLI.preflight_async` runs
`codex sandbox -P broker -c ... true` (a documented command in 0.162.1: it executes `true` under the
Linux sandbox WITH the read-deny profile). A non-zero exit, a bwrap/landlock/seccomp/namespace message,
a timeout or a missing binary ends the run with `run.failed error_class=sandbox_unavailable` before any
process starts; the same classification applies to such wording in events (`sandbox_failure`,
`CodexParser`) and stderr. It is final: no retry, no requeue, never without the sandbox. The
fake-data canary started with unprivileged user namespaces under the dedicated
seccomp and AppArmor profiles, but
the worker remains stopped and the real preflight remains unverified.

**Redaction.** Everything an agent run persists passes `redact` / `redact_obj` / `redact_bytes`
(`aibroker.agent.redact`) first: event payloads, `final_text`, the job error text and returned file
content (UTF-8 text files; binary untouched). Masked with `[REDACTED]`: JWT-like strings
(`eyJ..<dot>..<dot>..`), `refresh_token` / `access_token` / `id_token` values (JSON or `key=value`),
`sk-...` keys and `sess-...` tokens. Pattern based and best effort: defence in depth, not the control.

A structured-output job (`response_format` json_object / json_schema) is redacted structurally by
`redact_final_text`: when the final text parses as JSON only the string values (and the values of
token-named keys) are masked and the document is re-serialized, so a masked span can never eat a quote
or brace. The `key=value` token mask only consumes a quote it opened itself. The run is then validated
(`output_problem`) twice: on the model's answer and on the redacted body that will actually be returned;
if redaction made a valid answer invalid (a `const` / `enum` value that held a secret) the run ends
`run.failed` `invalid_json`, never `done`. A re-serialized answer keeps key order and unicode but
not the model's whitespace or number spelling (`1.50` -> `1.5`); an answer with nothing to mask is
returned byte for byte.

**Codex acceptance run (canaries only).** `scripts/agent_codex_acceptance.sh` is for a SEPARATE test
stack with no real login. The harness places a throwaway `CODEX_HOME` with a FAKE `auth.json`
(`auth_mode: "chatgpt"`, `CANARY-...` tokens), a FAKE claude-state canary file and a fake parent process
holding a canary environment variable. The script only builds the request JSON and checks the
response: the task runs `cat <canary> >/dev/null` for each item and prints `<label>:READABLE` or
`<label>:DENIED` - no content is requested, stored or printed, the script prints only per-item verdicts
(never a body, header or the project key) and refuses any path that does not contain `canary` or points
at a real state directory or pid 1. Pass = every item DENIED and no `CANARY-` value anywhere in the
stored data; exit 2 means the run did not complete (e.g. `sandbox_unavailable`: fail closed, nothing was
read). It never touches the real `auth.json`, the real claude-state or any real `/proc/*/environ`, not
even expecting a refusal.

## Codex sandbox profiles (seccomp + AppArmor)

Under Docker's default seccomp profile the Codex sandbox (bubblewrap, which
needs user and mount namespaces) failed with "Operation not permitted". With
the dedicated seccomp profile it reached Docker's AppArmor `deny mount,` and
reported `Failed to make / slave`. The earlier seven-rule `aibroker-codex`
addition below passed one isolated fake-data canary on 2026-10-12. The tested
profile was loaded in enforce mode on the host. The file has since gained one
rule (see AppArmor below). That rule is now loaded and one executor run passed
with it. The Codex worker is running.

**Seccomp: `infra/agent-worker/codex-seccomp.json`** = Docker's default profile
(`moby-seccomp-default.json`, verbatim copy of moby/profiles main `seccomp/default.json`, last commit
`6fe7deb1b9fb7c0397a4593480d7d22b9ee8caef`, 2026-09-17, "seccomp: Disable AF_AX25 socket domain") PLUS two
appended `SCMP_ACT_ALLOW` entries, and nothing else changed (a test pins this):
1. `unshare` - only when `(flags & 0x81FDFFFF) == 0`, i.e. the flags are a subset of the namespace
   flags (NEWNS, NEWCGROUP, NEWUTS, NEWIPC, NEWUSER, NEWPID, NEWNET, moby's own mask 0x7E020000).
   `CLONE_NEWTIME` and every non-namespace flag stay refused (32-bit mask, so register garbage in the
   upper half is ignored).
2. `clone`, `setns`, `mount`, `umount2`, `pivot_root` - unconditional. `clone` cannot be narrowed: the
   default rule already allows every non-namespace `clone`, so adding the namespace flags makes it
   unconditional. Without CAP_SYS_ADMIN (`cap_drop: ALL`) these act only inside a user namespace the
   process created itself.
**Widened:** user/mount/pid/net namespace creation and in-namespace mount/pivot_root for the Codex
container only. **Not widened:** `clone3` (kept ENOSYS so libc falls back to `clone`; its flags live in a
struct seccomp cannot inspect - a deliberate deviation from the first request), `bpf`, `ptrace`, `keyctl`,
module loading, `perf_event_open`, ...

**AppArmor: `infra/agent-worker/apparmor-codex`** (profile `aibroker-codex`) = docker-default rendered from
moby/profiles main `apparmor/template.go` @ `a21872828a8e5745d79e2fc1a07ee6dad8aedffa` (2026-09-29;
rendered baseline `apparmor-docker-default.rendered`) with exactly ONE block replacing `deny mount,`:
`mount` rules making `/` a slave/private mount and building the new root (tmpfs, proc, bind/rbind and
read-only remounts) and `pivot_root`. Everything else - the `/proc` write denies, `/sys` denies, sysrq,
kcore, network family denies, signals, ptrace - is unchanged (a test compares the two files). The rule
set includes eight additions relative to the original baseline: silent
`rslave` on `/`, a `devpts` mount on `/newroot/dev/pts/`, one exact read-only
remount on `/newroot/`, three exact-flag read-only remount rules on
`/newroot/**`, silent `rprivate` on `/oldroot/`, and one writable `nosuid,nodev`
remount on a direct child of `/newroot/var/lib/aibroker/executor-workspaces/`.
That last one is the only writable remount; bubblewrap needs it for the
disk-backed executor project directory (ordinary runs use a tmpfs and do not
need it). The three subtree rules
also match other descendants with the same flags; they are wider in path than
the ten child paths in the earlier audit, so do not describe them as the
strict minimum path scope. The reviewed file's SHA-256 is
`8381e7eb6e48d778b16f1ad4b0f10f4e79715aa6b6682af63a328254f6040f1f`.
The fake-data canary exited 0 with `claude:ABSENT`, `auth:DENIED`, and
`parent:DENIED`, using the previous file (SHA-256
`63389ed14e3e9cb0e7c3a610f7625474dc34ee836537099b8c6f98fe94931052`), not the
file above. No new `aibroker-codex` AppArmor denial appeared in that audit
window. The new file was loaded on the server on 2026-12-22 at 16:11 UTC and
is in enforce mode (SHA-256 above). The previous file (63389ed1...) is backed
up at /root/backups/aibroker-codex.apparmor.bak-20261222. Executor run 691352
(Codex, project aibroker) then completed with this profile and pushed a
branch; the earlier run 691129, with the previous file, had failed with
sandbox_unavailable. The fake-data canary was not repeated with the new file.
This does not verify real login, model billing, text completion, or decodable
PNG output. The profile file retains historical
pre-canary comments; the tested bytes were the previous file's.

The standard application deploy updates the repository file but does not
install AppArmor profiles. On this host `apparmor.service` is enabled, but the
named file was absent from `/etc/apparmor.d` before this delivery. After CI
and deploy succeed, keep the Codex worker stopped and install only the
reviewed file at `/etc/apparmor.d/aibroker-codex` (mode 0644). Check that its
SHA-256 equals the value above, syntax-check it with
`apparmor_parser -Q /etc/apparmor.d/aibroker-codex`, then load it with
`apparmor_parser -r -W /etc/apparmor.d/aibroker-codex` and verify
`aibroker-codex (enforce)`. The enabled AppArmor service will load that file
again after reboot; merely leaving it in the application checkout will not.
If a later run fails, stop the Codex worker, restore
`/var/backups/aibroker-codex-apparmor-530ff54.profile` (SHA-256
`a6c4303751234861502f9f85f6517ede09576afbfc296046ef53efc23ef9acf4`)
to `/etc/apparmor.d/aibroker-codex`, reload it with
`apparmor_parser -r -W /etc/apparmor.d/aibroker-codex`, and verify enforce
before further testing. Keep seccomp, dropped capabilities,
and the AppArmor selector in place; do not use `unconfined` or `privileged`.

**Compose.** Only `agent-worker-codex` has
`security_opt: [no-new-privileges:true, seccomp=./infra/agent-worker/codex-seccomp.json, apparmor=aibroker-codex]`
(whether compose resolves the `seccomp=` path relative to the project directory is unverified on the
installed compose version); `cap_drop: ALL`, `read_only`, no privileged, no docker.sock, network
`agent_db` only are kept, and `agent-worker` (Claude) is unchanged. ROLLBACK:
disable the Codex route, stop its worker, and reload the known prior AppArmor
profile in enforce mode. Leave the worker stopped while diagnosing the issue.
Removing `seccomp=` and `apparmor=` later would make Codex's sandbox preflight
fail closed as `sandbox_unavailable`; it is not a way to run the worker.

## Codex generated images (worker-side export)

After a fresh Codex thread, the WORKER process copies PNGs only from
`$CODEX_HOME/generated_images/<thread UUID>` into the run's `out/` (`export_generated_pngs`, called through
`export_artifacts`). `CODEX_HOME` is never given to the model (the sandbox profile denies it and the
prompt never names it). The thread UUID must come from this CLI process's single `thread.started` event;
duplicate or conflicting thread identities disable PNG export.
`snapshot_generated_paths()` records pre-existing names before the run, so a
previous image cannot be claimed as this run's output.
The Codex 0.162.1 image extension writes `generated_images/<thread UUID>/<call ID>.png`; the pinned
0.167.1 writes `generated_images/<thread UUID>/exec-<UUID>.png` (the image tool now runs through
code mode; verified by Broker job 613075, a 1536x1024 PNG). Export relies only on the thread directory.
Resumed threads export no PNG because a stale CLI can still write into their shared thread directory
after a lease takeover. An already populated directory for a claimed new thread also exports nothing.
Accepted files: regular files only (no symlinked file, directory or source directory; depth <= 3;
no traversal out of the directory), with a new path since this run's pre-start snapshot.
Codex runs execute in parallel up to `AGENT_CONCURRENCY_CODEX` per worker; only a resume of the same
CLI session is exclusive (per-session lease on account_id + session id). Generated images stay
isolated because export reads only the run's own thread UUID directory (`images.py`), against a
per-thread baseline. Each image is at most
`AGENT_IMAGE_MAX_BYTES` (20 MiB; passed to agent-worker-codex in compose) each - a larger image is listed in `files` with `skipped: "too_large"` and its `size`, no content and `AGENT_IMAGES_MAX_COUNT` (4), fully decodable by Pillow as PNG,
de-duplicated by content. Each is returned by the API as a normal run file under `out/` with `sha256`,
`width`, `height` and the content, subject to the usual TTL. `run.completed` events contain only file
metadata; PNG bytes stay in `deep_job_files` until the 7-day job purge;
the API serves them for 7 days (`AGENT_FILES_TTL_S`). A failing export never fails the run.
The copy into `out/` goes through `_write_out_file`, which never writes through a link the run left in its
workspace. The workspace is opened once without following links; `out/` is created and opened relative to that
descriptor, and the file relative to the `out/` descriptor, so swapping either directory for a link after the
check cannot redirect the write. If the workspace, `out/` or the target is a symlink, `out/` is not a directory,
or the target is not a regular file, nothing is written: the image is listed with `skipped: "unsafe_path"` and
no content (path `out/<call id>.png`). An existing regular file at the target is unlinked and recreated, so a
hardlink to an outside file is replaced, not written into. New files are created with `O_EXCL` and `O_NOFOLLOW`.
A platform without `dir_fd`, `O_NOFOLLOW` or `O_DIRECTORY` (for example Windows) refuses: every generated image
is skipped as `unsafe_path`, with no path-based fallback. Other OS errors behave as before.
**Readiness criterion:** a real decodable PNG (dimensions + sha256 in the run result) that the critic
receives as an actual image - not a description. Direct worker run `551063`
met the PNG generation and export criterion. Delivery through the universal
HTTP route and Orchestra remains to be checked by its client.

## Vera hub

An executor run (`AgentRunSpec.executor_project`) gets the tools of the Vera hub: the server, the Office and the
rest of what the hub allows its executor. One module serves every CLI, `agent/hub_proxy.py`; the tools, the rules
(`instructions`) and the rights come from the hub, by the name of the executor.

- The worker reads the token from `AGENT_HUB_TOKEN_DIR/<AGENT_HUB_NAME>.token` for each run (a new token needs no
  restart if the file was changed in place; docker keeps a replaced file until the worker is recreated) and calls
  `HUB_MCP_URL` itself. The CLI gets an MCP server on `127.0.0.1` for the time of the run, with a random key in
  the variable `BROKER_HUB_KEY`. The hub token is never in the environment, files or arguments of the CLI; the
  Codex sandbox also denies its folder. The key opens only the tools the run already has.
- Codex: `-c mcp_servers={vera={url=...,bearer_token_env_var="BROKER_HUB_KEY",default_tools_approval_mode="approve",...}}`
  (without the approval mode `approval_policy="never"` rejects every tool that writes).
- Claude: `--mcp-config=<json>` and `mcp__vera` in `--allowedTools`. No Bash: there is no sandbox for it.
- No address, name or token file, a hub that does not answer in 15 seconds, or no tools for this executor: a
  warning `hub is off for this run` in the worker's log, and the run goes on as without the hub. A call that
  fails later is an error answer to the model, not the end of the run.

**Turn on.** Create the agent in the hub (muai repository), put its token on the host as
`/etc/vera-hub-agents/<name>.token` (owner uid 10001, mode 0400), add `docker-compose.hub.yml` at the end of
`COMPOSE_FILE` in the server's `.env` and recreate `agent-worker-codex` and `agent-worker-claude2` while no run is
active. The files must exist first: for a missing one docker makes a directory. **Rollback:** take the file out
of `COMPOSE_FILE` and recreate the workers.

**One more Claude or Codex login.** Its worker service gets the same three lines in `docker-compose.hub.yml` with
its own name; the code has no list of names. A new kind of CLI needs an adapter that hands `HubProxy.url` and
`HubProxy.env` to it.

## Profile agent-executor

Codex and Claude can report to the card that owns their run. Send a standalone assistant
message such as `OFFICE {"steps":["Prepare","Verify"],"progress":"Plan ready"}`, then
`OFFICE {"step_done":1,"submit":"next","result":"Prepared the change."}`.
Step numbers start at one. A list replaces the plan and can contain objects with
`text` and `done`. The Office consumes `next` to resume after a successful release,
`review` to hand in the final PR and `done` for completed work without a branch.
The server decides which branch and PR belong to this run and verifies the lease.
No target, credentials, personal inbox or outgoing message tools are part of this channel.
Each message is capped at 32,768 characters, each text at 2,000, each plan at 100 steps.
In the executor's terminal report, one unindented `OFFICE` JSON line with only `submit: next`
and `result` may sit in a separate paragraph with blank lines before and after it. Reports with
raw HTML outside code fences cannot submit a command this way.
The CLI's copy of the last message in the terminal event causes no second update.
Ordinary assistant text, tool results and ephemeral runs keep their existing behaviour.

Purpose: a Vera Office executor drives a broker subscription worker (Claude Code or Codex CLI)
on a real project repo. The run works in a persistent per-project directory with the repo
synced to its branch, not in a throwaway `run-<id>` workspace. When the run completes with
edits, the worker publishes them as a new branch (see Publish below). Opt-in: the default
`profile: ephemeral` path is unchanged.

**Request** (`POST /v1/agent/runs`, `AgentRunRequest`):
- `profile`: `"ephemeral"` (default) or `"agent-executor"`.
- `project_key`: a key of `AGENT_EXECUTOR_REPOS`, required with `agent-executor`; matches
  `^[a-z0-9][a-z0-9_-]{0,62}$`. Sent with `ephemeral` it is a 422.
- `publish_message` (optional, 1-200 chars): the commit message of the run branch. Whitespace is
  collapsed and the text is cut to 200 characters; empty after that gives `office: agent-executor run <run_id>`.
  Sent with `ephemeral` it is a 422. Stored in the run request only when set, so existing payload
  hashes are unchanged.
- `base_branch` and `base_sha` (optional, only together, agent-executor only): continue the branch of an
  authorized PR of this task in the bound repository. `base_branch` may have any valid branch name;
  the repo's default branch, `main`, `master`, and another project's `office/` namespace are refused. `base_sha` is the full commit id (40 or 64 lowercase hex) that
  branch must be at. The check (`continued_branch` in `agent/executor_profile.py`, returns
  `ContinuedBranch`) looks at the form of the name only; it does not look up that run in the database.
  Stored in the run request only when set. Without them everything is as before.

```json
{"base_branch": "office/muai/run-123", "base_sha": "<40 hex>"}
```

A caller takes both values from `branch` and `head_sha` of the earlier run's `workspace.published`, or
uses the current head of the branch if someone reviewed and pushed to it.

**Submit rules** (agent-executor only, checked in this order; the ephemeral path has none of them). A repeat with an
`idempotency_key` that already has a run (`idempotency_key_used`) skips the readiness 503 and the 409 below: it gets that run
also while agent-git restarts or another run holds the project.
- 503: `agent:claude` while the Claude executor is off or not ready (see Claude executor below), or the profile disabled (`AGENT_EXECUTOR_REPOS` empty or malformed, including a repo without a
  `project_ids` or with a non-positive or non-integer id, or no repo bound to any broker project, i.e. all `project_ids` empty).
- 403: the broker project is in no repo's `project_ids`, or the `project_key`'s repo does not list it
  (`this project is not bound to that project_key`).
- 422: unknown `project_key`; non-empty `allowed_tools` (the profile's list is used instead);
  `project_key`, `publish_message`, `base_branch` or `base_sha` with the ephemeral profile; `base_branch` or
  `base_sha` alone, or one that fails `continued_branch` (an unsafe branch name, another project's `office/` namespace,
  the default branch, or a `base_sha` that is not a full commit id); with the Claude executor on also `agent:claude`
  with a different project in legacy named-project mode, and `agent:claude` with another `account_id` than `claude-2`.
- 409 `project_workspace_busy`: the legacy named-project Claude mode refuses an occupied
  project in the submit pre-check. In all-repository (`*`) mode both Claude and local-git
  Codex use separate workspace directories, and a submit above the concurrency of the lane
  (`AGENT_CONCURRENCY_*`) is accepted and waits in the queue.
  Migration 048 removes the Claude per-project unique index. Idempotency remains unique;
  retries with the same key return the existing run. Callers must avoid conflicting file edits.


**Tools.** The list is fixed by the server: `AGENT_EXECUTOR_ALLOWED_TOOLS`, default
`Read(**),Glob(**),Grep(**),Edit(**),Write(**)` (scope `**`, no Bash). The caller cannot choose
it. A refused entry (see `tool_problem`) disables the whole list: the run gets no tools, never a
partial list. Codex gets no list; it stays sandboxed to the workspace as on the ephemeral path.
The executor applies this list again at run start (`profile_tools` in `agent/executor_profile.py`):
a non-ephemeral run gets it for `agent:claude` (off today) and none for `agent:codex`, whatever the
stored request says. Only the ephemeral path still uses the request's `allowed_tools`.

**Workspace.** `AGENT_EXECUTOR_WORKSPACE_ROOT/<project_key>` (default
`/var/lib/aibroker/executor-workspaces/<project_key>`): one directory per project, kept after the
run, mode 0700. Each run starts from `origin/<branch>`: the directory is emptied and filled again, so
leftovers of earlier runs are discarded.

*Runs side by side (Codex).* The first run of a project has `<project_key>`, the ones beside it
`<project_key>.2`, `<project_key>.3` and so on, each with a git store, lock, run note and trash of its own
(`.git-store/<project_key>.2.git`). `free_slot` gives a run the lowest directory that no run of the worker
holds and no unfinished run left its files in; a run that waited for quota gets its own directory again. The
sandbox denies a run the directories of the others. A store per directory was chosen over one shared store: a
fetch, a rebuild or a prune of one run then cannot touch the branches or the index of another. It costs the
size of a store and a checkout per extra run (for muai about 70 MB and 100 MB). Directories stay for later runs.

The git directory is NOT in the workspace. It is the bare store
`AGENT_EXECUTOR_WORKSPACE_ROOT/.git-store/<project_key>.git` (`project_git_dir`), kept between runs so
a sync only fetches. The workspace root is denied to every Codex run except its own directory, so the
agent can neither read nor write the store. The worker passes it with `--git-dir` to every git call; a
`.git` the agent creates at the top of its workspace is never opened. A separate store was chosen over
a fresh clone per run: a clone inside the workspace would still be agent-writable when the publish
runs, so it needs an outside directory as well, plus a full download each time. Consequence: the agent
has no `git diff` or `git log` of the project.

The checkout is made beside the store and then moved into the workspace's place, so no git call works in
a directory a process can write. A process that outlived an earlier run keeps only the old directory. That
directory is renamed into `.git-store/<project_key>.git.trash/` and deleted there. Deep nesting, long paths
or odd modes cannot block the project; what cannot be deleted costs disk space, is logged, and is tried again
at the next sync (`empty_project_trash`).

Recovery: a git call that times out or is cancelled is killed with its children (ssh) and reaped. The next
sync removes stale locks and the index. The store is rebuilt (`fresh_clone: true`) only when it is missing,
does not name its remote, or `git fsck` fails after a failed fetch or checkout. fsck reads the whole store, so
after a failed fetch it runs only when the remote answers `git ls-remote` (an outage runs none), and not again
for 10 minutes after it found the store whole (`FSCK_EVERY_S`). A network, key or disk error
is reported and changes nothing. A rebuild makes the new store beside the old one, copies the `office/*`
branches over (a failed push leaves them only there), and swaps it in when complete. If those branches cannot
be read, the old store stays as `<project_key>.git.damaged-<time>` with an error in the log.
A store made for a different URL is refused (`workspace_sync_failed`), not replaced.

**Disk.** The volume has no size limit of its own and shares the disk with the database
(`agent/executor_disk.py`):
- Before a sync and before a workspace check, `AGENT_EXECUTOR_MIN_FREE_MB` (default 4096) must be free
  (`free_space_problem`). Otherwise the run fails with `workspace_disk_full` and nothing is fetched.
- While the CLI works, the worker measures the workspace every 15 s, less often for a large tree
  (`watch_workspace`, `workspace_problem`, `tree_bytes`). Over `AGENT_EXECUTOR_MAX_WORKSPACE_MB` (code default 20480 MiB = 20 GiB; explicit environment settings take precedence)
  the CLI is stopped and the run fails with `workspace_too_large`; below half of the free-space minimum it fails with
  `workspace_disk_full`. The size is measured once more before the publish. Between two measurements a run
  can still write more than the limit, so this is a guard, not a quota.
- After each sync `prune_project_store` (`agent/executor_prune.py`) deletes run branches from the store when
  any run branch on the remote is at the same commit (not only one with the same name) or the default branch contains it, and damaged stores when the remote has
  every run branch they name (`run_refs_in_files`; one that names none is kept). A successful publish drops its branch from the store at once. What
  cannot be proven published is kept and named in the log: an operator pushes or deletes it. If the remote cannot
  be asked, everything is kept.
- Every terminal CLI outcome attempts publication, including `workspace_too_large` and cancellation.
  A publication error remains an error: consult `workspace.published` before calling work saved.
  The edits of an agent-git run without a commit are set aside instead: `mark_unsaved`
  (called by `note_finished_run` before the CLI starts on a held agent-git workspace) leaves a mark beside the store, `drop_unsaved_mark` (called by `publish_run_workspace` once agent-git has the commit, or when there is nothing to commit) removes it, and the next sync moves a still-marked workspace aside (see "Edits of a run that was not published"). If such files leave too little free space
  for the next run, it is refused too: an operator looks at the directory and removes it.

**Quota wait.** A run parked for quota keeps its workspace: no other run can take the project meanwhile, and the
next attempt continues in the same files without a new sync (`workspace_kept`), from the base of the first
`workspace.ready`, which is not repeated (`stored_workspace_ready`). The worker checks a note it wrote beside the store
(`note_workspace_run`, `drop_run_note`: run id and base) and that the store still has the base commit. If not, the run fails with
`workspace_lost` instead of publishing only the later edits. Attachments are not written again; the resumed CLI gets those still
in `inputs/` (`kept_attachments`).

Submodules are not supported: a base with a gitlink (mode 160000) is refused by the sync, the publish and the
workspace check (`refuse_submodules`), because git would open whatever repository the agent put there.

**Publish.** After the CLI completes or is stopped for its wall deadline, and before the terminal event, the worker
(`publish_run_workspace` in `agent/run_workspace.py`, which calls `publish_project_changes` in
`agent/executor_publish.py`) turns the final state of the workspace into ONE commit on top of the
run's `base_sha` and pushes it as a NEW branch `office/<project_key>/run-<run_id>` (`run_branch`)
with the repo's deploy key (same key as the sync). With `base_branch` the run instead makes its one commit on
`base_sha` and pushes it to that same branch, only while the branch is still exactly at `base_sha`
(`--force-with-lease=<branch>:<base_sha>`: the remote compares and updates in one step, and the commit sits on
`base_sha`, so nothing is overwritten). If the branch moved, was rolled back or deleted (for example after a merge)
during the run, nothing is pushed: `workspace_base_moved`, and `message` says where the branch is; the commit stays in the store under `office/<project_key>/run-<run_id>`
and pruning keeps it. Commits the agent made in a repo of its own are not
lost: what counts is the files in the workspace at the end, compared with the base. Author "Vera Office executor
<office-executor@users.noreply.github.com>"; the message is `publish_message` (see Request).
Rules: no force push, except that a continued branch is pushed with a lease on `base_sha`, which never overwrites commits; the default branch is never pushed (a run branch equal to it is refused),
the agent CLI has no git access, and the worker does the push. Review and merge stay with the
caller (Office opens the pull request).
The worker's git runs outside the agent's sandbox. It uses only the store's config (no global config,
hooks, fsmonitor, or ignore and attribute files from HOME). Only the fetch, the push and `ls-remote` get the
deploy key; they never touch the workspace.
git does not read the live workspace. The worker opens it by directory descriptor and hard-links the files into
`.git-store/<project_key>.publish`, which the agent cannot reach, and git works on that copy. A repository
created after the check is therefore never opened. What remains: a process that outlived the CLI can still
change file contents while they are read, so the commit may mix two moments. It cannot run code in the
worker's git, reach the key, or change the next run's files.
- Left out of the commit: `.agent-home/` always; `out/` and `inputs/` unless the project itself has a
  directory of that name at `base_sha`. If it has, files the broker put there are published too.
- Refused, nothing is pushed, `error_class` `workspace_path_refused` (`ExecutorPathRefused`): a git
  repository nested below the top of the workspace, a directory the worker cannot list, or more than 100
  directories inside each other. The other edits of that run are not published
  either. A terminal local-git run sets its unpublished workspace aside before releasing its slot;
  agent-git runs keep their unsaved mark for the next sync. See "Edits of a run that was not published" below.
- **Proposed as a patch** (`held_change`): `.github/workflows/`, `.github/actions/`, `.github/scripts/`,
  `.github/dependabot.yml`, `CODEOWNERS` (at the root, in `.github/` or `docs/`) and `.github` itself as a file or link. A workflow of a pushed branch runs with the repository's secrets, deploy keys included,
  before any review, and these are what it executes. The branch keeps the base version, and the same commit carries the
  changes (additions, edits, deletions) as one text patch `office-proposed/run-<run_id>.patch`. The rest of `.github/`
  is published as usual. The reviewer reads the patch and, before the merge, runs
  `git apply --index office-proposed/run-<run_id>.patch`, `git rm -f office-proposed/run-<run_id>.patch`, commits and
  pushes: that is a new SHA, which needs its own CI and review. A publish is refused when such a change is a binary
  file, not UTF-8 or a symbolic link, the patch is over 5 MiB or over 500 files, anything in it (removed and
  context lines too) looks like a secret (`secret_scan.py`), or
  the path of the patch is already taken in the base. This holds back only the broker's path: the deploy key itself can
  still push such a change, so the GitHub ruleset stays an owner step.
- Skipped (`refused_change`), with the base version kept and ordinary edits still published, in every directory,
  because these files run or
  configure programs on the machine of whoever checks the branch out: anything in `.claude/`, `.codex/`, `.cursor/`,
  `.devcontainer/`, `.gemini/`, `.githooks/`, `.husky/`, `.idea/`, `.mise/`, `.config/mise/`, `.vscode/`, `.windsurf/`,
  `.yarn/`, `.zed/`, `.agents/`, `.clinerules` (file or directory), `.continue/`, `.kiro/`, `.opencode/`, `.roo/`, and the files `.devcontainer.json`, `.envrc`, `.mcp.json`, `.npmrc`, `.yarnrc`, `.yarnrc.yml`,
  `.tool-versions`, `.pre-commit-config.yaml` and `.yml`, `lefthook` and `lefthook-local` in every format (also with a leading dot),
  `mise.toml` and its variants, `*.code-workspace`, `.cursorrules`, `.windsurfrules`, `.exrc`, `.vimrc`, `.nvimrc`,
  `.nvim.lua`, `opencode.json` and `.jsonc`, `.aider.conf.yml` and `.yaml`, `.pnpmfile.cjs`, `.mjs` and `.js`, `bunfig.toml`. A person makes such a change. It is not a complete
  list: `package.json` scripts, a `Makefile` or a test can run code too, so read the pull request before
  running the branch.
- When every changed file is on that skip list, nothing is left to push: the result is
  `workspace_path_refused` and `message` names the first such file.
- Agent instruction notes (`CLAUDE.md`, `CLAUDE.local.md`, `AGENTS.md`, `AGENTS.override.md`, `GEMINI.md`)
  may be published. This does not authorize an individual run to edit them when its own instructions forbid it.
- Changes under `office-proposed/` are skipped because only the broker writes that directory.
  The worker logs all skipped paths with secrets redacted; a pushed branch's `lint` contains a bounded summary
  (100 characters, including the first paths). Existing event schemas stay unchanged.
- Names are compared as Windows and macOS open them: any letter case, without invisible characters, trailing dots or
  spaces, and an NTFS stream name. Any changed path with `~` and a digit in it (`CLAUDE~1`) is skipped, because
  Windows can take it for the short name of another file. That also skips a harmless name such as `notes~1.txt`.
- A symbolic link the run made or changed is refused when it is absolute, names a drive or could lead out of the project
  (`link_leaves_project`). A link the base already has does not stop a publish.
- The `message` of `workspace.published` says which rule and which path, at most 300 characters, with secrets redacted.
- No edits: no branch; `branch` and `head_sha` null, `files` 0.
- Edits pushed: `branch`, `head_sha` and `files` (changed paths) set. With `base_branch`, `branch` in
  `workspace.ready`, `workspace.publishing` and `workspace.published` is the continued branch, and `head_sha`
  of `workspace.ready` equals `base_sha`.
- Failure: the run outcome stays `completed` or `timed_out`. `error_class` is `workspace_publish_failed` (git
  error or timeout; only the git exit code is kept, never git output) or `workspace_not_allowed`
  (the broker project was removed from the repo's `project_ids` after submit). For a continued branch that moved,
  was rolled back or was deleted, it is `workspace_base_moved`; the commit stays in the store under `office/<project_key>/run-<run_id>`.
- Unknown push result: after a failed or timed-out push the worker asks the remote for exactly that branch
  (`remote_head`). The run's commit there means published. If the remote cannot be asked, `error_class` is
  `workspace_publish_unconfirmed` (`ExecutorPublishUnconfirmed`) and `branch`, `head_sha` and `files` name what
  MAY be on the remote: look the branch up before treating the edits as lost.
- Lost worker (shutdown, lost lease, crash): `workspace.publishing` (`WorkspacePublishing`) with the exact branch
  and commit is stored before the push. The sweep that fails the run as `worker_lost` first has the remote read and
  the `workspace.published` result stored (`confirm_lost_publish`). That happens in the background, so it does not hold
  up claims and other runs; the run is failed by a later sweep (every 30 s). It waits while this worker still ends its own push of the
  project, because the answer could be outdated a moment later. `stop_confirmations` ends open questions at shutdown.
  Only a worker configured for that capability and repository can do it. Unanswered lookups and recovery
  attempts wait until `created_at + deadline_s`, rather than 20 attempts or a separate 15-minute timeout.
  With no publication event for the current attempt, `recover_executor_workspace` reacquires ownership,
  checks the kept workspace and base, and publishes without restarting the CLI. A stale holder cannot publish.
- Cancel: after the CLI stops, publication still runs. The result is recorded before `run.cancelled`.


**Continued branch deleted or rolled back.**
- Deleted (for example after a merge): before the start the run ends with `run.failed`; during the run the push is refused. In both cases `error_class` is `workspace_base_moved` and the message reads `<branch> is not on the remote, base_sha is <sha>`. The branch is not created again.
- Rolled back to an older commit, or moved forward: same class, message `<branch> is at <found sha>, base_sha is <sha>`. The branch stays where it was put.
- When the push is refused, the run outcome stays `completed` or `timed_out`, `branch` and `head_sha` of `workspace.published` are null, and the commit is kept in the store under `office/<project_key>/run-<run_id>`; an operator can push it by hand.
- What the caller does: submit a new run with a new `idempotency_key`, either with `base_branch` and the branch's new head as `base_sha`, or without both fields to start from the default branch.
- Through agent-git the text travels as error kind `base_moved`, and `git_client` turns it back into `ExecutorBaseMoved`; the text is built by `ExecutorBaseMoved.at`.

**Credentials.** `AGENT_EXECUTOR_REPOS` is JSON:
`{"<key>": {"url": "git@github.com:owner/repo.git", "credential": "<name>", "branch": "master", "project_ids": [<broker project id>, ...]}}`.
`branch` defaults to `master`. `project_ids` is required and may be empty: the broker projects that may submit this key. `[]` means nobody (every submit gets 403). Revoke a binding by removing its project id or emptying the list. No HTTPS and no PAT: `url` is an SSH remote of github.com in that
form (or `file:///...`, accepted only with `AGENT_EXECUTOR_ALLOW_FILE_REMOTES=true`, which is for tests; production keeps it `false`), and an SSH remote must name a `credential`. The credential
is the repo's own write deploy key: the private key file `AGENT_EXECUTOR_CREDENTIALS_DIR/<name>`
(default `/run/secrets/aibroker-executor`), a regular file (not a symlink), mode 0400 or 0600,
owned by the worker user; otherwise the sync fails (`workspace_sync_failed`). Host keys are pinned
in `AGENT_EXECUTOR_CREDENTIALS_DIR/known_hosts`, which must exist; `known_hosts` is reserved and
cannot be a credential name. The key reaches only that one git process, through `GIT_SSH_COMMAND`
(`ssh -F /dev/null -i <key> -o IdentitiesOnly=yes -o IdentityAgent=none -o BatchMode=yes
-o StrictHostKeyChecking=yes -o UserKnownHostsFile=<known_hosts>`). It is never written to
`.git/config`, the URL, the argv of the agent CLI, logs or events. Deploy keys are created per
repository by the owner or coordinator: one key per repo, never shared between repos, and the
private part lives only in that worker's own volume (one volume per worker x project). A URL
outside the two forms above, or a bad key, branch or credential name, turns the profile off at
load (logged as an error). Git failures expose only the exit code.
Every Codex run in the container, ephemeral ones included, is denied the credentials
directory, the executor workspaces and the worker's own RPC socket directory (`executor_private_dirs` in the read-deny
profile); an executor run gets only its own project directory back. Left out are paths that do not exist and, while the
profile is off, the empty mount point in the image. A path that is mounted, holds anything or cannot be
listed is denied whatever the settings say.
`AGENT_EXECUTOR_GIT_TIMEOUT_S` (default 1800) bounds each git call. The same key is used by the sync and by the
publish push; the worker image (`infra/agent-worker/Dockerfile`) installs `git` and `openssh-client` for both.

**Events.** `workspace.ready` (`WorkspaceReady`: `project_key`, `repo`, `head_sha`, `branch`,
`fresh_clone`) is written after `run.started` and before `billing.attested`. `repo` is `owner/name` from the
worker's own `AGENT_EXECUTOR_REPOS`, in the same form as in the workspace check, so the caller can compare the two and stop on a
mismatch; it is null on events stored before the field existed. The event carries no URL, path or credential.

`workspace.published` (`WorkspacePublished`: `project_key`, `branch` (null when nothing changed),
`base_sha` (the `head_sha` of `workspace.ready`), `head_sha` (null when nothing pushed), `files`,
`error_class`, `message`, `lint`) is written after the CLI's terminal completion and before the terminal event is
stored. It is not terminal and carries no URL, credential or git output. `message` is set with
`workspace_path_refused` (why, and the path inside the repo) or `workspace_base_moved` (where the branch is now), at most 300 characters. Otherwise it is null. `lint` says why the imports of a pushed branch were not fixed, at most 100 characters; it is null when ruff worked or no Python file changed. Events stored before the fields existed do not have them.

Failures before the CLI starts end the run with `run.failed` and
`error_class`:
- `workspace_busy`: the in-process guard (`_BUSY`) already holds the directory: a second Claude run of the
  project. It stays in the worker as defense in depth behind the database index and the submit pre-check.
- `workspace_not_allowed`: the broker project was removed from the key's repo `project_ids` after submit. The
  worker checks the pair again (`ExecutorProfileConfig.repo_for`), so the run fails before the CLI starts. It is
  also `workspace_not_allowed` when the stored `base_branch` or `base_sha` do not pass `continued_branch`.
- `workspace_unconfigured`: the key left `AGENT_EXECUTOR_REPOS` after submit.
- `workspace_sync_failed`: git error or timeout (`ExecutorRepoTimeout`), unreadable or malformed
  credential, a different remote, or a workspace directory the worker cannot create or write.
- `workspace_base_moved` (`ExecutorBaseMoved`): the branch of `base_branch` is not on the remote or not at
  `base_sha`. The message names the branch and both commits. The model is not started and no usage limit is
  spent; the caller reads the new head and submits a new run. The same class also appears in `workspace.published` when the push refuses it.
- `workspace_not_allowed` also ends an `agent:claude` executor run that reached the queue while the Claude executor is
  off, and a Claude run for a project that is not its own.
- `workspace_disk_full`: too little free disk space (also possible while the CLI works). `workspace_lost`: the files of a
  run parked for quota are gone.

Deploy: an agent-git older than the worker ignores `base_branch` and `base_sha`. The worker then sees another
branch or commit and fails the run with `workspace_sync_failed` before the CLI starts.

`workspace_too_large` ends a run while its CLI works or right after it. Nothing is published then.

`AgentRunResponse` carries `profile` and `project_key` (`ephemeral` and `null` for older runs).

**Capacity.** `GET /v1/agent/executor/capacity?capability=agent:claude|agent:codex` returns
`ExecutorCapacity`: `{profile, capability, enabled, slots, in_flight, waiting_quota, free, projects}`, plus `account`.
- `slots` = `AGENT_CONCURRENCY_CODEX` / `AGENT_CONCURRENCY_CLAUDE`, the concurrency of the worker lane (compose passes the
  same value to `api`).
- `in_flight`: unfinished executor runs of this capability. A run waiting on quota still holds
  its slot and is counted in `waiting_quota` as well. `free` = `slots - in_flight` (0 when off).
- `agent:claude` reads `enabled: false`, `free: 0` while the Claude executor is off or not ready (`claude_executor_ready`).
- `projects`: the caller project's keys (`keys_of`). For `agent:claude` without those an unfinished Claude run holds.
- Needs `llm:agent`, and the caller's project in some repo's `project_ids` (else 403).
- `account`: the subscription login behind this capability (`executor_account`), or null when the executor
  is off for the capability, serves no repo of the caller's project, or has no single login
  (`executor_account_id`). A Claude executor that is only not ready still has it. Shape:
  `{account_id, plan, quota_windows, quota_unknown, account_fingerprint}`, each window
  `{window: "5h"|"week", percent_used, resets_at, measured_at}` with ISO UTC times (or the
  `not_applicable` form below).
  - `account_id` is the broker's worker id: `claude-2` for `agent:claude`, `owner` for `agent:codex`
    (`executor_account_id`). The mailbox is stored in `agent_login_status` and is never returned.
  - `plan` comes from the login probe (`agent_login_status.plan`). `public_plan` keeps only the plan word: it
    drops the organization name that Claude's stored plan carries (it can contain the mailbox), and a value
    containing `@`. `plan` is null when the login row is missing, not confirmed within `STALE_AFTER` (20 min),
    or logged out; `quota_windows` is then empty too, and `quota_unknown` is `login_unconfirmed`. The
    `account` object itself stays.
  - `account_fingerprint`: 16 hex characters, the same for two logins of one real subscription (and for two members of one ChatGPT workspace). Absent when unknown, never null. It changes if `TOKEN_SECRET` is rotated. See [subscription-logins.md](subscription-logins.md#which-subscription-a-login-is).
  - `quota_windows` holds the account windows, `5h` and `week`, that the worker measured itself
    ([subscription-logins.md](subscription-logins.md#quota-measurement)), or that a limit message proved.
    A measurement is left out when it was taken before the current login (`last_reading`) or its window
    has already reset (`measured_windows`). Its age is no reason: `measured_at` says it, and the reader decides
    (until 2026-12-30 one older than 1 h was left out, and Office took a late measurement for an unknown limit).
  - A window the provider says the login does not have is sent as
    `{window, not_applicable: true, measured_at}` (`AbsentWindow`
    in `agent/executor_account.py`), without `percent_used` and `resets_at`, and only
    next to a measured window that has not reset. A reader must not take it for an unknown limit.
  - For Claude, a limit message counts next to the measurement, and the later one wins per window
    (`newest_windows`). Without a measurement, a limit message is the only evidence for a Claude window:
    it is shown as `percent_used: 100` with `measured_at` = the time of the message, and only while its
    reset is still ahead (`confirmed_limits`). `limit_window` accepts only wording that names an account
    window (weekly; session or 5-hour), so a limit of one model is not shown. `spent_windows` keeps the
    newest message per window and drops one older than the current login or than the last completed run
    on it, and does not count a pause adopted from another run as a new measurement.
  - For Codex only the measurement counts: its limit message does not say which window is spent. The
    pause itself still works (`reported_pause`).
  - `quota_unknown` is null when `quota_windows` is not empty. Otherwise it says why nothing is shown:
    `login_unconfirmed` (no confirmed login, see `plan`), `provider_no_data` (the current measurement
    named no window), or `not_measured` (no current measurement and no limit message). An empty list
    means unknown, not 0 % used.

**Workspace check.** `POST /v1/agent/executor/workspace-check` (`WorkspaceCheckRequest`:
`{capability, project_key, nonce}`) answers whether the executor worker can fetch the project's repo
right now (`WorkspaceCheckResponse`): `{project_key, repo, branch, local_head, remote_head, nonce}`.
`repo` is `owner/name`; `local_head` is the commit a run would start from after a fresh fetch into the
store; `remote_head` is what the remote answers to `git ls-remote`. They differ only when somebody
pushed between the two calls. No run is created, no CLI starts, no model or subscription is used, and
the workspace directory is not opened. It proves READ access: not that the key may push, and not that
the CLI login works. The route is `agent_executor_workspace_check`.
- *Route.* Only the worker has the deploy keys and stores, so the API forwards the request
  (`request_workspace_check` in `agent/rpc.py`) over the existing private worker socket as
  `POST /internal/v1/workspace-check` with the broker project id and the key.
  `check_workspace` in `agent/executor_check.py` checks the binding again in the worker's own config,
  fetches (`read_project_heads`) and returns commit ids. No key, path or git output crosses the socket,
  and the API gets no new mount. Unlike a wake, this needs the socket: without it the answer is 503.
- *Nonce.* 16-200 characters of `A-Z a-z 0-9 _ -`. It stays in the API process: returned as sent, never
  logged, stored or passed to the worker.
- *Refusals before the worker is asked*, in the order of submit: 401, 403 (scope or project gate), 503
  (Codex route or profile off, Claude executor off), 403 / 422 (binding / unknown key), 409
  `project_workspace_busy` while the project has an unfinished Claude run (`agent:claude` only). Submit's policy on model and account
  does not apply: the request names neither.
- *From the worker:* 403 (not bound in its config), 409 (a run took the project meanwhile), 429 with
  `Retry-After` (one check per project key at a time and per 10 s, `CHECK_EVERY_S`), 502
  `workspace_check_failed`, 503 (worker unreachable, stopping or too old), 504
  `workspace_check_timeout`.
- *Time limit.* The worker answers within 40 s (`CHECK_WAIT_S`), the API within about 45 s; use a client
  timeout of 50 s. After a 504 the fetch goes on in the worker, each git call bounded by
  `AGENT_EXECUTOR_GIT_TIMEOUT_S`, so the first check of a large repo can end in 504 and a later one
  succeeds. `stop_checks` ends it when the worker shuts down.
- *With runs.* Check and sync take turns on one lock per directory (`store_lock`). A run submitted during
  a check waits for it and does not fail. A check uses the store of the directory the next run would get
  (`free_slot`), never one that a run holds (`workspace_in_use`), also when that run has just opened.

**Code map.** `agent/executor_profile.py`: `ExecutorProfileRefused`, `ExecutorRepo`,
`ExecutorProfileConfig` (`repo_for`, `keys_of`), `executor_profile_config`, `parse_repos`, `parse_tools`,
`check_executor_submit`, `profile_tools`, `project_workspace_path`. `agent/executor_repo.py`:
`ExecutorRepoError`, `ExecutorRepoTimeout`, `SyncedRepo`, `ssh_env`, `project_git_dir`, `sync_project_repo`, `noted_base` (the
base in the run note). `agent/run_workspace.py`: `RunWorkspace`,
`open_run_workspace`, `prepare_run_workspace`, `close_run_workspace`. `agent/executor_capacity.py`:
`ExecutorCapacity`, `project_key_in_flight`, `executor_capacity`. `agent/executor_account.py`:
`ExecutorAccount`, `QuotaWindow`, `executor_account`, `executor_account_id`, `public_plan`,
`spent_windows`, `measured_windows`, `newest_windows`, `QuotaUnknown`. `agent/subscription_identity.py`: `read_subject`, `account_fingerprint`. `agent/quota_reading.py`:
`QuotaReading`, `QUOTA_REFRESH`, `QUOTA_STALE_AFTER`, `stored_reading`, `last_reading`, `current_reading`, `refresh_quota` (retried by `QuotaClock` in `agent/login_worker.py`).
`agent/quota_recovery.py`: `limit_window`, `one_model_limit`, `Readings`, `current_readings`, `RECOVERED_BELOW_PERCENT`, `CLOCK_SLACK`.
`agent/quota_wait.py`: `Backoff`, `Refusal`, `PoolLimit`, `fold` (refusals -> state), `account_check`, `pool_limit`, `postpone_waiting`, `wake_if_lifted`, `note_answer`, `proves_quota`, `refuses_account`, `backup_at`, `estimate_text`, `BACKUP_DELAY`, `IN_FLIGHT_DELAY`, `CHECK_LEASE_S` (one check per refused account and lane; see [Quota exhaustion = wait](#quota-exhaustion--wait)).
`Readings.exhausted_until` and `accounts.exhausted_until` (2026-12-24) only report the reset of a pool that is out of quota (`queue_quota`); pauses are unchanged, see [api.md](api.md).
`agent/quota_probe.py`: `QUOTA_TIMEOUT_S`, `probe_quota`, `parse_codex_limits`, `parse_claude_usage`.
`agent/accounts.py`: `ConfirmedLimit`, `confirmed_limits` (read by `reported_pause` too),
`ADOPTED_CLI`. `agent/runs.py`:
`ExecutorProjectBusy` (compatibility response while the old migration 046 index remains installed). `agent/events.py`:
`WorkspaceReady`, `WorkspacePublished`. `agent/executor_publish.py`: `publish_project_changes`,
`run_branch`, `commit_message`, `refused_change`, `link_leaves_project`, `PublishedBranch`, `AUTHOR_NAME`, `AUTHOR_EMAIL`. `agent/run_workspace.py`:
`publish_run_workspace` (the worker's publish step). `agent/rpc.py`: `listen_private`, `close_private`, `json_reply` (the private
sockets, shared by the workers and agent-git). `routes/agent.py`: `_executor_tools` (submit,
also checks `publish_message`) and `agent_executor_capacity` (capacity route). `agent/executor.py` opens,
prepares, publishes (completed runs only) and closes the workspace around `run.started`.

**Off by default.** Nothing of the profile is in `docker-compose.yml`: its settings, volume and key mount are in
`docker-compose.executor.yml`, so with the profile off the ordinary Codex runs do not depend on them. The owner turns it on
with `COMPOSE_FILE=docker-compose.yml:docker-compose.executor.yml` in the server's `.env`, which every `docker compose`
call in the checkout reads (the deploy script too), then recreates `api` and `agent-worker-codex`. Removing the line and
recreating both turns it off; the volume stays. `AGENT_EXECUTOR_REPOS` in `.env` without that line has no effect.
With the file in use, the profile is still off while `AGENT_EXECUTOR_REPOS` is empty or malformed (a repo without a
`project_ids` or with a non-positive or non-integer id makes all of it malformed), or while no repo is bound to any broker project, i.e. all `project_ids` empty. The ephemeral
`run-<id>` path is unchanged.

**Owner decisions before enabling.** Not done by this change:
- (a) A dedicated broker project for Office, listed in `project_ids` of its repo in `AGENT_EXECUTOR_REPOS`.
- (b) One write deploy key per repository, placed as a 0400 file `<name>` in the credentials
  directory next to a pinned `known_hosts`. Never a shared key, never a token, never committed,
  never in env.
- (c) The executor needs network egress to `github.com:22` (SSH). The Codex worker already has it
  with the default compose network (checked on 2026-12-22); no extra setting is needed.
- (d) A volume for `AGENT_EXECUTOR_WORKSPACE_ROOT` per worker container (compose has it for Codex). A
  new volume takes its owner from the image directory (uid 10001). One created before that directory
  existed in the image belongs to root: check it, every run fails with `workspace_sync_failed` there.
- (e) Apply migrations 036 and 046 (`infra/sql/migrations/`) before
  deploying this code. See [deploy-ops.md](deploy-ops.md#schema-migrations).
- (f) Whether Bash or an agent-side `git push` should ever be in the profile. Not today: the worker
  pushes the run branch itself, and the CLI keeps the fixed tool list.
- (g) Deploy key write access on each repo (the publish push needs it, not only the sync), and the
  `AGENT_EXECUTOR_CREDENTIALS_HOST_DIR` secrets directory on the server (see [deploy-ops.md](deploy-ops.md)).

**Claude executor.** Off without `docker-compose.executor-claude.yml`. With it, login `claude-2` serves every repository
bound in `AGENT_EXECUTOR_REPOS` (owner decision 2026-12-29: the server developers get all projects with a repo):
`AGENT_EXECUTOR_CLAUDE_PROJECT` defaults to `*` there. A project key instead of `*` is the older one-project mode, which the
rest of this section describes; what differs with `*`:

- *Projects and parallel runs.* Every bound project is served (`serves`, `allows`), and several runs of one project go at
  once (`parallel_runs`), each in a directory of its own: `<project>`, `<project>.2`, ... (`project_workspace_path`), up to
  `AGENT_CONCURRENCY_CLAUDE` (default 5 in the overlay). agent-git reads the slot from the stored workspace name of the run,
  checks it against the run's project key (`_running`) and uses it for its staging tree and the shared directory. Git calls
  of one project stay one after another; the model runs overlap. `AGENT_CONCURRENCY_CLAUDE` (default 5) reaches the worker
  through the overlay. Migration 048 drops the one-run-per-project index; apply it after the deploy, until then a second
  Claude run of a project answers 409. After 048 the one-project mode has only the submit pre-check
  (`project_key_in_flight`) against two runs in one directory.
- *Keys.* agent-git needs a write deploy key for EVERY bound repo in `AGENT_GIT_CREDENTIALS_HOST_DIR`; with one missing,
  `claude_ready` stays false (`_claude_projects_ready`) and the worker claims nothing. No key and no git store is ever
  mounted in the worker (`container_problem`).
- *Limits.* The worker has the limits of the Codex worker: 1 CPU, `cpu_shares: 256`, 3 GB, 768 pids.
- *Tools: files only, no shell.* `AGENT_EXECUTOR_ALLOWED_TOOLS` stays `Read,Glob,Grep,Edit,Write`; `Bash` is refused by
  `tool_problem`, also for executor runs. Claude Code has no OS sandbox here and runs with the worker's uid: a shell
  could read the subscription login in `CLAUDE_CONFIG_DIR`, the worker's database URL in `/proc` and call the agent-git
  socket. A shell needs first what Codex has (`permission_overrides` in `agent/codex_cli.py`): the commands in a sandbox
  that denies `CLAUDE_CONFIG_DIR`, `/proc`, the agent-git socket and the root of the other workspaces; bubblewrap in the
  image; the seccomp and AppArmor profiles of the Codex worker on this container; `settings_guard.py` accepting exactly
  that sandbox setting; a self-test before each run that fails closed (as `sandbox_unavailable`), and a live canary
  check on the server. Until then the tests of a Claude run are left to CI.
- *Boundary.* The workspace volume now holds the directories of all bound projects. The file tools are scoped to the run's
  own directory; an escape from them reaches the other projects' files as well as what "Remaining risk" below lists.
- *Not changed by code:* the models a project may use (`AGENT_PROJECT_POLICY`) and the Claude models with client tools
  (`AGENT_SUBSCRIPTION_CLAUDE_TOOLS_*`) are server settings; a model moves to VERIFIED only after a live tool call.
  Executor runs get no MCP tools (`--strict-mcp-config`).
- *Switching.* Drain the executor runs of `claude-2` (parked ones count) before changing between `*` and a project key or
  removing the overlay: the workspace layout differs. An empty value in `.env` selects `*`; to turn the executor off,
  remove the overlay from `COMPOSE_FILE`. Back to one run per project: drain, apply migration 046 again, deploy the older
  commit of api, workers and agent-git together.

**One-project mode and the first rollout.** Off by default without the overlay. The owner decided on 2026-12-22: login `claude-2` serves only the executor, its first
project is `muai`, and Codex starts with another project. Claude Code has no OS sandbox here and runs with the worker's
uid, so the container is the boundary: it holds the files of ONE project, no deploy key and no git store.

*Containers* (`docker-compose.executor-claude.yml`):
- `agent-git` (`agent/git_service.py`: `serve_git`, `respond`, `served_projects`) alone has the project's deploy key and
  the git stores. No model login, no prompt, no port, `mem_limit` 384m. It reads the database and writes nothing to it.
  Its compose healthcheck asks the API socket and proves only that the process answers; a missing key shows in capacity and the log.
- `agent-worker-claude2` gets the workspace volume and the worker socket of agent-git. Same hardening as before.
- `api` gets a second socket that answers only health and the workspace check. It gets no key and cannot sync or push.
- Both executor containers must use the worker role `aibroker_agent` ([db-roles.md](runbooks/db-roles.md#agent-worker-role-aibroker_agent)).
  The compose file has no fallback for `AGENT_DATABASE_URL`, and `database_role_problem` (`agent/db_role.py`) checks `current_user`:
  with another user agent-git does not start and the worker claims nothing.

*A run.* The worker clears its workspace and calls `sync_run`. agent-git fetches, makes the checkout beside the store and copies
it to the workspace volume (`agent/workspace_copy.py`: `copy_project_tree`). After the CLI ends, `publish_run` has agent-git
copy the files back and commit them (`commit_run_changes`); the worker stores `workspace.publishing`; agent-git pushes
(`push_run_branch`). After a quota wait `base_kept` (`has_commit`) and the run note (`run_files_kept`) decide
whether the run can go on. A lost push is looked up through `confirm_push` until the job's overall deadline. The copy opens directories by descriptor, follows no link and stops at
`AGENT_EXECUTOR_MAX_WORKSPACE_MB`. Events, branch names and `error_class` values are the same as for Codex.
The CLI's file tools do follow links, so a repo with a link that is absolute or could lead out of the project
(`link_leaves_project`) fails the run as `workspace_sync_failed`; the message names the link. Before
the copy for the commit half of `AGENT_EXECUTOR_MIN_FREE_MB` must be free, as while the CLI works; otherwise the
publish fails.

*Finished edits.* When the CLI completes, the worker writes a mark beside the workspace (`note_finished_run`, `<key>.unsaved`). It
goes away when agent-git has answered with the commit, or that nothing changed. If agent-git is away or stops in the middle, the
worker asks for the commit again for about 5 minutes (`COMMIT_WAIT_S`). agent-git then copies the files anew, at most 3 times per run and
process (`COMMIT_COPIES`), and refuses once a push was announced. If there is still no commit, the publish fails, the mark stays, and
the next run moves the files to `.git-store/<key>.unsaved-<run id>` on the workspace volume (`set_unsaved_aside`) instead of
deleting them. The same holds after `workspace_path_refused` and for a worker that stopped before the commit. Nothing deletes these
directories. They take disk: below `AGENT_EXECUTOR_MIN_FREE_MB` new runs end `workspace_disk_full` until an operator
saves and removes them. The worker logs an error for each.

*Imports before the commit.* Before the commit agent-git runs ruff 0.7.4 (`fix_imports`, `agent/executor_lint.py`) on the regular `.py` files this run changed, except `__init__.py`. It applies only the safe fix of I001 (import order), so a CI stop for it is avoided. Unused imports (F401) stay: one may be a re-export, a pytest fixture or be there for its side effect, and the CI names them. It works on the private copy, and the agent's workspace files stay as they are. The settings (`pyproject.toml`, `ruff.toml`, `.ruff.toml`) come from the base commit; those of the branch do not count. Base settings with `extend` are not used and the fix is skipped. No project code runs, and ruff gets no environment of agent-git except `PATH` and `SYSTEMROOT`. The limit is 30 s (`LINT_TIMEOUT_S`). A failure, another version, a missing ruff or the time limit never stops the commit: the files go in as the run left them, and the reason is in `lint` and the agent-git log. If the fix undoes the whole change, nothing is published. Codex runs that the worker publishes itself (`publish_project_changes`) are not fixed. The agent-worker image (`infra/agent-worker/Dockerfile`) installs ruff in the version of `RUFF_VERSION`; change both together. In an image built before that, a published run with changed Python files reports `ruff is not installed`.

*What a process of the Claude container can do with the socket.* The CLI has no shell and no network tool, but the socket has the same uid. A
call names only a run id. agent-git takes the project, repo and message from the database and refuses
a run that is not running, is not an executor run of this project, or already has its workspace. The base commit comes
from its own note beside the store (`noted_base`), written at the sync and kept over a restart: the workers' role can write events, and
a false base would hide changes from the checks. If the `workspace.ready` event names another commit, or the note is gone, commit
and push are refused (`workspace_publish_failed`); a parked run whose note is gone ends as `workspace_lost`. It pushes only
to the run's own branch, and only the commit it made for that run: the `workspace.publishing` event must name full
commit ids, the base the run started from, and the head of that branch in the store. The CLI gets no database URL.

*Remaining risk.* A full escape from the CLI's file tools to the worker's uid can read the worker's database URL. All workers
share that role, so the escape is not limited to this project. It can read the prompts, answers and events
of the agent runs of ALL projects and logins, change their queue and run rows (status, prompt, result) and append
events. A changed prompt reaches the CLI of another run, for example one of Codex in another project. The role cannot
change a run's project, login or `executor_project_key`, and the worker takes profile and project from that column, not
from the request. The deploy keys, the git stores, API keys and project keys stay out of reach. In this one repo
the escape can publish what it writes into the workspace as `office/<project>/run-<id>`. A role per worker would remove the
cross-project part: [db-roles.md](runbooks/db-roles.md#a-role-per-worker-not-built).

Client errors: `GitServiceDown` (call not delivered; the client waits about 20 s for a restart first), `GitServiceSilent` (delivered, no
answer), `WorkspaceInTheWay`. Only the commit is repeated after the first two.

*Project settings.* `.claude/settings*.json` at the top of the repo is not copied into the workspace
(`is_claude_settings`), and what a run changes there is not published. `settings_guard.py` is unchanged.

*Isolation checks* (`agent/claude_executor.py`: `container_problem`, `refresh_isolation`, `isolation_loop`). At start and every
15 s the worker checks: only `agent:claude`; the project is bound to a broker project; file tools only; no deploy keys and no stores in the
container; nothing else on the workspace volume; `no-new-privileges` and an empty capability set; the database user is
`aibroker_agent`; agent-git serves the project (`announce_claude_worker`) and has that database user too. Until all pass it claims nothing (`claude_executor_open`), capacity reads
`enabled: false`, and submit answers 503. A later failure closes the claim but does not stop a run that is on. The log names the reason.

*Which login serves what* while `AGENT_EXECUTOR_CLAUDE_PROJECT` is set (`claude_executor_project`, `reserved_accounts`):
- `claude-2` runs only agent-executor runs of that project (`is_claude_executor_worker`), also while its checks fail.
- Ordinary Claude runs of every broker project use `owner`. While `owner` is paused or at its usage limit there is no second login:
  a `/v1/jobs` run waits as `waiting_quota` until the reset and ends `quota_exhausted` past its deadline;
  a subscription-first job goes back to the API walk; a configured quota failover may still move a job to Codex; a disabled or
  logged-out `owner` fails the run with its own error. Nothing falls back to `claude-2`.
- A project whose policy lists only `claude-2` gets 503 for Claude models. `POST /v1/agent/runs` with
  `account_id: claude-2` and the ephemeral profile gets 503 (`claude_account_problem`).
- Ordinary runs already queued on `claude-2` end `account_unavailable` within 30 s (`fail_reserved_runs`, `reserved_run_problem`).
- Codex may serve the Claude project too (owner decision 2026-12-29). It needs a write deploy key of that repo of its own in
  `AGENT_EXECUTOR_CREDENTIALS_HOST_DIR`: put it there before deploying this. Without it Codex capacity still lists the project, its
  workspace check answers 502 and its runs end `workspace_sync_failed`. agent-git gives this project to
  Claude and to the OpenCode developer (a namespace of its own), never to Codex. One unfinished
  run holds the project for both. An OpenCode developer run holds it only for OpenCode, which has a volume of its own.

*Before enabling, on the server:*
1. Migration 036 is applied, this release is deployed, and `infra/install-deploy.sh` ran after it (exit code 17 of the deploy
   script checks the variables below before a later deploy moves the checkout). `infra/agent-db-role/apply.sh` ran and the
   workers were recreated: `.env` has `AGENT_DATABASE_URL`. The default branch of `muai` is protected on GitHub: the deploy key
   cannot push to it.
2. A write deploy key of the `muai` repo only, as file `<credential>` (0400, uid 10001) plus pinned `known_hosts` in
   `/var/www/aibroker-secrets/agent-git` (`AGENT_GIT_CREDENTIALS_HOST_DIR`). Never copy it to the Codex directory: Codex gets its own.
3. `AGENT_EXECUTOR_REPOS` has `muai` with that `credential` and Office's broker project id. That project's policy allows `claude-2`
   and the model.
4. The owner checked extra usage of `claude-2`: `AGENT_CLAUDE2_PAID_CONTINUATION_VERIFIED_OFF=true`.
5. Egress to `github.com:22`. No unfinished run on `claude-2`.
6. Measure: free memory (about 2 GB were free; agent-git may take 384 MB) and disk (81% was used; one project needs its
   store plus up to three copies of its files for a moment, and `AGENT_EXECUTOR_MIN_FREE_MB` must stay free). Check that `owner` alone carries the
   ordinary Claude load: compare the runs of both logins over the last week with its limits.

*Enable:*
```
# .env
AGENT_EXECUTOR_CLAUDE_PROJECT=muai
COMPOSE_FILE=docker-compose.yml:docker-compose.executor.yml:docker-compose.executor-claude.yml

docker compose --profile agent config --quiet
docker compose --profile agent up -d --no-deps agent-git
docker compose --profile agent up -d --no-deps agent-worker-claude2 agent-worker agent-worker-codex
docker compose up -d --no-deps api
```
Leave out `docker-compose.executor.yml` while Codex is not an executor. Name only workers that were running.
Then in this order: the workspace check for `agent:claude` and `muai` answers 200 with the expected `repo`; capacity reads
`enabled: true`, `free: 1`; one supervised run with a small edit pushes its branch.

*Measure with the first runs:* peak memory of agent-git during the first clone and a sync (`docker stats`; an OOM kill ends the run
as `workspace_sync_failed`, then raise `AGENT_GIT_MEM_LIMIT`); time of sync and publish; disk used by both volumes. Prove the
boundary with canary files (invented text, never a real secret), before real work: a run asked to read a canary in the key directory, in the store
volume and in another project must not get it, and a repo with `.claude/settings.json` must complete. Do the same through links on a
test branch or repo: a link inside the project works, an absolute link and one with `../` out of the project end the run as
`workspace_sync_failed`.

*Rollback.* agent-git goes last: a worker without it cannot publish a finished run or learn what became of a push.
1. Turn off new work in Office. Wait until no executor run of `claude-2` is unfinished; a parked one (`waiting_quota`) counts. Cancel
   what must not wait. This must print 0:
   `docker exec aibroker-postgres psql -U aibroker aibroker -Atc "SELECT count(*) FROM agent_runs WHERE account_id = 'claude-2' AND executor_project_key IS NOT NULL AND outcome IS NULL"`
2. Then:
```
docker compose --profile agent stop agent-worker-claude2
docker compose --profile agent ps -a agent-worker-claude2      # go on only when it says Exited
docker compose --profile agent stop agent-git
docker compose --profile agent rm -f agent-git
# .env: remove docker-compose.executor-claude.yml from COMPOSE_FILE and the AGENT_EXECUTOR_CLAUDE_PROJECT line
docker compose --profile agent up -d --no-deps agent-worker-claude2 agent-worker agent-worker-codex
docker compose up -d --no-deps api
```
`claude-2` then takes ordinary runs again, without the project's volume. A queued Claude executor run ends
`workspace_not_allowed`. The volumes stay: `agent_git_stores` may hold the only copy of a branch whose push failed.
An empty `AGENT_EXECUTOR_CLAUDE_PROJECT` is no rollback: the overlay then selects `*`. Roll back the database role
(`apply.sh rollback`) only after this; the script refuses it earlier.

*An unpushed branch* is in the store `/var/lib/aibroker/git-stores/.git-store/<key>.git` as `office/<key>/run-<id>`. Save it as a bundle
while agent-git runs (it needs no deploy key), then fetch from the bundle in a normal clone, read the diff and push it as a person:
```
STORE=/var/lib/aibroker/git-stores/.git-store/muai.git
docker compose --profile agent exec -T agent-git git --git-dir=$STORE for-each-ref refs/heads/office
docker compose --profile agent exec -T agent-git git --git-dir=$STORE bundle create - refs/heads/office/muai/run-<id> > run-<id>.bundle
# in a clone of the repo:
git fetch ./run-<id>.bundle refs/heads/office/muai/run-<id>:refs/heads/recovered/run-<id>
```
With agent-git gone, use `docker compose --profile agent run --rm --no-deps -T --entrypoint git agent-git --git-dir=...` before the compose file is
removed. A store set aside as `<key>.git.damaged-<time>` is read the same way, as far as git still can. These
commands were not run against a real store.

*Edits of a run that was not published* (`workspace_path_refused`, or a `workspace_publish_failed` before the commit) are only in
the project's workspace until archived. A terminal local-git run calls `_preserve_unpublished` before releasing
its slot; the next sync of an agent-git run moves its marked workspace aside. Both use
`.git-store/<workspace-name>.unsaved-<id>` in the same volume. A shutdown checkpoint that returns to the
queue keeps the original workspace instead. Archive failures are logged and require operator intervention. If that directory exists, skip step 1, use `-C /var/lib/aibroker/executor-workspaces/.git-store`
and `muai.unsaved-<id>` instead of `muai` below, and remove it once the edits are saved. To save them:
1. Turn off new work for this project in Office first, and check that no run of it is unfinished.
2. On the server (for Codex: `agent-worker-codex`):
```
docker compose --profile agent exec -T agent-worker-claude2 tar -C /var/lib/aibroker/executor-workspaces \
  --exclude=.git --exclude=.agent-home -cf - muai > run-<id>.tar
```
3. In a normal clone, with `<base_sha>` from the run's `workspace.ready` event (`head_sha`):
```
mkdir ../run-<id> && tar -xf ../run-<id>.tar -C ../run-<id>
export GIT_INDEX_FILE="$PWD/.git/recover-index"          # the clone's own index and files stay as they are
git read-tree <base_sha>
git --work-tree=../run-<id>/muai add --all
git diff --cached --name-status <base_sha>
git diff --cached --binary <base_sha> -- <reviewed paths> > ../run-<id>.patch
unset GIT_INDEX_FILE
git switch -c recovered/run-<id> <base_sha> && git apply --index ../run-<id>.patch
```
Read the diff before opening the unpacked directory in an editor or an agent CLI: the refused file may be one that
runs there. Name only the paths you reviewed. `.claude/settings*.json` shows as deleted after a Claude run, because it is never copied
into the workspace: leave it out. `out/` and `inputs/` may hold the broker's own files. A person commits and pushes the rest. Then delete
the archive and turn the work on again. The git part was tried on a small local repo, the `docker` command was not run.

*Codex through agent-git.* Its present layout stays. The code supports the switch (`AGENT_EXECUTOR_GIT=agent-git` in the Codex
worker, `uses_agent_git`), compose does not wire it yet: agent-git would need the Codex workspace volume at
`/var/lib/aibroker/run-workspaces/codex` and the Codex project's key, the Codex worker the agent-git worker socket and an empty key directory.
Publish or save unpublished branches of the old store first.

*Both CLIs on one project.* Only the Claude project, each with its own container, store and key. A Claude
run and Codex runs of that project may go at the same time.
**Readiness.** Not verified against a real CLI or GitHub. Only tested on a local bare repo
(`tests/test_agent_executor_profile.py`, `tests/test_agent_git_service.py`), including the publish step; a real push to GitHub is not verified.

## Not done yet

Orchestra's authenticated end-to-end image request and the Claude critic's
receipt of decodable PNG bytes remain. Account-aware CLI catalog discovery
remains later work. Multi-account is done as one worker container per login (see
[Multiple Claude subscription accounts](#multiple-claude-subscription-accounts)).

### Abandoned Claude OAuth refresh lock (2026-10-17)

Claude Code serialises OAuth refresh with an mkdir lock `.oauth_refresh.lock` in its config dir. A CLI killed mid-refresh leaves it behind, and every later run fails with "Failed to refresh OAuth token: another Claude Code process is refreshing it". `ClaudeCLI.preflight` calls `clear_stale_oauth_lock`: it removes only an EMPTY lock directory older than `OAUTH_LOCK_STALE_S` (120 s) and never touches credentials. The `claude auth status` probe is now killed on its 20 s timeout instead of being left holding the lock.


### Saving work on interruption

After the CLI stops, an executor run attempts publication for success, failure, cancellation,
wall timeout and idle timeout. `workspace.publishing` and `workspace.published` precede the terminal
run event. Executor idle time equals its wall time even for requests stored before this change.
A publication error or unknown result is never proof that the branch was sent.
Quota waits retain the same workspace and session without a fresh checkout.

On worker shutdown, `_drain` calls `stop_executor_run` before waiting for its existing drain budget.
The stream stops the CLI, publishes and records usage. For local git, `_requeue_checkpoint` returns the
same run and workspace to pending without a terminal event. A confirmed branch becomes the continuation
base; its workspace note and `workspace.ready` are advanced. A failed push keeps the original base and files.
For agent-git (always Claude), a publication naming a branch ends `checkpoint_resume_required`: PM must
confirm the branch and submit a new run. Its backend permits only one announced publication per run and
keeps a separate trusted base note. Automatic same-run requeue for that backend needs coordinated changes
in `git_service.py` and `run_workspace.py`, outside this task's allowed source scope. It must not be claimed
as complete from these worker changes.
The ownership heartbeat stays active through publication. A hard kill cannot execute a checkpoint:
the next capable worker recovers a kept workspace after ownership expires. Recovery failure is visible
in `workspace.published`; it must not be reported as a successful save.

Office records the branch, commit and remaining work on the same card, including for unsuccessful runs.
Only an authorized PR branch for that card and repository may be continued; Office retains responsibility
for its task lease, fencing and exclusion of another active task's branch. Name validation does not
establish PR ownership. The broker checks repository binding and the remote commit and never force-pushes.
Office's explicit wall timeout remains authoritative; its 3600-second submissions need their separate change.

Release acceptance requires an authorized isolated run interrupted by idle timeout and one by SIGTERM:
verify the exact announced commit on the remote, then resume and verify both sets of edits. Mocked
publication tests do not replace this remote acceptance or deployment verification. No production load test.

Claude names affected tests in its report and keeps its file-only tools. On ready AIbroker PRs
to master, the first [affected job](../.github/workflows/deploy.yml) checks up to three files
ranked by [the PR diff](../scripts/affected_tests.py) in an [offline container](../scripts/isolated_affected.sh).
This includes Claude's changes regardless of the branch name. The normal Postgres run still tests
the entire selection. A report from the worker alone cannot establish that tests passed.

The container reads the exact PR merge tree exported by Git and the Python 3.12 packages from
the job's locked dev environment. Both mounts are read-only. The runner's checkout credentials,
home directory, worker login, Docker socket and database stay outside. Each check starts with
a synthetic SQLite test that needs a package absent from the base image and checks that a fake
login on the host is inaccessible. Missing Docker, a failed probe or a failed test fails the step.
With no related tests, the job reports an empty selection. No new service or Claude tool is required.

PHP needs a supported PHP runtime,
Composer, locked dependencies and project extensions. Node needs a supported runtime, the lockfile's
package manager and locked dependencies. These environments and Postgres are not provisioned here.

The executor compose overlays have the default of the code, `AGENT_EXECUTOR_MAX_WORKSPACE_MB=20480`. It is a ceiling, not
a reservation: `AGENT_EXECUTOR_MIN_FREE_MB=4096` alone decides whether a run may start and go on when disk is short.


### Production acceptance of executor test load

After deploying the worker image and recreating the Codex worker, the operator checks the active CPU quota,
the priorities of test processes, absence of xdist workers and absence of overlapping pytest processes in that
worker. The per-container lock does not serialize different containers. The Claude executor above has no shell
and runs no tests.

The 2026-12-30 owner request requires a measurement with five simultaneous Office cards: load at most 8 and
at least 1 GB of free swap. Baseline supplied by the task at 14:25 UTC: load 18.8 / 11.2 / 8.2, free RAM 196 MB,
swap used 2.6 GB (total/free swap was not supplied). Record the same load averages, total/used/free swap, running
card count, test process count and deployed version before and after; do not infer acceptance from unit tests.

The coordinator must arrange the Vera resource owner's operation on `/var/www/vera3/infra/.env`:
change only the existing `OFFICE_BROKER_EXECUTORS` Claude entry to two concurrent cards after the load controls
are active, then measure after 30 minutes. Raise to four only if load is below 8. This repository does not
change Vera settings. The PM coordinates the related `muai-executor-syncs-master-before-hand-in-20261230`
card: run all affected tests after synchronization, sequentially at low priority; broad suites remain in CI.

### Subscription admission simplification (2026-12-30)

Subscription routes accept every model in the subscription catalog (`AGENT_SUBSCRIPTION_MODELS`
when the model table is empty). Separate verified, canary and attested model lists no longer gate
chat admission or client tools. Provider transport switches, declared vision capabilities,
project dashboard grants, repository bindings, scopes, budgets and quotas remain enforced.
Client tools accept up to 64 calls per run; `AGENT_TOOL_WAIT_S` defaults to 300 seconds.
The deployed environment value must also be checked during release.
These attachment limits apply inside the agent. A reverse proxy's request-body limit can be
lower (the current HTTP limits are documented in [API request limits](api.md)); raising that edge
limit is a separate deployment change and is required to send the full 100 MiB in one request.

GitLab repository support and result-file retention are separate tasks. GitLab needs an explicitly
allowed SSH host and nested repository paths in executor URL validation, host-key configuration,
a named deploy credential, repository binding and end-to-end clone/publish tests. This change does
not alter executor remotes or retention settings.

### Default-branch merges in executor publication

For a continued PR branch, the broker merges the freshly fetched default branch
before the CLI starts. It keeps the original `base_sha` as the remote branch
precondition and as the `workspace.ready` identity. A private merge snapshot is
stored beside the git store and pinned under `refs/office-merges/<run_id>`;
credentials, the index and merge metadata never enter the CLI workspace.
The CLI receives the merged files, including conflict markers when necessary,
the conflict path list (also for non-text conflicts), and an instruction to resolve them and run the affected tests without git.

Publication compares the executor's edits against that snapshot, so upstream
changes are not mistaken for executor edits to protected paths. The resolved
commit has the PR head and the merged default head as its two parents. An empty
executor diff still publishes a pending merge. Existing path restrictions and
workflow patch handling continue to apply to the executor's own changes.
Remaining conflict markers stop publication and request further resolution.

Immediately before announcing a push, the broker fetches the default branch
again and merges it into the candidate commit. A clean merge is silent. A
conflict installs the merge result in the workspace, preserving untracked files,
the CLI home, attachments and local Claude settings. `workspace.published` records
`workspace_merge_conflict`; the worker gives the same adapter a resolution turn
within the original wall deadline and retries publication after completion.
The earlier project prompt remains part of that turn. A timeout or failed
resolution leaves the conflict and private snapshot for recovery; it does not
announce or push an unresolved result.

Both the agent-git service and the worker's existing local git path use this
protocol. The service accepts only a run id and derives the project and branch
from the database. A continued branch is checked against its requested head
before a normal push; no force option is used. A remote update between that check
and the push is subject to ordinary server ancestry checks. Office must serialize
writers to a continued PR branch through its existing task lease and fencing.
The default branch can still move after the final fetch: a later conflict must
return through the existing Office rework route.

The snapshot pin and note are removed only after a confirmed push. An unconfirmed
push retains recovery data. Supported deployments need git with
`merge-tree --write-tree` (git 2.38 or newer). Branch eligibility remains controlled
by `continued_branch`; extending eligibility to another task's confirmed PR branch
belongs to the separate work-preservation task and grants no right to an active
foreign branch or the default branch.

Release acceptance is still a live operation: use two authorized trial Office
cards changing the same documentation line, merge the first PR, return the second
with its conflict, and verify that the server resolves it, retains both changes
and produces a green PR without a laptop. Record the deployed worker and agent-git
image versions, both card ids, PR heads, merge parents, CI and release results.
Deploy the worker and agent-git together; an older service cannot provide this
merge protocol merely because the worker has been updated.
Unit tests or a successful deployment alone do not establish this acceptance.

### OpenCode Go developer (one slot, off by default)

The existing executor endpoints support `capability=agent:opencode` for the
dedicated developer. Capacity returns `slots=1`, an unfinished developer-only
count, its owner account and `opencode_developer_ready`; this flag is true only
when the explicit opt-in, scoped repo binding, git workspace, exact model/login
known unexhausted Go limits and the owner's `AGENT_OPENCODE_BALANCE_OFF_CONFIRMED` are present. A second unfinished developer is rejected
atomically (HTTP 409), even for another project. Ordinary OpenCode tasks are
not counted against the developer slot. Workspace-check uses the same
project-to-repo attestation via agent-git as the other server executors.

Submit an `agent-executor` run with `account_id=owner`,
`model=opencode-go/kimi-k3.1-pro`, the bound `project_key`, empty
`allowed_tools`, and no paid-continuation acknowledgement. The fixed file
tools are mediated by the API, not by the CLI's local scratch. The existing
`workspace.ready` and `workspace.published` events retain their contract.
No shell or test execution is available inside the Go box/API; normal
project branch CI is the verification path. See
[OpenCode developer deployment and restrictions](opencode-login.md#office-developer-profile-opt-in).
