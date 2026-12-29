# Architecture

## Big picture

```
┌─── client projects ────┐
│ any client project     │  HTTPS, X-Project-Key
└──────────┬─────────────┘
           ▼
┌──────────────────────────────────────────────────────┐
│ aibroker-api (FastAPI, async)                        │
│   POST /v1/jobs?capability=...   → queue → LiteLLM   │
│   POST /v1/embed?provider=...    → LiteLLM SDK       │
│                                                      │
│   GET  /v1/health, /admin/*, /dashboard, /login      │
└───┬──────────────────────┬───────────────────────────┘
    │ async pool           │ selector hot state
    ▼                      ▼
┌── aibroker-pgbouncer ──┐  ┌── aibroker-redis ────────┐
│ transaction pooling,   │  │ cache-affinity +         │
│ :6432                  │  │ saturation verdicts,     │
└──────────┬─────────────┘  │ fail-open (64MB LRU)     │
           ▼                └──────────────────────────┘
┌─── aibroker-postgres ─────────────────────┐
│ projects, api_keys, leases, usage_log,    │
│ audit_log, deep_jobs, provider_observations│
└───────────────────────────────────────────┘
           ▲
           │
┌──── aibroker-monitor (loop) ─────────────┐
│ every 600s pings keys due this sweep     │
│ with the cheapest provider call. Marks   │
│ dead / sets cooldown. Telegram alerts on │
│ state flip via @aibzapleo_bot.           │
└───────────────────────────────────────────┘
```

**Connection pooling (2026-07-16).** All routine DB traffic from `api` and
`monitor` goes through the `aibroker-pgbouncer` container (transaction
pooling on port 6432 — `DATABASE_URL` points at it), so ~15 real Postgres
backends serve every app-side connection. The one exception is
`DIRECT_DATABASE_URL` (`postgres:5432`): the deep-jobs dispatcher's
asyncpg LISTEN connection needs a pinned backend — NOTIFY subscriptions
silently die under transaction pooling. Sizing, rollback, and the
prepared-statement caveat live in **Connection scaling** in
[deploy-ops.md](deploy-ops.md).

**Adaptive probe cadence (2026-07-12).** Probing EVERY key every sweep was
self-harm: 144 sweeps/day × ~75 keys ≈ 10.8k real `max_tokens=1` completions
a day spent on liveness alone. `_should_probe` now probes ALIVE keys only
every `_ALIVE_PROBE_EVERY_N=6` sweeps (once/hour); DEAD or in-cooldown keys
every sweep — they're the ones whose state needs re-confirmation, and
auto-revive depends on it. Micro-RPD skip: a provider whose effective
req/day quota (manual > discovered > `PROVIDER_QUOTAS` seed) is under
`_MIN_RPD_FOR_LIVE_PROBE=200` never gets an ALIVE key live-probed at all —
sambanova's `req_per_day=20` meant probes alone exceeded a key's entire
daily quota, and gemini free (~1500/day) lost ~10% of budget to probing;
dead/cooldown keys of those providers are still probed (reviving is worth
one call).

**Paid-tail alert (2026-07-12).** After the probe pass, `tick()` runs
`_check_paid_tail`: for each capability in `_PAID_TAIL_CAPS` — derived by
`_paid_led_capabilities()` as the chains whose HEAD is a paid provider
(currently only `chat:sales`; every free-first lane is excluded on purpose) —
it checks whether ANY provider in
`chain_for(cap)` still has at least one usable paid key — `is_active`,
`is_alive`, not in cooldown, correctly scoped, and not over its daily cost
cap (same freshness rule as `FRESH_DAILY_COST_SQL`). If none is left, the
capability is silently free-only — a throttled Telegram alert fires, keyed
`paid_tail:<capability>` so the notifier's `recover()` auto-clears it the
moment a paid key comes back.

**Cooldown revives a dead key too (2026-07-03).** `monitor.tick()`'s three
verdicts (`alive`/`cooldown`/`dead`) used to treat `cooldown` (429) as
orthogonal to `is_alive` — only a clean `alive` verdict reset `is_alive=True`.
A key marked dead once could get stuck there forever: `pick_and_reserve`
excludes `is_alive=False` from real traffic, so only the monitor's own tiny,
infrequent probe could prove it alive again — and if *that* kept landing on a
429 window (a real risk for tight-quota trial keys, e.g. cohere), the key
never got the clean `alive` reading it needed. A 429 already proves the
credential is valid (auth passed, just rate-limited) — `cooldown` now also
sets `is_alive=True` and fires the same `recover()` alert as `alive` does.

## Operating modes

### Proxy mode (default for LLM)
`POST /v1/jobs` (chat, async submit+poll) and `POST /v1/embed` (sync) — broker
holds the keys, calls the provider through LiteLLM, returns text + cost meta.
Client never sees the API key. (Sync `POST /v1/chat` was removed 2026-07-10 —
`410 Gone` → use `/v1/jobs`.)

### Vending mode — REMOVED (2026-07-12)
`POST /v1/key` used to hand out plaintext provider tokens under a short lease
for providers the broker "didn't know the wire format" of. LiteLLM covers every
provider we run, the endpoint had zero production callers, and its body was an
untested plaintext-token-exfiltration surface — deleted (the vending route
module, its tests, `VENDING_RATE_LIMIT_PER_MINUTE`). The `leases` table and
`usage_log.lease_id` column stay in the DB as historical data — no destructive
migration.

## Terminal-write resilience (2026-07-12)

By the time the broker records a successful provider call, the money is already
spent — so the two terminal writes (`selector.record_usage`, deep-job
`_finish`) are wrapped in `db/resilience.retry_terminal_write`: up to 3
attempts with short backoff on TRANSIENT connection failures only
(OperationalError / InterfaceError / invalidated connections). Non-transient
errors (IntegrityError…) surface immediately — they're bugs, not blips. Before
this, a Postgres restart at the wrong instant produced a billed-but-unrecorded
call and a client 500 for a response the broker had already paid for.

