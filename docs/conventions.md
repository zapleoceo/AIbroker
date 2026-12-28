# Conventions

## File layout

```
src/aibroker/
  main.py              FastAPI app + lifespan
  config.py            Pydantic settings (env-driven, lru_cached)
  auth.py              X-Project-Key + X-Admin-Key (project scopes checked by routes via ProjectCtx.has_scope)
  auth_session.py      Telegram login + HMAC cookie
  session_store.py     used-login-payload and logout-cutoff state (audit_log rows, fail-closed on store outage)
  crypto.py            Fernet at-rest
  db/
    engine.py          Async engine + sessionmaker + Base
    models.py          ORM models
    resilience.py      retry_terminal_write — retry transient failures on money-already-spent writes; retry_stale_statement — one retry on InvalidCachedStatementError (safety net for direct connections only, not a pgbouncer fix)
  routing/
    chains.py          Capability → provider order
    selector.py        LRU + atomic pick_and_reserve
    cost_guard.py      Three-tier cap check
    cooldown.py        Adaptive backoff from the provider's own signal
    shared_state.py    Redis-shared affinity + saturation (fail-open)
    affinity.py        key pin + route pin (project, workflow, capability, pin)
  services/
    llm_service.py     run_chat/run_embed/run_decision/run_transcribe/run_speech/run_live — the WALKS
    live_service.py    relay — relay audio both ways; LiveRequest/LiveOutcome/Transcript
    video_service.py   run_video (the video lane), VideoOutcome, VideoFailed, video_job_payload / video_request_from_job
    image_service.py   run_image (the image lane), ImageOutcome, ImageFailed, ImagePaidTimeout, image_job_payload / image_request_from_job
    image_unknown.py   end_unknown_image, IMAGE_UNKNOWN, RESOLVED_BILLED, resolve_unknown_billed (a timed-out image call: job ends unknown, hold kept)
    media_dispatch.py  media receipts: resolve_unknown_without_submission, job_allows_resolution (resolves an unknown receipt with or without its job row)
    subscription_chain.py  which subscription model takes a subscription-first job now: Candidate, Choice, choose, account_block, entry_models, lane_default_models, tried_models, request_problem (used by subscription_primary.py hand_off)
    speech_stream.py   run_speech_stream — the /v1/speech/stream key walk (rotation only before the first audio part), SpeechStreamOutcome, SpeechStreamFailed (reason = category: rate_limited / budget / cut_after_audio / provider_error)
    voice_reply.py     run_voice_reply — the sync /v1/voice/reply walk (paid gemini, hard timeout), VoiceReplyOutcome, VoiceReplyFailed (reason = category; GONE, TIMED_OUT), Abandoned (an attempt not sent: caller gone or no time left)
    attempt.py         the ONE key-attempt template (reserve→call→release→gate→record→affinity), may_be_billed (can a call on this key cost money: paid key, or free key on a charged model)
    job_queue.py       dispatcher_loop — claims + drains pending jobs
    deep_jobs.py       submit/poll + payload-hash dedup + Idempotency-Key replay
    job_control.py     cancel one job / bulk cancel by trace_id or labels
    job_list.py        read-only list of a project's jobs by one label (keyset + watermark)
    job_media.py       signed one-hour links to a finished clip or image — `media_url`, `link_valid`, `load_media`, `JobMedia`
    job_meta.py        trace_id / labels / Idempotency-Key validation
    response_cache.py  exact-match LRU+TTL for translate/prefilter
  providers/
    registry.py        ProviderSpec/ModelSpec + views (leaf)
    media_inputs.py    leaf: inline video/PDF helpers for vision (data_url_of, declared_mime, block_kind, media_kinds, media_chars, gemini_media_messages); ModelSpec.media_inputs / reads_media live in registry.py
    specs.py           ordered registration of provider definitions
    provider_specs/    one build_provider(...) definition per provider
    catalog.py         pin-able models, resolve_pin, GET /v1/models rows
    transport.py       Chat/Embed/Transcribe/Decide/Live/Video/Image Protocols + registered dispatch (VideoTransport, generate_video, ImageTransport, generate_image; stream_speech for a transport that streams speech)
    litellm_client.py  litellm chat/embed/whisper transport
    gemini_asr.py / gemini_tts.py (tts_body: the one request body of a phrase) / gemini_voice_reply.py (raw generateContent for a call's reply: reply_via_gemini, reply_body, reply_text, thinking_level, Turn) / gemini_tts_stream.py (streamGenerateContent?alt=sse, PCM parts: stream_via_gemini, audio_parts, stream_meta, error_text: identifiers only, never the provider's message; StopStream: a sink's hang-up) / gemini_live.py / gemini_video.py   raw-HTTP/WebSocket: GeminiVideoTransport, VideoRequest, VideoRejected, generate_via_gemini, interaction_body; GeminiLiveSession (billed_usage) / GeminiLiveTransport, connect_gemini_live; PcmBytes, LiveEvent, ParsedMessage, LiveClosed, WebSocketLike, setup_message, audio_message, text_message, parse_server_message
    gemini_image.py    raw-HTTP image generation: GeminiImageTransport, ImageRequest, ImageRejected, ImageTimedOut, image_body, image_cost, estimate_image_cost, generate_via_gemini
    cost.py            pricing (litellm map + registry overrides, per-minute audio, live cost)
    prompt_cache.py    anthropic marks, cache-token parsing, stable cache-key param
    provider_errors.py Error classification (sign tables + verdicts)
    public_errors.py  what a client may see about a failed provider call (public_error, public_detail, public_rejection, scrub_secrets)
    health_probes.py   Cheapest call per provider
    model_scores.py    Artificial Analysis Intelligence Index: static table, exact name match only
  routes/
    health.py          / + /healthz + /v1/health
    proxy.py           /v1/jobs + /v1/embed + /v1/speech + /v1/video/jobs
    images.py          POST /v1/images/jobs (async image lane) — images_submit, ImageJobRequest, ImageReference, decode_references
    speech_stream.py   POST /v1/speech/stream (streamed raw PCM) — speech_stream_endpoint, Relay (bounded parts queue; finish() = the end as a flag, not a queue item; leave() on hang-up), CLIENT_GONE = 499 when the client left before the first chunk
    voice_reply.py     POST /v1/voice/reply (one spoken reply text, sync) — voice_reply_endpoint, VoiceReplyRequest, VoiceTurn, VoiceReplyResponse
    live.py            /v1/live (WebSocket) — live_endpoint
    jobs_control.py    GET /v1/jobs?label.k=v + /v1/jobs/{id}/cancel + /v1/jobs/cancel
    management_jobs.py project job runs under /management/projects/{id}/jobs (console and hub keys), GET /media/jobs/{id} — `console_job_run`, `console_video_run`, `console_image_run`, `console_job_result`, `console_job_cancel`, `job_media`
    admin.py           /admin/* (X-Admin-Key)
    dashboard*.py      /login + /dashboard + /dashboard/* (templates and static files in web/)
  telemetry/
    audit.py           append-only audit_log writer
    management_actor.py  who a management request is: `set_console`, `set_hub`, `is_hub`, `management_actor` (`hub:<agent>` or the console's own name)
    notifier.py        Telegram alert + throttle
  scripts/
    bootstrap.py       create admin-ops project
    reroute_to_batch.py  operator: move a project's pending agent:codex/agent:claude jobs to chat:batch (dry run by default; `--apply` writes)
  monitor.py           background health-probe loop (separate container)
```