`litellm` is PINNED (==1.103.2, in pyproject and `requirements.lock`, which the Dockerfile installs): the provider-error
classification (`classify_provider_error` + cooldown sign tables) is calibrated
against version-specific litellm behaviour — e.g. cohere quota-429 arriving as
`APIConnectionError`. A silent minor bump can reshuffle exception classes and
quietly break cooldown/failover; upgrades must re-run the integration suite
deliberately.

## Stale prepared statements (2026-10-13)

Raw-SQL statements on application tables use explicit column lists, not star projections:
`selector._KEY_COLS` (key pick) and `job_queue._JOB_COLS_SQL` (job claim), built from the ORM
`__table__.columns`. Behind pgbouncer, a `RETURNING *` changes result type after `ADD COLUMN`
and fails with `InvalidCachedStatementError`. Under pgbouncer the explicit column lists are the
fix, plus the operator step (terminate idle pgbouncer backends) after DDL.
`db/resilience.retry_stale_statement` (key pick, job claim, job finish `deep_jobs._finish`;
one retry in a fresh transaction; `is_stale_statement_error` is the matcher) is only a safety
net for direct connections: pgbouncer reuses the server statement by query text, so there the
retry probably does not help. See
[deploy-ops.md](deploy-ops.md#migrations-vs-pgbouncer-prepared-statements-2026-10-13).

## Module map (core refactor 2026-10-03)

One provider = one registry entry; one attempt = one template. Design note:
[design/core-refactor.md](design/core-refactor.md); how to extend:
[how-to-add-provider.md](how-to-add-provider.md).

```
routes/proxy.py            thin: auth → scope → validate pin (400) → delegate; GET /v1/models
  │  │
  │  └─ routes/live.py             live_endpoint, LiveStart, SocketClient (WebSocket /v1/live)
  │
services/llm_service.py    the WALKS: run_chat (chain / pinned steps / affine leg),
  │                        run_embed, run_decision, run_transcribe, run_speech, run_live, run_video
  │
services/live_service.py   live sessions: run_live, relay, LiveRequest, LiveOutcome, LiveFailed,
  │                        LiveClient (receive, send_audio, send_event), Transcript (add, cleaned)
  ▼
services/attempt.py        ONE key attempt: reserve → decrypt → call → release → gate →
  │                        record usage (+request_id) → re-pin affinity; one error path
  │   uses
  ├─ providers/transport.py        Chat/Embed/Transcribe/Decide/Live Protocols; call_llm/embed/
  │    │                           transcribe/decide/open_live dispatch on ModelSpec.transport
  │    ├─ litellm_client.py        litellm chat / embed / whisper / chat-audio
  │    ├─ gemini_asr.py            gemini-3.5-transcribe + in-transport fallback
  │    ├─ gemini_tts.py            gemini-3.8-flash-tts (raw HTTP, /v1/speech)
  │    ├─ gemini_tts_stream.py     the same TTS as a stream (raw HTTP, /v1/speech/stream, PCM parts)
  │    ├─ gemini_voice_reply.py    one short reply text for a live call (raw HTTP, /v1/voice/reply)
  │    ├─ gemini_live.py           GeminiLiveSession (setup, send_audio, send_text, events, close, billed_usage; PcmBytes counts sent/received PCM for billing) / GeminiLiveTransport / connect_gemini_live (WebSocket, /v1/live)
  │    ├─ gemini_video.py          gemini-omni-1.2-flash, Interactions API (raw HTTP, /v1/video/jobs): GeminiVideoTransport / generate_via_gemini
  │    └─ decisions.py             OpenRouter decisions endpoint
  ├─ providers/registry.py         ProviderSpec / ModelSpec / ProbeSpec + views (LEAF)
  │    └─ providers/provider_specs/       one provider definition per module
  ├─ providers/catalog.py          pin-able models, resolve_pin, /v1/models rows
  ├─ providers/cost.py             litellm pricing + registry overrides, per-minute audio
  ├─ providers/prompt_cache.py     anthropic marks, cache-token parsing, stable cache key
  ├─ providers/adapters.py         per-provider REQUEST quirks (instances live on the specs)
  ├─ providers/provider_errors.py  sign tables (scoped signs come from the specs) + verdicts
  ├─ providers/public_errors.py    client-facing text of a failed provider call (scrubbed; full text stays in the log)
  ├─ routing/chains.py             capability → provider ORDER + scope (policy)
  ├─ routing/queues.py             route queues: QueueVersion / QueueStep, problems + validated (rules, policy only)
  ├─ services/route_queues.py      route queues at run time: resolve (submit cache; the worker reads fresh and gets QueueUnavailable on a read error), queue_slot (Redis leases via lease_acquire / lease_release), route_payload; tables in db/queue_models.py (RouteQueueRow, RouteQueueVersionRow)
  ├─ routing/selector.py           key pick (SKIP LOCKED), record_usage, only_key_id
  ├─ routing/affinity.py           key pin + route pin (shared_state, fail-open)
  ├─ routing/cooldown.py, circuit.py, cost_guard.py, shared_state.py
  └─ telemetry/request_context.py  request_id contextvar (X-Request-Id)
```

Where each former table went: see the mapping at the top of
[routing.md](routing.md). Request flow additions: the ASGI middleware binds a request id
(`job-<id>` for queued jobs); `pick_and_reserve(only_key_id=…)` serves the affine leg;
pinned models walk `_pinned_steps` (free keys first, then paid, fixed rank order).

## Request flow (chat is async-only since 2026-07-10)

Routes are thin (`routes/proxy.py`): authenticate, gate scope, delegate to
`services/llm_service`, shape the response. All orchestration lives in the
service (SRP — no business logic in the route layer).

**Chat runs through the async job queue, not a sync call.** `POST /v1/chat`
was removed (returns `410 Gone`); clients submit `POST /v1/jobs?capability=X`
and poll `GET /v1/jobs/{id}`. The dispatcher (see "Async jobs" below) claims the
job and runs `run_chat` — the SAME orchestration described here. `embed` and
`transcribe` stay synchronous on `/v1/embed` / `/v1/transcribe` (fast, no proxy
read-timeout problem). So the steps below are what the DISPATCHER does per
claimed chat job:

1. Client submits `POST /v1/jobs?capability=chat:fast` with `X-Project-Key`;
   the dispatcher later claims the pending row.
2. `auth.require_project` (at submit) looks up project by hashed key, attaches scopes.
3. Submit checks the capability is a known async-job capability (else 400) and
   the project holds `scope_for(capability)` (else 403) — `vision` needs
   `llm:vision`, `chat:edit` needs `llm:edit`, not a blanket `llm:chat`.
4. `services.llm_service.run_chat` walks `chain_for(capability)`. For each
   provider:
   - `selector.pick_and_reserve(provider, scope_for(capability),
     project_id=…)` does atomic `SELECT … FOR UPDATE SKIP LOCKED`, ordering
     `is_reserve, saturated, affinity, random()` so reserved keys are picked
     last (the reserved-lane mechanism) and, among equally-eligible keys, the
     one that last served this (project, provider) wins — keeping the
     provider-side prompt cache warm (see **Selector** in
     [routing.md](routing.md), 2026-07-12). Touches `last_used_at` in the
     same TX.
   - `cost_guard.reserve_cost` validates per-key + per-project + global daily
     caps. The worst-case cost is RESERVED before the call and released after
     (`release_cost`). A
     successful call books its real cost; a **timeout** books the reserved
     ESTIMATE (not $0) — the provider generated and billed a response we never
     received, so the daily cost cap must see that spend or it stays blind and
     never stops the key (fix 2026-07-12: Google billed $122 on the paid gemini
     key while the broker recorded $2; `is_timeout` gates this). Pre-processing
     rejects (429/auth/503) cost nothing and stay free.
   - `transport.call_llm` dispatches through the model's transport (litellm for
     most providers, raw HTTP for gemini-ASR, gemini-TTS and gemini-video), applying the provider's
     **adapter** first (see below). Steps reserve → call → release → gate →
     record → affinity are ONE template, `services/attempt.run_attempt`, shared
     by chat, vision, embedding, transcription, decisions, speech and video.
   - `classify_provider_error`: 429 → cooldown (provider-signal first: the
     retry-after hint, then UTC midnight for daily quotas, then per-provider
     adaptive backoff — `routing/cooldown.py`); 401/403 → mark dead.
   - JSON quality gate: a JSON request whose body doesn't parse is billed but
     treated as a failure → next provider.
   - On success → `selector.record_usage` writes usage_log + bumps counters.
5. Walks to the next provider on failure. Returns 503 if all exhausted. The
   success response includes the chosen key's `key_label` for client-side
   cost/usage display.

## Provider adapters (2026-07-10)

Providers differ in small, specific ways LiteLLM doesn't paper over: deepseek
rejects the strict `json_schema` sub-type (downgrade to `json_object`), gemini
2.5 needs `reasoning_effort=disable` on JSON so thinking doesn't truncate the
object, cloudflare needs an account-scoped `api_base`. Each quirk used to be
another `if provider == …` branch in `call_llm`. They now live one-per-provider
in `providers/adapters.py`: `adapter_for(provider)` returns a `ProviderAdapter`
with two no-op-by-default hooks — `prepare(model, kwargs)` (request-shape
quirks, applied inside `call_llm`) and `key_extra(account_id)` (per-key kwargs
like cloudflare's api_base, applied by `run_chat` via `extra_for_provider`).
Adding a provider's quirk is a new adapter class, not an edit to the shared
call path (open/closed). The default adapter is a no-op, so providers with no
quirks need no entry.

## Provider error classification (2026-07-12)

The error-verdict logic lives in `providers/provider_errors.py` (extracted from
`services/llm_service.py`): the incident-calibrated sign tables
(`_RATE_LIMIT_SIGNS`, `_AUTH_SIGNS`, `_BILLING_DEPLETED_SIGNS`, the
provider-scoped maps), `classify_provider_error(exc, provider)`,
`is_model_unavailable(exc)` (404/model-gone → skip provider, don't penalize the
key) and `is_timeout(exc)` (billable holds — see the cost-cap note above).
`llm_service` re-exports `classify_provider_error` for existing import sites;
the WHAT-to-do-about-it side (`_penalize`: cooldown vs mark_dead) stays in the
orchestrator.

## Async jobs — the drained queue (2026-07-10)

The chat path. Sync `/v1/chat` was removed (`410 Gone`); every chat now goes
through the drained queue, which guarantees an answer without holding a
connection (a slow/oversubscribed provider can 504 a sync call before the
broker finishes its fallback chain). See `docs/api.md`.

- **Submit = enqueue.** `POST /v1/jobs?capability=X` (`routes/proxy.py`) →
  `services/deep_jobs.submit_job` inserts one `pending` row in `deep_jobs` and
  returns a `job_id` immediately. That's it — a cheap durable INSERT that
  always succeeds, whatever the provider pool is doing. (`/v1/deep` is a
  backward-compatible alias for `capability=chat:deep`.) `POST /v1/jobs?queue=<name>` runs the job on a
  route queue (`routing/queues.py`, `services/route_queues.py`): the queue's steps replace the capability
  walk, the job stores `request.queue`, and the poll returns `route`. See [routing.md](routing.md#route-queues-2026-12-18).
- **Dispatcher = drain.** `services/job_queue.py`'s `dispatcher_loop` runs once
  per uvicorn worker (started from the app lifespan). Woken instantly by
  submit's `pg_notify('aib_jobs')` via a dedicated asyncpg LISTEN connection
  (2026-07-12 — kills the old up-to-1s claim-latency floor; a timed
  `_IDLE_POLL_INTERVAL_S`=5s poll stays as the fallback so a missed NOTIFY can
  never stall jobs; on SQLite no listener starts and it degrades to plain
  `_POLL_INTERVAL_S` polling), it claims up to `JOB_MAX_CONCURRENCY` eligible
  `pending` rows — an atomic
  `UPDATE … WHERE id IN (SELECT … FOR UPDATE SKIP LOCKED) RETURNING <explicit
  column list>` (`_JOB_COLUMNS`, guarded by a test against the model), so the
  workers never double-claim — flips them to `running`, and runs each through
  the SAME `run_chat` the sync path uses. Before running a claimed job the dispatcher checks that its project
  is still active (`services/project_gate.py`); a deactivated or deleted project ends the job
  `project_disabled` with no provider call, and `run_attempt` re-checks before each provider attempt of a
  queued job. The check is `project_enabled` (the live `is_active` flag; a missing project counts as disabled).
  `queued_job()` marks the attempts made for a queued job, and `check_queued_attempt`, called by `run_attempt`,
  raises `ProjectDisabled` for such an attempt. The dispatcher returns the request-cap unit through
  `return_request` (in `services/request_cap.py`) when the job never reached a provider. A job whose call went
  out is never reported as `project_disabled` (see [budget-reservations.md](budget-reservations.md));
  `is_disabled` and `QueuedJob` / `note_call_sent` in the same module carry that state, and
  `SENT_CALL_NOT_RETRIED` names the failed-sent case. The LLM dispatcher's `fail_disabled_project_runs`
  (`agent/runs.py`) ends pending agent runs of disabled projects. On success → `done`; the client's
  next `GET /v1/jobs/{id}` poll reads the result row from Postgres (works on
  whichever worker answers).
  *Slot refill:* every in-flight job task carries a done-callback that sets the
  dispatcher's wake event, so a finished job frees its slot and the next claim runs
  at once instead of waiting for a NOTIFY or the idle poll. The stale-`running`
  requeue sweep runs on startup and then at most every `_REQUEUE_STALE_EVERY_S`=60 s
  (its window is 25 min), not on every tick.
  *Poll read:* `get_job` returns a `JobView` built from explicit columns plus the three
  JSON paths the poll routes use (`request->model`, `account_id`, `client_job`), so a
  poll never loads the multi-KB `request` JSONB (prompts, base64 audio); the poll
  response is unchanged. *Terminal write:* `_finish` is one
  `UPDATE … WHERE id=:id [AND started_at=:expected]` (no row load); the claim fence is the
  `started_at` predicate and the transcription `audio_b64` is nulled in the same statement
  (`jsonb_set` on Postgres, `json_set` on SQLite). *Submit NOTIFY:* `pg_notify` is queued
  on the INSERT's own session (inside a SAVEPOINT, best-effort) and delivered at its
  commit, not from a second session after it.
- **Resilience (why a queue, not fire-and-forget).**
  - *Survives a deploy.* On a graceful SIGTERM the dispatcher waits `JOB_SHUTDOWN_GRACE_S`
    (default 5 s, max 8 s) for in-flight calls, then returns the jobs it still holds to
    `pending` via `release_claimed_jobs()` (`running` → `pending`; see deploy-ops.md; a paid call it interrupts counts toward the
    worker-death cap below). A
    `running` row whose worker was hard-killed (SIGKILL, crash) is detected
    (`started_at` past `_STALE_RUNNING_S`) and re-queued by the next tick —
    a few minutes of broker downtime delays answers, never drops them.
  - *Worker-death retry limit.* The stale reclaim caps dead-worker losses per capability
    (`job_queue._max_worker_deaths`, counted in `deep_jobs.worker_deaths`): video and image use
    `VIDEO_MAX_RETRIES` and `IMAGE_MAX_RETRIES` (2), transcription `_TRANSCRIPTION_MAX_WORKER_DEATHS`
    (2), and everything else `JOB_MAX_RETRIES` (8). Capacity waits and failed attempts do not
    count. A paid image call that times out (`ImagePaidTimeout`) is not counted here: it ends in `error` with `IMAGE_UNKNOWN` and is never re-run (see api.md, image section). A graceful shutdown counts only when it interrupts a paid provider call (paid-tier key,
    or a free key on a paid OpenRouter model) that was still in flight, or had answered without its
    result being stored: past the cap the job ends in `error` ("gave up after repeated interruptions
    of a paid call"), and a job with `cancel_requested` is not ended this way. Free-key calls, jobs
    that never reached a provider and paid calls that had already failed with an error are not
    counted (a timed-out paid image call ends with a held budget instead, see above); video calls under the media_dispatch fence follow the receipt rules. The flag is `PaidCall.sent` (dataclass in `services/attempt.py`): `run_attempt` sets it when a paid call goes out and resets it if the call ends in an error, unless the error has `may_still_bill` (a timed-out image call: no answer, but the provider may charge); `release_claimed_jobs()` reads it at shutdown. A stale reclaim still bumps `retry_count`, so the failed-attempt caps
    and the final paid-tier retry are unchanged. A video job with a known provider receipt past
    the video cap is parked for manual reconciliation, not reclaimed.
  - *Maintenance sweeps are isolated.* Stale requeue, job retention, speech audio purge and log
    retention each run through `_run_sweep`. A failure is logged and never stops claiming or
    another sweep. A failed stale requeue is retried after an exponential backoff (1 s, up to
    30 s); a failed purge waits for its next scheduled round.
  - *Backpressure.* A flood of submits no longer means a flood of concurrent
    provider calls — at most `JOB_MAX_CONCURRENCY` per worker; the rest wait.
  - *Retries transient no-capacity.* If `run_chat` returns None (whole pool
    cooling), the job is re-queued with exponential backoff (`run_after`,
    `retry_count`) up to `JOB_MAX_RETRIES`, then errors. The queue drains as
    capacity frees up.
  - *Interactive jobs wake when a key recovers.* The backoff is the same for both priorities, so
    before each claim `services/early_retry.py` (`claim`, `due`, `finished`, `Due`) looks for one interactive chat job in backoff whose
    free key stopped cooling after its last attempt, and runs it at once. One early attempt at a
    time per API process (there are two; one job never runs twice at once) and one per recovery.
    It walks free keys only, no paid step and no subscription, and skips jobs with `key_tier` paid or subscription; only an
    answer ends the job. It spends no retry and does not move the regular schedule, not even when a restart interrupts it. While every key
    is cooling nothing runs early.
  - *Content failures.* If every provider returned a billed EmptyBody /
    InvalidJSON and nothing transient happened, `run_chat` returns
    `CONTENT_FAILED` and the job gets only `JOB_MAX_CONTENT_RETRIES` (default 1)
    retries before erroring - see docs/routing.md "Content failures".
- **Trace, idempotency, cancel (migration 020).** `deep_jobs` carries `trace_id`,
  `labels`, `idempotency_key` and `cancel_requested`. `submit_job_ex` stores them
  (never in `payload_hash`), tags the job log lines with them only as a fingerprint
  (`log_tag`: `trace#<sha256[:12]>` and the label COUNT - never the raw client values), and with an
  `Idempotency-Key` skips the in-flight dedup: an existing job for the same
  `(project, key)` is returned (`replayed`), a different payload raises
  `IdempotencyConflict` (409), and a lost insert race on the partial unique index
  returns the winner. Keyless submits (the in-flight dedup) are atomic on PostgreSQL too:
  a transaction-level advisory lock on `payload_hash` serialises their look-and-insert.
  Cancel lives in `services/job_control.py`
  (`POST /v1/jobs/{id}/cancel`, `POST /v1/jobs/cancel`): a `pending` row becomes the new
  terminal status `cancelled` under `SELECT … FOR UPDATE` (so it is either cancelled or
  claimed, never both); a `running` row only gets `cancel_requested`. `run_chat` takes a
  `should_stop` callback polled before every provider attempt (`CANCELLED` sentinel), and
  `_execute` / `_requeue_or_fail` also honour the flag, so a flagged job ends `cancelled`
  instead of retrying. A provider call already in flight is not interrupted and may be
  billed. `agent:*` jobs go through `agent.runs.cancel_run`. `cancelled` is terminal like
  `done`/`error`: never claimed, never stale-reclaimed, pruned by retention.
  Code map: `services/job_meta.py` (`check_token`, `check_labels`, `resolve_trace_id`,
  `log_tag` — one validator for body fields and headers); `services/deep_jobs.py`
  (`build_request` = the hashed payload, `find_by_idempotency_key`, `replayed_job_id`,
  `submit_job_ex` -> `SubmitOutcome`, `IdempotencyConflict`); `services/job_control.py`
  (`cancel_job` -> `CancelResult`, `cancel_matching` -> `BulkCancel`, `cancel_flag`,
  `AgentCancelForbidden`); `services/job_list.py` (`list_jobs` -> `JobPage`, keyset paging with a
  high-watermark snapshot; `Cursor`, `encode_cursor`, `decode_cursor`, `BadCursor`: the opaque cursor);
  `routes/jobs_control.py` (`jobs_list` = `GET /v1/jobs?label.k=v`, `jobs_cancel`, `jobs_cancel_bulk`,
  request/response models `JobListItem`, `JobListResponse`, `BulkCancelRequest`, `CancelResponse`, `BulkCancelResponse`;
  `known_job_id` = the route-level replay lookup before pin validation and admission,
  `idempotency_conflict` = the 409 `idempotency_key_conflict` body with `existing_job_id`).
- `drain_once()` is one deterministic pass (claim + run to completion) — what
  the loop repeats, and what tests drive directly.
- Queue state lives on `deep_jobs` (migrations 008 `capability`, 009
  `started_at`/`retry_count`/`run_after` + claimable index). The DB-touching
  code is Postgres-only (SKIP LOCKED / `make_interval`), covered by the
  Postgres CI job (`tests/test_job_queue.py`) and `# pragma: no cover`'d for
  the SQLite diff-cover run.

## Long-poll waiters (`services/job_wait.py`)

`GET /v1/jobs/{id}?wait=N` and `POST /v1/jobs/wait` (contract in [api.md](api.md), "Long-poll job results")
hold no DB session and no thread while they wait. Each waiter registers an `asyncio.Event` per job id in
its API process and sleeps on it. Three things set the event:

- **Redis pub/sub (fast path, sub-second).** Every terminal write through `deep_jobs._finish` (chat,
  structured, vision, transcription, image, video, vivix) publishes the job id on the Redis channel
  `aib:jobs:terminal`. One subscriber task per API process wakes the matching waiters.
- **Per-process sweep (safety net).** While anyone waits, one query per second checks all ids being
  waited on for a terminal status. It catches transitions written by paths that do not publish
  (stale-run reaper, agent runs, media reconciliation) and Redis outages. Its cost is bounded per process,
  not per waiter, and it does not run when nobody waits. The sweep and the Redis subscriber are each
  started only if not already running: one shared task per process, never restarted by new waiters.
  Without `REDIS_URL` only the sweep runs.
- **Lost wake-up guard.** A waiter registers its events first and only then does the one DB re-check,
  so a transition that lands in between is caught by that check.

Without `REDIS_URL` the module runs sweep-only, which means about a 1 s wake-up. A Redis outage costs
only that latency. Waits are capped at 25 s, below the 120 s `proxy_read_timeout` that `infra/nginx-aib.conf`
already sets on these paths, so no nginx change is needed.

**Code map.** `wait_any()` registers an `asyncio.Event` for each id, then re-checks the DB once, and sleeps
until an event fires or the wait ends. `publish_terminal()` is called by `deep_jobs._finish` and publishes
the id on Redis (it also wakes local waiters directly). `terminal_ids()` is the status check used
by the waiter and by the sweep; it queries in batches of 10,000 ids (asyncpg caps one statement at 32767 bind parameters). `TooManyWaiters` is raised when a project holds `MAX_WAITERS_PER_PROJECT`
open waits and maps to HTTP 429. `get_jobs()` is the batch form of `get_job`, used by `POST /v1/jobs/wait`.
The route handler `jobs_wait` (in `routes/proxy.py`) takes the request model `JobsWaitRequest` and returns
`JobsWaitResponse`.

**Response budget.** The route reads the listed jobs with `get_jobs(results=False)`, which leaves
`result_text`/`result_meta` unloaded; `over_budget()` then decides, from sizes computed in the database,
which finished jobs fit one `POST /v1/jobs/wait` response (16 MiB, `MAX_RESPONSE_BYTES`), and only those
results are loaded.

## Owner model table (migration 042)

The list of models and providers is read from `broker_models` and `broker_providers` and laid over the
registry (`providers/model_table.py`). Each process re-reads it every 10 seconds
(`services/model_refresh.py`); the list in `providers/provider_specs/` is the seed and the fallback.
The owner changes it from the console (`/management/models`). See [model-table.md](model-table.md).

## Tests & CI

`.github/workflows/deploy.yml` runs on PRs targeting `master` and on pushes to
`master`: a pull request runs the tests of its change on Postgres. After the merge
`.github/workflows/full-tests.yml` runs the whole suite without holding the deploy, one run at a time; only the newest merge waits.
Its SQLite job checks repo-wide and changed-line coverage in one run. Three integration shards use real `postgres:16` services to cover
Postgres-only paths including selector, reserved lane, monitor, and bootstrap.
`conftest` binds the engine to `DATABASE_URL` (NullPool on Postgres so the sync
TestClient's event-loop portal doesn't collide with pooled asyncpg connections).
`.github/workflows/ci.yml` runs the standalone suites on demand and for PRs
targeting branches other than `master`.

## Dashboard

`/dashboard` (Telegram-login or `X-Admin-Key`) renders single-page HTML:

- KPI cards: spend today vs global cap, calls 1h, project count, key count.
- Provider summary line (alive / dead / total per provider) + a red
  **⚠N/1h** badge showing last-hour error count per provider, so a 429-storm
  is visible at a glance instead of only in the logs.
- Projects table — `id, name, scopes, active, daily cap, key prefix,
  actions`. Each row has inline **edit** that swaps the row for a form
  with `name`, `allowed_scopes` (checkbox group — same `_scope_checkboxes`
  widget the key forms use, validated against `_KNOWN_SCOPES`; was a raw
  comma-separated text input with no validation until 2026-07-05),
  `daily_cost_cap_usd`, `owner_email`.
- API keys table — `id, provider, label, tier, status, used, $/cap, errs,
  actions`. The `$/cap` cell shows `used / cap` with a coloured progress
  bar (blue < 70 % → yellow < 90 % → red). Inline **edit** form lets
  the operator rename the key, change tier/scope/cap, and optionally
  rotate the token in one shot. Old buttons (enable/disable/delete)
  stay.
  **Status detail (2026-07-05).** `status` used to be just "жив"/"пауза"/
  "мёртв" with no way to tell *why* — "no money" and "rate limited" both
  showed as a generic red/yellow pill, and a paused key gave no hint of
  when it'd recover. `api_keys.last_error` (short human reason: a probe
  hint like `no funds`/`rate limit`, or the real exception text truncated
  to 200 chars) is now set by both real-traffic failures
  (`services/llm_service.py:_penalize`) and the background monitor
  (`monitor.py:tick`), and cleared back to `NULL` the moment a key is
  confirmed alive again. Dead keys show the reason; cooldown keys show the
  reason **and** the actual `cooldown_until` time (same day → `HH:MM UTC`,
  otherwise `MM-DD HH:MM UTC`) — both as a small line under the pill and
  as a hover tooltip. **Friendly labels (2026-07-05):** `_friendly_reason`
  maps known raw signatures to a short actionable EN/RU label instead of a
  raw litellm dump — e.g. Anthropic's "credit balance is too low" (and
  other billing-exhaustion phrasings) renders as "top up balance"/
  "пополнить баланс", DeepSeek's "response_format type is unavailable" as
  "provider feature outage"/"сбой фичи у провайдера". Display-layer only
  (doesn't affect `classify_provider_error`'s routing decisions) — an
  unrecognized error still falls back to a truncated raw-text slice, and
  the full raw text is always in the tooltip regardless.
- All table headers are clickable for client-side sort (asc → desc → asc).
  Each cell uses `data-sort` for the canonical comparable value, so
  monetary or status text doesn't break ordering.

**Dashboard overview load performance (2026-07-01).** The all-time default load (no
date filter) was taking up to ~30s once `usage_log` passed ~450k rows:
`range_stats` and `proj_spend` each did a separate full-table `SUM`, and
`created_at::date = ...` casts made the "calls last 1h" / "tokens today"
queries non-sargable even with an index. Fixed without changing the response
shape:

- `range_stats` + `proj_spend` merged into **one** `GROUP BY project_id` scan;
  the range-wide grand total is a cheap in-Python sum over the handful of
  per-project rows, not a second table scan.
- Date-range and "today" bounds are computed in Python as half-open
  `created_at >= start AND created_at < end`, never `::date`-cast — sargable
  against a plain `(created_at)` index (migration 005, `CONCURRENTLY`).
  **Gap found and fixed 2026-07-05:** migration 005 was written and
  documented here but had never actually been run against prod — only the
  three composite indexes existed, none of which lead with `created_at`
  alone, so the "calls last 1h" / "tokens today" queries were still doing
  a near-full-table index scan. Applied live: one such query went from
  264ms to 0.88ms on 850k+ rows.
- The 6 independent queries (projects, keys, range+proj totals, calls/1h,
  tokens/today, provider summary) run concurrently via `asyncio.gather`, each
  on its own pooled connection (`get_session()` per fetch) — a single
  `AsyncSession` can't run overlapping statements. `pool_size=10 +
  max_overflow=20` comfortably covers 6 concurrent connections per load.

**Project drill-down** (`/dashboard/projects/{id}?range=1h|4h|12h|24h|7d|30d`): KPI cards
(calls, spend, tokens, avg latency + success %, prompt-cache when active),
breakdown cards by provider / model, a combined **capability + workflow**
card (2026-07-10: merged into one `.brk-card` — capability on top, workflow
below, split by a horizontal rule — they're both small slices of the same
calls and don't need a full grid cell each), and a **latency-distribution
histogram** (calls per latency bucket: `<250ms … >30s`, bars scaled to the
busiest bucket). The workflow half attributes cost/calls to each caller task
(`triage`, `rel_extract`, `coach_edit`, …) — the data was always in
`usage_log.workflow`, now surfaced so "where are we spending" isn't a manual
query.

Each capability/workflow **row** also carries a mini ok/error histogram
(`_sparkline_svg`, 2026-07-10): 24 thin stacked bars —
blue=ok, red=error — spanning the selected range, so an error burst on one
specific capability (e.g. `chat:smart` timing out) is visible per-row without
switching to the latency histogram, which isn't filtered by capability/
workflow. The per-row series come from the `spark_for` helper in
`dashboard_queries` (one query for capability, one for workflow — both small:
buckets × distinct values, not raw rows). Each row's bars scale to that row's OWN busiest bucket, not the
busiest across all rows, so a quiet workflow stays visible next to a loud one.
The svg is sized by CSS, not by attributes (2026-07-30): it carries only a
`viewBox` plus `preserveAspectRatio="none"`, and `.brk-card td.sp` gives the
cell a percentage width. Because the svg then has no intrinsic width the
column has no minimum content width, so on a narrow viewport it yields space
to the label/cost columns instead of pushing the chart past the card's right
edge — which is exactly what a hard-coded `width="96"` used to do. Bucket
count is therefore constant at any width; only bar thickness changes.
**Every aggregate is scoped to the selected range** — only the "recent 50
calls" table ignores it. The histogram surfaces a slow tail that a single
average hides (e.g. an avg of 6 s that is really fast calls plus a fat `>30s`
timeout bucket).

There is no separate "status mix" breakdown: `usage_log.status` only ever
takes two values (`ok`/`error`), so a per-status GROUP BY would just duplicate
the ok/err split already on the Calls KPI card — via a second query, no less.
Removed 2026-07-01 rather than kept as a redundant tile.

All form posts go through `require_owner_session`; an unauth POST returns
401. A cookie session's unsafe request must also pass `require_same_origin`
(Origin must be `https://PUBLIC_HOST`, else 403); an `X-Admin-Key` request is exempt. Every mutation writes an `audit_log` row through
`telemetry.audit()`.

**Static files.** The dashboard's CSS, JS and vendored libraries are real files under
`src/aibroker/web/static/`, served from `GET /dashboard/static/{path}`: public (no user data in
them), long-cached (`Cache-Control: public, max-age=31536000, immutable`) and versioned via
`?v={ASSETS_VERSION}`, a sha256 of the files' content (`routes/dashboard_assets.py`), so the URL
changes exactly when the content does. The pages themselves are Jinja templates
(`web/templates/`) served `no-store`; see [dashboard.md](dashboard.md).

### Add-key form is provider-driven

The `<select>` for `provider` in the Add-key form is built from
`_provider_catalogue()`, which reads `providers.registry.default_models()` (the provider registry)
— there is **one source of truth** for "what providers we support."
Adding a provider/model entry there immediately surfaces it in the
dashboard dropdown; no separate frontend list to keep in sync.

When the operator picks a provider:

- the `scope` select auto-flips to `llm:embed` for voyage and
  `llm:chat` for chat-style providers (`default_scope` field)
- a hint panel under the form lists every capability the broker will
  route to this provider (`chat:fast`, `chat:smart`, `vision`, …) and
  the exact model id used per capability
- on EN↔RU toggle the hint re-renders in the new language

JSON describing the catalogue is inlined into `/dashboard` as
`<script type="application/json" id="provider-meta">`; the form JS reads
it and drives all the linked behaviour client-side. No round-trip per
keystroke.

### Per-key daily-quota progress bar

The keys table's `daily %` column shows where each key sits against its
provider's free-tier daily quota. Driven by `providers/quotas.py`:
each `Quota` carries `req_per_day`, `tok_per_day`, and a `doc` URL to the
provider's rate-limit page (for verification — these numbers drift).

All capped axes apply at once for providers that meter several (e.g. groq:
14,400 req/day AND 500k tokens/day). `axes_for_key(...)` returns the
per-axis breakdown sorted by fill — the dominant (max) axis drives the bar,
because whichever axis you'll hit first wins.
Token usage is summed live from `usage_log` (today UTC) per `api_key_id`,
so the bar reflects real consumption, not stale counters.

**Per-key manual quota override** (2026-06-28, add-form 2026-06-29): both
the dashboard **add-key** and **edit-key** forms expose four number inputs —
`req/day`, `tok/day`, `in/day`, `out/day` — alongside the `$ cap`.
These set `api_keys.manual_*_limit` via one shared writer,
`_apply_manual_limits(key, req, tok, tok_in, tok_out)` (each axis parsed by
`_positive_int_or_none`: blank / 0 / negative → NULL = no cap), called from
add-create, upsert and edit so the four axes stay in lock-step everywhere.
Resolution per axis is
**manual > discovered > PROVIDER_QUOTAS default** (`quota_for_key`). The
in/out split exists specifically for asymmetric corporate keys — e.g. a
Gemini key capped at 3M input / 80k output tokens per day: its 80k output
axis saturates long before the 3M input axis, and the selector + bar both
track each axis independently. The selector's saturation `CASE` checks all
four axes; ≥95 % on **any** axis pushes the key to the back of its bucket.
The bar tooltip tags the source: `manual` / `discovered` / `default est.`.

**Per-key auto-discovery** (2026-06-28): when a key is created via
`POST /admin/keys` or the dashboard add form, the broker probes it once
and parses the response's rate-limit headers
(`x-ratelimit-limit-requests-day`, `anthropic-ratelimit-tokens-limit`,
etc. — provider-specific map in `providers/health_probes.extract_quota_headers`).
Real numbers are stored on `api_keys.discovered_req_limit /
discovered_tok_limit / limits_discovered_at`, and `quota_for_key()`
prefers them over the static `PROVIDER_QUOTAS` defaults. Bar tooltip
shows `' · discovered'` vs `' · default est.'` so the operator knows
which source drove the percentage.

Discovered by hard experience: my first version only counted requests,
and the dashboard happily showed Cerebras at 6 % while three keys were
already past 100 % of the token quota (Cerebras emailed user a
'90 % free tokens' alert before the dashboard caught up). Fixed
2026-06-28.

Render (`routes/dashboard_views.py`): compact per-axis chips (`'84% tok · 15%
req'`) from `axes_for_key()`, with the dominant axis driving the bar width.
Bar coloured by `severity_class()` (blue <70 %, yellow 70-89 %, red ≥90 %).
Tooltip spells out used/cap per axis + the cap's source. (The older
older single-label display helpers were dead
code after this render path landed — removed 2026-07-12.)