One responsibility per file, ~200 line ceiling. If a file grows past 300,
split.

## Async everywhere

- All DB and HTTP I/O is async.
- Never `asyncio.sleep` in a polling loop — diagnose the root cause.
- Use `async with get_session() as s` — never reuse sessions across calls.

## Types

- Type hints on every function signature.
- `X | None`, not `Optional[X]`.
- `list[X]`, `dict[K, V]`, not `List` / `Dict`.

## Comments

- No comments that explain *what* — names do that.
- Comments only for *why* (workaround, constraint, invariant).
- One-line docstrings or none. Never multi-paragraph.

## Errors

- Raise specific exceptions with clear messages.
- `WARNING` for expected transient failures (rate limits, timeouts).
- `ERROR/EXCEPTION` only for unexpected.
- Never swallow exceptions silently.

## SQLAlchemy

- `async with get_session() as s` — never reuse sessions.
- `session.execute(select(...))` not legacy `session.query(...)`.
- Commit explicitly (or rely on `get_session()`'s context manager).
- No star projections (`RETURNING *`, `SELECT *`) in raw SQL on application tables: build
  column lists from `Model.__table__.columns`. Guarded by `tests/test_stale_statement.py`;
  why: [deploy-ops.md](deploy-ops.md#migrations-vs-pgbouncer-prepared-statements-2026-10-13).

## FastAPI routes

- Validate input via Pydantic.
- Thin handler: validate → call service → return dict or model.
- `Depends(require_admin)` or `Depends(require_project)` on every guarded route.
- Audit-log significant ops.

## Dashboard timestamps

- Every timestamp shown in the dashboard is rendered server-side as **UTC** by
  `time_tag(dt, fmt)` (`web/format.py`) as
  `<time class="ts" datetime="…Z" data-tf="…">UTC fallback</time>`.
- The dashboard JS (`web/static/js/app.js`) rewrites each `time.ts[datetime]` into the
  **viewer's** local timezone on load, so the operator reads times in their own zone, not the
  server's. No-JS falls back to the UTC text; the raw UTC stays in the element's `title`.
- Naive-UTC datetimes (as stored) get a trailing `Z` so `new Date` parses them as
  UTC, not local. `data-tf` (`hm`/`mdhm`/`mdhms`/`full`) names the format.
- Day-bucketed figures ("today", the selected range, per-key quota bars) also
  align to the **viewer's** calendar day: the JS sets an `aib_tz` cookie
  (`Intl…timeZone`) and reloads once on first visit; the server resolves it via
  `dashboard_time.client_tz` (falls back to the `UTC_TZ` constant for a
  missing/invalid value); `today_in` + `day_bounds_utc` then shift every day
  boundary to that zone. This stays on the naive-UTC
  `created_at` column (Python-side bounds, no `AT TIME ZONE`), so it's
  DB-portable and unit-tested on SQLite. `dashboard_time.py` is the single source
  of truth for every dashboard day boundary. Needs `tzdata` (a dependency) so
  `ZoneInfo` resolves inside the slim container.

## Dashboard assets (cache-busting)

- The dashboard CSS/JS are served long-cached (`immutable`, 1y). Their `?v=`
  query is `dashboard_assets.ASSETS_VERSION` — a **hash of the CSS+JS content**,
  NOT the package `__version__`. So any asset edit auto-invalidates the browser
  cache; editing CSS/JS needs no manual version bump (relying on `__version__`
  once shipped JS to the server that never reached browsers).

## Tests

- One test file per source module: `test_<module>.py`.
- Fixtures in `tests/conftest.py`.
- In-memory SQLite for unit tests; mark DB-dependent tests with `@pytest.mark.asyncio`.
- Aim for >85% line coverage on `src/aibroker/` (current gate 85%, stair-step — never drops).
- Integration tests for routes use FastAPI `TestClient`.
- **Test database**: tests read only `TEST_DATABASE_URL` (default in-memory SQLite) and
  never `DATABASE_URL` / `DIRECT_DATABASE_URL` — conftest overwrites those with the test
  URL. A Postgres test URL must name a database ending in `_test`, else pytest exits.
  The `db` fixture runs `drop_all`, so **never run pytest in a prod container or against
  prod** (2026-10-03: `docker compose run api pytest` dropped every prod table).
  Migration 012 adds a DB-side event trigger blocking `DROP TABLE`/`DROP SCHEMA` unless
  the session first runs `SET aibroker.allow_destructive_ddl = 'on'`.
- **Test isolation** (`tests/_isolation.py`, applied by conftest before any app import):
  `REDIS_URL`, `TELEGRAM_BOT_TOKEN`, `MONITOR_BACKUP_DIR`
  (optional; empty disables the backup age check; the monitor service in `docker-compose.yml` no longer sets it, owner request of 2026-10-25, effective once deployed)
  are forced empty, `OWNER_TELEGRAM_ID` a fake id, `ALERT_STATE_DIR` a fresh temp dir, and
  `Settings` ignores any cwd `.env`. pytest refuses to start if `/.dockerenv` exists or cwd is
  `/var/www/aibroker`, unless `CI=true` or `AIB_TEST_SANDBOX=1` — a deliberate isolated test
  container must pass `-e AIB_TEST_SANDBOX=1`. The `db` fixture also asserts
  `SELECT current_database()` ends in `_test` before the first `drop_all`.
- **Least-privilege app role**: migration 013 + `docs/runbooks/db-roles.md` (prepared, applied by hand).

## Pre-push hook

Enable once per repository; it then works in every worktree:

```bash
git config core.hooksPath scripts/hooks
```

`scripts/hooks/pre-push` runs `scripts/preflight.sh` on the commit being pushed (a temporary copy of it when the
checkout differs) and stops the push on an error.

- Gates, the same scripts CI runs: `docs_gate.sh`, `ci_gate_ruff.sh`, `ci_gate_vulture.sh`.
- Then `scripts/affected_tests.py`: the tests that import the changed modules: `test_<module name>.py` first, then the
  most related, one file at a time, until the first failure or for 50 seconds (`PREFLIGHT_TEST_LIMIT`), on SQLite.
  A test that fails the same way on the base commit does not stop the push.
- Whatever was not checked is printed as `НЕ ПРОВЕРЕНО` and the push goes on. CI has the last word.
- uv and the environment of `uv.lock` live in `~/.cache/aibroker-ci`. The first run takes about a minute.
  After that only `git fetch` needs the network. It waits at most 30 seconds and the setup at most 150. With no network
  the hook names what it skipped.
- Tags, branch deletions, commits of `origin/master` and `release/*` branches start nothing. The server executor
  pushes with `--no-verify`, so only CI checks its branches.

## Docs gate locally

`bash scripts/docs_gate.sh [BASE] [HEAD]` (defaults `origin/master` `HEAD`, diff from their merge-base; any `origin/...`
base is fetched first; `--offline` must be the first argument) approximates the CI docs-check: if anything under `src/`, `infra/`, `services/` or `monitor/` changed and nothing
under `docs/` did — and no commit message contains `docs-not-needed` — it fails. The pre-push
hook runs it. The docs jobs in `docs-check.yml` and `deploy.yml` enforce the rule in CI.
The local check is equivalent to CI for a fast-forward push to `master`; a failed fetch makes it exit 2 ("stale base: fetch failed,
gate not evaluated") instead of passing. `--offline` skips the fetch and is non-gating.

## Optional docs symbol check

Run `python scripts/docs_name_sync.py BASE HEAD` for an optional audit in a checkout of `HEAD`.
It reports added public functions or classes missing from `docs/` and removed names still
referenced as code. Module-qualified references, such as `services.compare.poll` or
`from services.compare import poll`, are checked against that module. Unqualified references can
resolve to a function, class, module or field anywhere under `src/`. The tool honors a
`docs-not-needed` commit message.