Sortable by combined percentage via `data-sort`; paid keys get the
sentinel `-1` so they cluster at one end.

### Bilingual UI (EN/RU)

The login page and the dashboard both ship every visible label in both
languages. EN is the default on first paint; an `EN/RU` toggle in the
top-right swaps `textContent` from `data-en` / `data-ru` attributes on
elements marked with `data-i18n`. Input placeholders use a parallel
`data-en-placeholder` / `data-ru-placeholder` pair. The choice is
persisted in `localStorage` under `aib_lang`; `?lang=ru` or `?lang=en`
in the URL takes precedence on the next paint (handy for sharing).

The toggle is pure client-side — no server round-trip. Adding a new
label means writing `data-i18n data-en="..." data-ru="..."` next to
the source string; no template engine, no .po files.

## Shared selector state (Redis) (2026-07-16)

Two pieces of selector hot state used to live in per-worker dicts: the
(project, provider) → key **cache-affinity** map (`_affinity`, then 30-min TTL —
the thing that keeps deepseek/gemini prompt caches warm; measured
$2.30 → $0.50/day on deepseek) and the **saturation verdict**
(`_saturated`, 15-s TTL — the ≥95%-of-daily-quota key set). Two uvicorn
workers each learned them separately; a second node would split-brain them
entirely.

Both now go through `routing/shared_state.py` — a leaf module holding a
lazy singleton `redis.asyncio` client (env `REDIS_URL`; empty/unset =
disabled). API:

- `get_affinity(project_id, provider)` / `set_affinity(project_id,
  provider, key_id, ttl_s)` — key `aib:aff:{project_id}:{provider}`, SETEX
  with `AFFINITY_TTL_S` (a setting, default 2 h; `routing/affinity.py` owns
  both layers so they expire in step). 2026-10-03: `get_json`/`set_json`
  generalise the same fail-open access; the ROUTE pin (project, workflow,
  capability, pinned model → provider, model, key) uses key
  `aib:raff:{project_id}:{hash}` — see `routing/affinity.py`.
- `get_saturated()` / `set_saturated(ids, ttl)` — key `aib:sat`, a JSON
  int list, SETEX with the saturation TTL. `get_saturated()` returning
  `None` means cache miss → the selector recomputes from the DB and
  publishes the fresh verdict.

The selector consults the shared store FIRST: `pick_and_reserve` resolves
affinity via an async wrapper (`affinity._affinity_for_shared`) and every
success in `services/attempt` re-pins via `affinity.note_success`; `_saturated_key_ids`
checks Redis between its local TTL cache and the Postgres aggregate. The
old in-process dicts are kept — they double as the single-node fallback AND
the SQLite/test path.

**Fail-open semantics.** Every Redis call is wrapped: on ANY exception the
module logs one warning per process, disables itself for 60 s
(monotonic-clock window), and callers silently fall back to the in-process
dicts. Socket connect/read timeouts are 0.5 s so the pick hot path can
never stall on a sick Redis. A Redis outage therefore costs only the
cross-worker sharing — request serving, tests, and single-node deployments
(no `REDIS_URL` at all) behave exactly as before.

## Scaling story

- API is stateless — all durable state in Postgres. Add replicas behind a
  load balancer; concurrent picks are safe because of `SKIP LOCKED`.
- Selector hot state (affinity + saturation) is shared across workers and
  nodes via Redis (`shared_state`, above) — fail-open, so losing Redis
  degrades to per-worker behaviour, never to downtime.
- Monitor is a single instance loop. If we need multiple, gate ticks with
  Postgres advisory locks.
- Postgres is the bottleneck. Vertical scaling fine until >1k qps; then
  read-replica for `usage_log` aggregation queries.

## Public symbol index (core refactor 2026-10-03)

Reference for the names the refactor introduced (the deploy gate checks that public
symbols are documented):

- **Registry** (`providers/registry.py`): `spec_or_default`, `get_spec`, `provider_names`,
  `all_models`, `model_spec`, `provider_of_model_id`, `max_keys_for`, `cooldown_base_for`,
  `cache_sticky_providers`, `providers_with_json` — views over the `ProviderSpec` table.
- **Catalog** (`providers/catalog.py`): `PinTarget`, `canonical_name`, `capability_family`,
  `pinnable_models`, `price_info`, `listing` (rows of `GET /v1/models`, served by
  `routes/proxy.list_models` with the `ModelsResponse` schema).
- **Model scores** (`providers/model_scores.py`): `Score` and `SCORES`, the static Artificial
  Analysis Intelligence Index table, read by `listing` (exact canonical name match only).
- **Transports** (`providers/transport.py`): `transport_for`; implementations
  `LiteLLMTransport`, `LiteLLMChatAudioTransport` (`litellm_client.py`, with the functions
  `litellm_chat`, `litellm_embed`, `litellm_whisper`),
  `GeminiAsrTransport`, `GeminiTtsTransport`, `GeminiVideoTransport`, `OpenRouterDecisions`.
- **Cost / cache** : `register_price_overrides` (`providers/cost.py`), `cache_key_for`,
  `apply_cache_key` (`providers/prompt_cache.py`).
- **Attempt template** (`services/attempt.py`): `Flow` (verdict of one attempt),
  `Rejection` (a quality-gate veto).
- **Affinity** (`routing/affinity.py`): `AffinityTarget`, `route_key`, `lookup_route`,
  `note_route`, `may_promote`.
- **Request trace** (`telemetry/request_context.py`): `new_request_id`, `job_request_id`,
  `sanitize_request_id`, `current_request_id`, `request_scope`.
