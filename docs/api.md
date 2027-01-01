# API reference

AI Broker is a universal router for LLM and media providers: one project key and one API in
front of many providers (chat, structured output, vision, embeddings, transcription, speech,
images, video), shared by several projects, with free-first routing and per-project cost caps.

Native agent tool calls: see [native tools contract](native-tools.md) for optional
`tools`/`tool_choice`, tool-result history, validation and rollout limitations.

Base URL (production): `https://aib.zapleo.com`

OpenAPI live: [`GET /docs`](https://aib.zapleo.com/docs). Dashboard, admin and
login routes are excluded from the public `/openapi.json` (2026-10-02).

## Getting a project key

There is no public registration. The owner creates every project key, in the dashboard (Projects, "New project") or through the admin API (`POST /admin/projects`, see the admin endpoints in this reference). Ask the owner for a key and say which project and purpose it is for. The key is returned once (`project_key`, `aib_prj_...`): store it and send it as `X-Project-Key` on every call.

The owner sets the limits on each key:

- **Cost caps.** `daily_cost_cap_usd = 0` means *free providers only*: a paid-tier key is refused unless the model is registry-known free (an unpriced model counts as paid). Free-tier and `trial` keys are unaffected. `0` is not "unlimited"; `NULL` is.
- **Lifetime request cap.** `total_request_cap` is a lifetime count of **client requests**, however many providers the broker tries behind each one. Synchronous calls (`/v1/embed`, `/v1/decisions`, `/v1/speech`, `/v1/transcribe`, and the speech stream and live routes) count once admitted, even if the provider then fails. Queued submits (`/v1/jobs`, including subscription model pins, `/v1/deep`, `/v1/transcribe/jobs`, `/v1/speech/jobs`, `/v1/video/jobs` including Vivix, and `/v1/images/jobs`) count only when the submit creates a new job, charged in the same transaction as the job insert. A refused submit (400, 403, 409 including `idempotency_key_conflict`, 429) creates nothing and returns its error. `Idempotency-Key` replays and deduplicated resubmits of an identical in-flight job are free and return the existing job even when the cap is spent. Polling (`GET /v1/jobs/{id}`), `/v1/models` and requests rejected for scope or body errors are free. `NULL` = unlimited. Once the cap is spent, later counted calls get `429` with the body `{"error": "request_cap_exhausted", "limit": 100, "used": 100, "message": "..."}`. A raised cap takes effect on the next request. A queued job that ends `project_disabled` (see the `project_disabled` error code below) gives its unit back only if no provider was ever tried: not requeued, no worker death, no subscription attempt, nothing submitted, and for an agent run that never started. Otherwise the unit is kept. The job row does not record whether it was charged, so a cap first set after the submit is credited too.

Projects created through the former public registration keep working with their stored caps and are otherwise ordinary projects.

## Public (no auth)

| Method | Path | Description |
|---|---|---|
| `GET` | `/` | Public bilingual (EN/RU) landing page — product overview, OG/Twitter/Schema.org metadata |
| `GET` | `/robots.txt` | Crawler policy — index everything except `/admin/`, `/dashboard`, `/api/` |
| `GET` | `/sitemap.xml` | XML sitemap with hreflang EN/RU alternates |
| `GET` | `/llms.txt` | LLM-friendly site descriptor (Jeremy Howard proposal) — markdown summary for Perplexity / ChatGPT browse / Claude search |
| `GET` | `/favicon.svg` | Brand favicon (hub-and-spokes, brand colours). Cache 24h. |
| `GET` | `/favicon.ico` | Same SVG served at the legacy default path — keeps dev consoles 404-free. |
| `GET` | `/healthz` | `{ok: true, service, ts}` — liveness probe |
| `GET` | `/v1/health` | alive/cooldown/dead/total counts — one aggregate row for anonymous callers, per-provider rows with `X-Admin-Key` or the owner session; content-negotiated (see below) |
| `GET` | `/login` | Telegram Login Widget for `/dashboard` |
| `GET` | `/api/tg_login` | TG widget callback — accepts a payload only if `auth_date` is at most 5 minutes old and not yet used; sets HMAC cookie, redirects to `/dashboard`. A refused payload redirects to `/login` with an error. If the database errors or takes more than 3 s: `503` plain text, no session issued, payload not consumed |
| `POST` | `/logout` | Clears session cookie, redirects to `/login`. A caller with a live session (or `X-Admin-Key`) also ends all sessions issued so far. If that revocation cannot be stored (database errors or takes more than 3 s): `503` plain text saying other sessions were NOT revoked; the local cookie is still cleared. Cross-origin requests get 403 (`require_same_origin`) |
| `GET` | `/logout` | Does NOT log out (2026-10-02, so a stray `<img src=/logout>` cannot sign the owner out) — redirects to `/dashboard` |
| `GET` | `/dashboard/static/{path}` | Dashboard and public-page CSS/JS and vendored libraries, public, versioned by content hash (`?v=`), cached for a year |
### `/v1/health` — content negotiation (2026-07-11)

Same public endpoint, two representations, chosen by `Accept`:

- No `Accept` header, `Accept: */*`, or any non-HTML accept (curl, scripts,
  uptime monitors — matches the TestClient default) → the original
  `{"providers": [{"provider", "alive", "cooldown", "dead", "total"}, …],
  "detail": bool}` JSON. Same row shape as ever; `detail` was added 2026-10-02.
- `Accept: text/html` (a browser, e.g. clicking the dashboard nav link) →
  a small bilingual EN/RU status page: a stacked green/alive · yellow/cooldown
  · red/dead bar per provider, plus top-line totals. No spend/usage
  data (this endpoint never carried that); anonymous callers see the aggregate
  row only.

**Anonymous vs privileged (2026-10-02).** An anonymous caller gets ONE
aggregate row (`"provider": "all"`) and `"detail": false` — the public
endpoint no longer lists which providers the broker uses or how many keys each
holds. Per-provider rows (`"detail": true`) need `X-Admin-Key` or the owner
dashboard session. Both the JSON and the HTML representation follow this rule.

`routes/health.py`: `_fetch_provider_health()` is the single data fetch both
representations render from; `_render_health_html()` / `_health_provider_card()`
build the page (reuses `landing.py`'s dark-theme CSS variables + lang-toggle
JS for visual consistency with the rest of the public site). Both paths send
`Cache-Control: no-store` — this reflects live key state (monitor ticks,
adaptive cooldowns), so a CDN/browser must never cache a snapshot.

## Client (X-Project-Key required)

**Agent attribution (observational).** For authenticated model submissions from
`vera` and `sniffer-bot`, `observe_submit` records whether the request contains
`labels.agent` and `labels.prompt_version` or a matching `X-Agent-Id` and
`X-Prompt-Version` header pair. The model endpoint, project ID and fingerprints
of agent, version, workflow, queue and capability remain separate. A caller's
labels describe its request and confer no authority. Only the project key authenticates
the client. Missing, invalid or conflicting values do not block requests.
`observe_live` checks the same headers once at the start of an authenticated live session.
The event `agent_attribution_shadow` describes submission attempts, including requests
that may later be refused. Polls, cancellation and tool results are excluded.

For `POST /v1/embed`, supply an optional JSON `metadata` object with string
fields `agent`, `prompt_version`, `context` and `task`. The broker records only
the presence of context and task. Only the original `input` is vectorized.

For `POST /v1/transcribe` include the optional multipart text fields `context`,
`task` and `prompt` alongside `file`. Only their presence is recorded. Raw text
does not enter logs or the provider request. The audio-only Gemini ASR endpoint
cannot accept instructions and Whisper's spelling hint has a different meaning.


| Method | Path | Body | Returns |
|---|---|---|---|
| `POST` | `/v1/chat?capability=<cap>` | — | **`410 Gone`** — sync chat removed 2026-07-10; use `/v1/jobs` |
| `POST` | `/v1/jobs?capability=<cap>` | `ChatRequest` (+ `key_tier`) | `JobSubmitResponse` (async — `202` + `job_id`). **The way to do chat.** `capability` defaults to `chat:fast`. |
| `POST` | `/v1/jobs?queue=<name>` | `ChatRequest` (+ `key_tier`), no `model` | `JobSubmitResponse` (plus `wait_s`). Runs the chat job on a route queue (see "Route queues" below); `capability`, if given, must match the queue, except for an agent chain, which decides its own lane |
| `GET` | `/v1/jobs/{job_id}` | — | `DeepJobResponse` (poll: `pending`\|`done`\|`error`\|`cancelled`; also `trace_id`, `labels`) |
| `GET` | `/v1/jobs/{job_id}?wait=<seconds>` | — | same `DeepJobResponse` as the plain poll; long poll: returns as soon as the job is terminal, else the pending state after `wait` s (optional, number ≥ 0, clamped to 25; default 0 = immediate). See "Long-poll job results" |
| `POST` | `/v1/jobs/wait` | `{"ids": [int \| numeric string, 1..100], "wait": number ≥ 0 (default 25, clamped to 25)}` | `{done, pending, unknown, deferred}`: batch long poll, returns as soon as ANY listed job is terminal. See "Long-poll job results" |
| `POST` | `/v1/jobs/{job_id}/cancel` | — | `{job_id, state, status}` — `state` is `cancelled`, `cancel_requested` or `already_terminal`; `404` for another project's job. See "Cancel" below |
| `POST` | `/v1/jobs/cancel` | `{"trace_id": …}` **or** `{"labels": {…}}` | `{cancelled: [ids], cancel_requested: [ids], already_terminal: n}` — bulk cancel of this project's in-flight jobs |
| `POST` | `/v1/jobs/{job_id}/tool-results` | `{call_id, success, content, terminal?}` (`terminal: true` requires `success: true` and a tool the job named in `terminal_tools`: the job then ends `done` with empty text instead of another model turn) | `202` with `{accepted: bool}` for the authenticated project's pending Codex subscription tool call; an accepted result is always delivered, while a call past its deadline (`AGENT_TOOL_WAIT_S`: 300 s by default; check the deployed override) without a result, or a still-waiting call withdrawn after lease loss, gets `409`; see [subscription tool loop](subscription-tool-loop.md) |
| `POST` | `/v1/deep` | `DeepRequest` | `DeepSubmitResponse` — **alias** for `/v1/jobs?capability=chat:deep` (backward-compat); same image checks as `/v1/jobs` |
| `POST` | `/v1/transcribe/jobs` | multipart `file` (+ `?key_tier=`) | `JobSubmitResponse` (async — `202` + `job_id`, poll `GET /v1/jobs/{id}`) |
| `GET` | `/v1/deep/{job_id}` | — | `DeepJobResponse` — alias for `/v1/jobs/{job_id}`; same agent re-authorization on every read |
| `POST`/`GET` | `/v1/agent/runs`, `/v1/agent/runs/{id}`, `/v1/agent/runs/{id}/events`, `/v1/agent/runs/{id}/cancel` | `AgentRunRequest` | Owner-only agent runs require `llm:agent` and the effective project gate/policy. Every mode requires dashboard enable and dashboard model/account grants; `AGENT_ALLOWED_PROJECT_IDS` and `AGENT_PROJECT_POLICY` no longer grant runtime access. Converted `accounts-v1` projects use only dashboard enable and provider-qualified account selection, admitting that provider's catalog candidates without env fallback. The request still uses a bare `account_id` with its capability. All projects fail closed before the first snapshot load. Reads re-check the effective policy against the stored model/account/capability (403 `agent_policy_missing`, `model_not_allowed`, `account_not_allowed`). See [agent-runs.md](agent-runs.md#legal--scope-note). |
| `GET` | `/v1/agent/executor/capacity?capability=` | - | `ExecutorCapacity`: free slots of the agent-executor profile for one capability (`agent:claude` reads `enabled: false` and its submit gets 503 while the Claude executor is off or not ready), plus `account` (account id, plan, quota windows, `account_fingerprint` when known, or null; never the mailbox). `AgentRunRequest` also takes `profile` (`ephemeral` default, or `agent-executor`), `project_key` and `publish_message` (1-200 chars, agent-executor only: commit message of the pushed `office/<project_key>/run-<run_id>` branch), and `base_branch` with `base_sha` (agent-executor only: continue an earlier run's branch at that commit); see [agent-runs.md](agent-runs.md#profile-agent-executor). |

`capability` also takes `agent:opencode`: one task of the OpenCode CLI, see [opencode-login.md](opencode-login.md#running-a-task). It needs `AGENT_OPENCODE_RUNS_ENABLED` (`503` while it is off). With it on, `allowed_tools`, `attachments`, `session_id` or a `profile` other than `ephemeral` give `422`.
| `POST` | `/v1/agent/executor/workspace-check` | `{capability, project_key, nonce}` | `{project_key, repo, branch, local_head, remote_head, nonce}`: the executor worker fetched the repo just now. Same refusals as an agent-executor submit, plus 429 with `Retry-After`, 502, 503 and 504; client timeout 50 s. See Workspace check in [agent-runs.md](agent-runs.md#profile-agent-executor). |
| `POST` | `/v1/agent/cloud-launches` | `{card_id}` | `{thread_id}`: starts one Codex Cloud session for an Office card. Off by default (503). Same access as an agent-executor run; 409 for a repeat, 502, 503 and 504; client timeout 50 s. See [agent-runs.md](agent-runs.md#codex-cloud-launches). |
| `POST` | `/v1/embed?provider=<p>` | `EmbedRequest` | `EmbedResponse` (**sync — stays sync**, see below) |
| `POST` | `/v1/transcribe` | multipart `file` (+ `?key_tier=`) | `TranscribeResponse` (**sync — stays sync**) |
| `POST` | `/v1/decisions` | `DecisionRequest` | `DecisionResponse` (**sync**, typed choice — see below) |
| `POST` | `/v1/speech` | `SpeechRequest` (+ `key_tier`) | `SpeechResponse` (**sync**, text → WAV audio as base64 — see below) |
| `POST` | `/v1/speech/stream` | `SpeechRequest` (+ `key_tier`) | raw PCM `audio/l16;rate=24000;channels=1` in chunks as generated (**streamed**, `X-Audio-Rate: 24000` — see below) |
| `POST` | `/v1/voice/reply` | `VoiceReplyRequest` | `VoiceReplyResponse` (**sync**, one short spoken reply for a live call; paid gemini only, hard timeout — see below) |
| `POST` | `/v1/video/jobs` | `VideoJobRequest` (+ `key_tier`) | `JobSubmitResponse` (**async** — `202` + `job_id`, poll `GET /v1/jobs/{id}`; clip as `video_base64`, see below) |
| `POST` | `/v1/images/jobs` | `ImageJobRequest` (+ `key_tier`) | `202` `{job_id, status: "pending", poll_url, poll_after_s: 5, trace_id, labels}` (**async** — poll `GET /v1/jobs/{id}`; image as `image_base64`, see `/v1/images/jobs` below) |
| `WebSocket` | `/v1/live` | `LiveStart` + audio/text frames | streaming audio + transcript — see below |
| `GET` | `/v1/models` | - | `{object:"list", data:[model…]}` - API and explicit subscription route ids, each with `intelligence_index` (see [subscription-models.md](subscription-models.md) and below). The `opencode-sub/<name>` rows come from the OpenCode subscription's own list while OpenCode runs are on ([opencode-login.md](opencode-login.md#models)) |
| `GET` | `/v1/usage?from=YYYY-MM-DD&to=YYYY-MM-DD` | - | `{from, to, currency, total, by_capability, by_day, by_workflow, limits}` - what this project spent, from `usage_log` (see below) |

For a subscription job, `requested_model` is the exact route pin from the
request. Older jobs without a request pin retain `requested_model: null` in
their poll response. After a [quota failover](agent-runs.md#quota-failover) `requested_model` stays the
client's original pin, while `evidence.model_requested`, `account_id` and the provider show the new route.
`model_served` is filled only by response-level evidence (an API response message) and
otherwise stays `null` (weaker evidence appears only in `evidence`); this
does not prevent a functional result. `tokens_in`, `tokens_out`,
`total_tokens`, `cache_read_tokens`, and `reasoning_tokens` contain only counts
reported by the CLI, with `null` for unavailable counts. An unknown
`cost_usd` remains `null`. An App Server reroute appears as a `model.rerouted`
entry in that run's `/v1/agent/runs/{id}/events` stream and fails the tool
turn; absence of that entry does not attest model identity.

Subscription polls also carry an `evidence` object (absent for plain deep jobs) for every
status: while the run is in flight, and for done, error, cancelled and timed-out jobs, with
`run_status` (`pending` | `running` | `completed` | `failed` | `cancelled` | `timed_out`): `provider`, `account_id`, `billing_mode` (the run's billing type),
`model_requested` (the pin), `model_served` (`str|null`), `model_served_kind`
(`response` | `thread_config` | `session_init` | `unknown`), `model_served_source`,
`model_observations` (`[{model, kind, source}]`: one entry per kind and model, capped at 10;
when the cap drops or evicts an observation `observations_truncated` is `true` and
`observations_complete` is `false`, and the top-level `model_served` fails closed to `null`
if more than one distinct `response` model is stored), and `model_rerouted` (`false` only for
a completed Codex app-server run, where reroute notifications are observed and fail the run
closed; `null` = unknown: Claude, Codex exec, nothing observed, or a run that did not
complete). `response` comes from
an API response message; `thread_config` is the model the CLI configured for the
thread, not proof of each response's backend; `unknown` means nothing was observed,
`model_served` is `null`, and it never falls back to the requested model.
`model_rerouted: false` means only that no reroute notification arrived on the one route
that can report one (a completed Codex app-server run); it is not an independent attestation
of the backend that served each response.
The top-level `model_served` is `null` only when the observations are truncated AND more than
one distinct `response` model was stored; with several distinct `response` models and no
truncation it returns the FIRST one. A consumer that aggregates (e.g. an exam) must therefore
read `evidence.model_observations`, `run_status` and `observations_complete`: `model_served`
alone is not enough.

`account_id` (additive) names the login that serves a subscription job: `owner` for `codex-sub`, and for
`claude-sub` the account chosen at submit (for example `claude-2`). It is `null` on other jobs. It does
not change during the run, except a quota failover while the run is still `pending`.

`evidence.failover` is present only on a run moved by quota failover. It holds the from and to
provider, account and model, `reason` (`quota_wait` | `primary_paused`), `paused_until`, `at`,
`original_model` (the client's pin) and `hops` (earlier moves, at most 2). See
[agent-runs.md](agent-runs.md#quota-failover).

### Agent run billing attestation (`GET /v1/agent/runs/{id}`)

The response (also the cancel response) carries five per-run billing fields, read from the run's
latest `billing.attested` event (type `billing.attested`, schema_version 1, written after the
billing guard passes and before the CLI starts; see [agent-runs.md](agent-runs.md)):

| Field | Type | Semantics |
|---|---|---|
| `auth_method` | `string \| null` | `claude auth status` method of this run (e.g. `claude.ai`); `null` if the guard did not pass |
| `api_provider` | `string \| null` | `claude auth status` provider of this run (e.g. `firstParty`); `null` if the guard did not pass |
| `paid_continuation_verified_off` | `boolean \| null` | worker setting at run start; `null` if the guard did not pass |
| `fallback` | `string \| null` | always `none` when present (API fallback is refused); `null` if the guard did not pass |
| `project_daily_cap_usd` | `number \| null` | project's `daily_cost_cap_usd` at run start; `null` = no cap, or the guard did not pass |

The `billing.attested` event also records `account_id` (the login the run used); the five fields above are
unchanged. All five are `null` for a run that never reached the attestation (for example a refused run:
`run.failed billing_mode_refused`, with no `billing.attested` event). The event carries no
email or token.

### Chat is async-only (2026-07-10)

**Sync `POST /v1/chat` was removed — it returns `410 Gone`.** Do all chat via
the async job API (`POST /v1/jobs?capability=X` → poll `GET /v1/jobs/{id}`, see
below). A synchronous chat call could 504 through the proxy read-timeout before
the fallback chain finished; the job queue has no such ceiling and exhaustively
rotates keys. `embed`/`transcribe` **stay synchronous** — they're fast (~1s),
never hit that timeout, and routing them through submit/poll would only add
latency for no benefit.

### Transcription: sync or async (2026-07-26)

`POST /v1/transcribe` (multipart `file`) still answers synchronously and is the
right call when a fast provider serves — gemini-3.5-transcribe returns in 1-3.4 s.

`POST /v1/transcribe/jobs` (`transcribe_submit` in `routes/proxy.py`) takes
the same multipart upload, returns `202` with a
`job_id` immediately, and is polled with the ordinary `GET /v1/jobs/{id}`.
Use it whenever a lost transcript is worse than a delayed one: a long clip,
or a chain that has to walk to its last provider, can outlast a client read
timeout, and the synchronous call then loses the transcript. Queued, the slow
path finishes and the caller collects it, plus it inherits the queue's
retries, backpressure and restart-survival.

The audio is base64'd into the job payload (the queue stores JSONB and cannot
hold raw bytes) and is **cleared the moment the job reaches a terminal state**,
so voice notes never accumulate in the database or the nightly backup. The 25 MB
Whisper ceiling is enforced before queueing; transport limits are under
"Request body limits" below.

A transcription job runs under a finish-by budget: it stops starting new attempts once 18 minutes of its wall budget is spent (the same gate as chat, below the 25-minute stale-job window) and fails with `502 TranscribeFailed`. A stale reclaim therefore cannot re-run the paid call and book it twice. If the worker itself dies mid-job (or a graceful shutdown interrupts a paid call), the reclaim or the shutdown release re-queues it only while `worker_deaths` is below 2 (`_TRANSCRIPTION_MAX_WORKER_DEATHS`); failed attempts keep the usual limit.

A spent project/global cap moves the job to free-tier keys. When none can serve at all (or `key_tier=paid`, which never falls back to free), the job ends at once with `error`, the budget cap message and the throttled `budget:{project_id}` owner alert. While a free key exists but is cooling or out of quota, the job is retried; its last retry ends the same way.

#### Recover a keyed asynchronous transcription

Use `transcribe_keyed_submit` (`POST /v1/transcribe/keyed-jobs`) with multipart
`file`, optional `?workflow=...`, `X-Project-Key` with `llm:audio`, and a required
`Idempotency-Key` (up to 128 characters, `[A-Za-z0-9._:-]`). A missing key is
422 before admission. Existing unkeyed `POST /v1/transcribe/jobs` and upload
limits remain unchanged. The same project/key, exact audio bytes,
effective filename and workflow return the existing job (200 with
`Idempotent-Replay: true`). A new key returns 202; different input under the
same key returns 409. Use a transcription-specific prefix: the key namespace
is shared with other queued routes in that project.

For a keyed submission, `admit_keyed_request` records the request allowance
in the same transaction as the winning job insertion. A competing duplicate
does not spend a second allowance. A submit refused by the cap leaves no job
behind. Replays return the original result or
status, not a new provider run.

Keyed 202 returns `job_id` and a typed `poll_url`. Read the same ID with
`transcribe_job_status` (`GET /v1/transcribe/jobs/{id}`). If the 202 is lost,
use `transcribe_job_by_key` (`GET /v1/transcribe/jobs/by-key/{key}`, with the
same URL-encoded key). Both reads require the same active project and current
`llm:audio` and send `Cache-Control: private, no-store`. They never submit a job.
They return `pending`, `running`, `done`, `error` or `cancelled`. A `done`
result has `text` (up to 256 KiB UTF-8) and optional provider/model/cost/latency
metadata. An oversized transcript is terminal `transcript_too_large`; no
partial text, source audio, or raw provider errors are exposed.

Typed replies carry `X-Broker-Job-Contract: transcription-keyed-v1`, including
a typed 404. SIM can probe a syntactically valid random unused key without
submitting audio. Its single submit must still use `/v1/transcribe/keyed-jobs`:
during a rolling upgrade, an older replica can return 404 on the new route
but cannot create an unkeyed job there. The old `/v1/transcribe/jobs` route
is not safe for new keyed clients on mixed replicas, even after a probe.
Persist the stable key before the single POST. On loss, only GET; a
404 or expired receipt never proves non-acceptance. Do not mint a replacement
or fall back to synchronous transcription after ambiguity. Duplicate POST
with the same payload, while the receipt exists, reads the same job without a
new queue entry. This is a Broker-job guarantee; pre-existing upstream
transcription retry behavior is unchanged.

Generic ID and list/watermark APIs and generic cancellation never expose
keyed transcription. Existing unkeyed async and synchronous clients retain
their original routes and behavior.

### Rolling out typed media jobs

**Transcription (SIM).** Submit multipart `file` only to `POST /v1/transcribe/keyed-jobs` with `Idempotency-Key` and a project key scoped for `llm:audio`. An older replica may reject the dedicated route during a rolling upgrade. Never fall back to `POST /v1/transcribe/jobs`: an older replica may accept that request without enforcing idempotency. If submission is uncertain, reconcile through `GET /v1/transcribe/jobs/by-key/{key}` and poll a known ID through `GET /v1/transcribe/jobs/{id}`. Keep the original key for the same operation.

To check the typed read contract without creating a job, look up a randomly generated, unused valid key with a project key scoped for `llm:audio`. Expect a `404` with `X-Broker-Job-Contract: transcription-keyed-v1` and `Cache-Control: private, no-store`. A marked `404` confirms only the replica that served it; verify deployment state separately before treating the whole fleet as upgraded. Do not treat an unmarked `404` as authoritative job absence.

**Speech.** Keep `ASYNC_SPEECH_ADMISSION_ENABLED=false` (the default) until all workers are upgraded and the isolated SQLite and PostgreSQL 16 checks pass without provider calls. This flag controls async admission; it does not change existing synchronous or live speech. If a paid execution has an unknown outcome, typed reads can confirm that the broker recorded `unknown`; they cannot determine the upstream outcome because Gemini’s unary call does not provide a receipt. Do not retry or fall back to another provider for the same operation; the billing hold stays in place.

Before pushing, run `bash scripts/docs_gate.sh` with a fresh `origin/master` (`--offline` is informational only); the required CI documentation checks must still pass before release.

### Capabilities (for `/v1/jobs`)

`chat:fast`, `chat:smart`, `chat:sales`, `chat:code`, `chat:edit`,
`chat:deep`, `chat:batch`, `prefilter`, `structured`, `translate`, `vision`. (`transcription`
goes through `/v1/transcribe/jobs`, `embedding` through `/v1/embed`, `decision`
through `/v1/decisions`, `speech` through `/v1/speech`, `video` through `/v1/video/jobs`.)

`chat:sales` (2026-07-23, name kept for compatibility) is a quality chat lane:
Claude Sonnet leads the chain on its own daily cap (chain: anthropic → gemini →
deepseek → sambanova). Uses the ordinary `llm:chat` scope. Like every other lane it FORCES
JSON when you send `response_format` (Claude has no native `json_object` mode,
so the broker upgrades it to a permissive `json_schema` served via tool-use,
and unwraps LiteLLM's tool envelope for you). A brief 2026-07-26 experiment
exempted this lane to keep Sonnet's reasoning — forced tool-use and reasoning
are mutually exclusive on this model — but it produced 44% unusable replies in
production and was reverted. If you want the reasoning instead of the JSON
guarantee, simply omit `response_format` on this lane.

`translate` routes to small fast non-reasoning models first
(gemini-flash → groq; cerebras, mistral and cohere were removed from this
chain), tuned for the "translate,
don't answer" task under a tight client timeout. Identical `translate` and
`prefilter` requests are served from an in-process exact-match response
cache (`services/response_cache.py`) — repeated inputs skip the LLM
entirely (`provider="cache"` in the response). TTL is per-capability:
24h for `translate` (a phrase's translation is stable), 10 min for
`prefilter` (kept short so a prompt/threshold change rolls through
quickly). Chat capabilities are never cached.

`chat:batch` (2026-12-18, mass text analytics, first client SIM) is text only. `POST /v1/jobs?capability=chat:batch` answers `400` for client `tools` or `tool_choice`, for tool history, for any non-text content part (images, video, files, audio) and for a subscription `model` pin (`omit model; this capability chooses the subscription itself`). Priority is always `batch` (the submit check is `text_only_problem` in `providers/job_contract.py`). `response_format` `json_object` and `json_schema` are accepted: gemini gets it natively; a subscription answer gets it embedded in the prompt and is validated as for any subscription job. Free-tier gemini keys are tried before the paid key, under the project's `$` cap. The job's `result_meta` keeps `key_tier` (tier of the key that answered) and `routing` (subscriptions tried, last failure, skip reasons; `null` when none) for the dashboard request drawer; they are not fields of the poll response. Details: [routing.md](routing.md#subscription-first-chat-lanes-2026-11-26).

### Request bounds (2026-07-16)

`max_tokens` and `temperature` are validated at submit — out-of-range
values return `422`:

- chat (`ChatRequest`, every `/v1/jobs` capability): `max_tokens`
  1..16384 (default 1024), `temperature` 0..2 (default 0.7).
- deep (`DeepRequest`, the `/v1/deep` alias): `max_tokens` 1..32768
  (default 4096) — the deep lane legitimately generates long answers.

Rationale: an oversized `max_tokens` inflates the cost-guard's worst-case
reservation estimate and silently knocks every capped paid key out of the
chain — the paid tail vanishes and the request 503s with keys sitting
idle.

**For structured/JSON output, send a full `json_schema`, not a bare
`json_object`.** With `response_format={"type":"json_schema","json_schema":
{"name":…, "strict":true, "schema":{…}}}` only gemini and openai
grammar-constrain generation, so with them the model **should not** return
invalid JSON — this is the root-cause fix for the `InvalidJSON` failures, far
better than the broker's post-hoc JSON validation. The broker forwards the
schema unchanged; providers that don't enforce it are deprioritized for JSON
requests (still tried, but after the reliable ones). Which providers those are is
set by `ProviderSpec.json_reliability` in `providers/provider_specs/*.py`:
`unreliable` (groq, cerebras, cohere, openrouter) sinks behind the reliable ones,
`incapable` (zai) is excluded from JSON requests.

**Structured output is validated on every path.** The broker checks every JSON
answer, on the API path and on subscription jobs alike, with one validator:
`json_object` must parse to a JSON object, and `json_schema` must validate against
the request schema (JSON Schema draft 2020-12). A non-conforming answer is an
`InvalidJSON` rejection: the API path bills it and walks to the next provider, and
if every attempt fails the job ends with a content failure. Markdown-fenced JSON is
not accepted. Parsing is strict (`loads_strict` in `aibroker.strict_json`, shared with the tool-call gate): `NaN`,
`Infinity`, non-finite numbers and duplicate keys are not JSON. Remote refs are never fetched. A
`json_schema` the broker cannot FULLY validate (invalid, over 64 KiB as JSON, a remote or unresolvable
`$ref` / `$dynamicRef` / `$recursiveRef`, or no `json_schema.schema` object) is rejected at submit with HTTP
400 (`json_schema_problem`, on the plain job path and the subscription path alike) and fails closed at
output time (`InvalidJSON`, also on any validator error); parse-only is never presented as schema
validation. `strict: false` is still validated. Off-schema, array or scalar JSON used to come back as
success, so expect more `InvalidJSON` rejections, especially on providers
downgraded from `json_schema` to `json_object` (deepseek, cerebras).

`vision` accepts OpenAI-style multimodal `content`: a `ChatMessage.content`
may be a plain string **or** a list of blocks, e.g.
`[{"type":"text","text":"что на фото?"}, {"type":"image_url","image_url":{"url":"data:image/jpeg;base64,…"}}]`.
LiteLLM forwards both shapes to vision-capable models (see the vision chain
below). Pass
images as base64 data URLs — anthropic was removed from the vision chain because
it 400s on fetch-gated image URLs.

A completed chat `DeepJobResponse` carries `cache_read_tokens` and `cache_write_tokens` from the saved job result
(`null` for older jobs without the field; 0 when the provider reported no cache read — see
[providers.md](providers.md#prompt-caching-2026-07-01-wired-end-to-end-2026-07-02))
and `request_id` (the `usage_log` row id — match your own logs against the
broker's).
`/v1/deep` poll responses carry the same two fields; `cache_write_tokens` is additive and may be `null`.

For a completed subscription job, `GET /v1/jobs/{id}` and `GET /v1/deep/{id}` also return
`cache_in_input`, and `cache_write_tokens` is now filled; it was always `null` for subscription
jobs before. `tokens_in`, `cache_read_tokens` and the other fields keep their meaning: raw sums
of what the CLI reported. `cache_in_input` is `true` when `tokens_in` already holds the cache
counts (Codex), `false` when cache reads and writes are apart from `tokens_in` (Claude), and
`null` for an API job, an older job, or a job whose summed attempts counted differently (it
moved between Claude and Codex, or an attempt came from a worker older than this field).
`cache_write_tokens` is `null` when Codex answered, when a summed Claude attempt did not report it,
or when `cache_in_input` is `null`. Failed and cancelled jobs carry `null` for both fields.
No migration: older jobs keep `null`.

### Async jobs — `/v1/jobs` (submit + poll)

Same request body as `/v1/chat` (incl. `response_format`), but the broker
**never holds the connection**: it returns `202` with a `job_id` immediately,
runs the call in the background, and you **poll** `GET /v1/jobs/{job_id}` until
`status` is `done`, `error` or `cancelled`. Available for every chat capability
(`chat:fast`/`smart`/`sales`/`code`/`edit`/`deep`, `structured`, `prefilter`,
`translate`, `vision`) — `embedding` stays sync-only (fast, no held-connection
problem to address); transcription has its own `POST /v1/transcribe/jobs`.

**Why migrate off sync `/v1/chat` onto this:** a synchronous call is bounded by
your client read timeout and the broker's own nginx/Cloudflare read timeout
(~60–120s). A slow/oversubscribed provider can 504 you *before* the broker has
finished walking its fallback chain. The async job has no such ceiling — the
broker can exhaustively rotate every available key and you still get the answer
when you next poll. **Sync `/v1/chat` is gone (`410 Gone`)** — the job API is
the only way to do chat.

```
POST /v1/jobs?capability=chat:smart
  → 202 {"job_id": 123, "status": "pending",
         "poll_url": "/v1/jobs/123", "poll_after_s": 2}

GET /v1/jobs/123
  → 200 {"job_id":123,"status":"pending","poll_after_s":5}      # keep polling
  → 200 {"job_id":123,"status":"done","text":"…","provider":…,  # done
         "tokens_in":…,"tokens_out":…,"cache_read_tokens":…,"cache_write_tokens":…,
         "cache_in_input":…,
         "cost_usd":…,"request_id":…}
  → 200 {"job_id":123,"status":"error","error":"…"}             # failed
  → 200 {"job_id":123,"status":"cancelled"}                     # cancelled by the client
```

Every poll body also carries `trace_id` and `labels` (see below), and `cancel_requested: true` while a
cancel is pending on a running job.

**Caps apply to `/v1/embed`, `/v1/transcribe`, `/v1/decisions` (2026-09-07), `/v1/speech` (2026-11-11), `/v1/speech/stream` (2026-12-13), `/v1/live` (2026-11-13), and `/v1/video/jobs` (2026-11-14).** Until
then the cost guard had exactly one caller — the chat path — so a project could
spend past its daily cap through embeddings or transcription, and a PAID
whisper key was always booked at $0.00 (its own cap was decorative). These
endpoints now reserve before the call and release after, like chat; a spent
project/global cap ends the walk with the same `daily budget cap reached —
retry after 00:00 UTC` message (HTTP 503 on sync endpoints), a
per-key cap just moves to the provider's next key. Whisper calls are priced
per audio-minute (`whisper_cost`; the pre-call reservation uses
`estimate_transcription_cost`) (`openai/whisper-1` $0.006/min; groq whisper at list) from
the provider-reported duration, or a bitrate estimate when it is absent. Free
keys are unchanged: $0, no reservation. Live calls reserve `estimate_live_cost` for the whole session ceiling and book `live_cost` after the call ends, from the larger of Google-reported usage and a local PCM-byte estimate (see `/v1/live` Constraints). With `CONSERVATIVE_RESERVATIONS` on (the default), the holds for transcription (16 kbps audio assumed), chat and live (system instruction and tool declarations included) are larger; they are described in [budget-reservations.md](budget-reservations.md#conservative-pre-call-holds). Booked cost is unchanged.

**Monthly caps (2026-10-13).** `monthly_cost_cap_usd`, on the project and on its keys, is enforced on every reserving endpoint (`/v1/jobs`, `/v1/embed`, `/v1/transcribe`, `/v1/decisions`) over the current UTC calendar month. It was stored but ignored before. `0` means the same as for the daily cap: free providers only at project level, and that key is excluded at key level. A spent monthly cap returns `monthly budget cap reached — retry after the 1st of next month, 00:00 UTC` (a spent daily cap still returns `daily budget cap reached — retry after 00:00 UTC`). On the monthly text, stop resubmitting until the first day of the next UTC month. With a cap of exactly `0`, the text is `monthly budget cap reached: the cap is $0, so paid models are not allowed for this project, and no free model answered right now`, with no reset time (see below).

**Budget-cap error is honest + terminal (2026-07-16).** When a job fails
because the project's (or the global) daily cost cap is spent, the `error`
field reads exactly `daily budget cap reached — retry after 00:00 UTC` — NOT
the generic `no provider available`. This is a **terminal** `error` (the broker
burns no further retries — more retries can't create budget), so the client
contract is: on that message, **stop resubmitting and retry after the next UTC
midnight**, when daily caps reset. With a daily cap of exactly `0` the text is `daily budget cap reached: the cap is $0, so paid models are not allowed for this project, and no free model answered right now` (no reset time; match the prefix `daily budget cap reached`), and the client may retry later without waiting for midnight. The owner also gets a 24h-throttled alert, so
a silently-capped project is visible rather than invisibly stalled.

**Provider rejected the request (2026-11-22).** When every provider the job tried refuses the request
itself (HTTP 400 or 422, for example Gemini's `INVALID_ARGUMENT`) and nothing else failed, the job ends
at once as a terminal `error`: `provider <name> rejected the request (HTTP 400): <provider's message>`,
for example `provider gemini rejected the request (HTTP 400): The specified schema produces a constraint
that has too many states for serving`. No key rotation and no requeue happen, so resubmit only after the
request is changed. Bad keys, throttles, billing, gone models and over-size prompts do not produce this error.
The provider's message is cleaned before it leaves the broker: URLs, keys, account/project ids, e-mail
addresses and IP addresses are replaced with `[url]` or `[redacted]`, and the text is cut at 300 characters.
The same cleaning applies to image and video refusal messages (for example `gemini-image HTTP 400: ...`).

**Provider error text in client responses (sync routes, jobs, `/v1/live`).** On the lanes below, a client does not receive the raw
provider exception (agent and subscription runs are not covered). A failed provider call is reported as
`provider <name>: <category> (HTTP <status>), retryable|not retryable, request_id=<id>`, used in the 502 body
of `/v1/embed`, `/v1/decisions`, `/v1/transcribe` and `/v1/speech` (after the route prefix such as `embed failed: `),
in the `/v1/live` error frame, and in the text of a job `error` (for example `run failed: ...`). `(HTTP <status>)`
and `request_id` appear only when known. Categories: `timeout` (retryable), `rate_limited` (retryable),
`provider_auth_error` (retryable; a broker key problem, not the caller's), `provider_error` (retryable),
`request_too_large` (not retryable), `model_unavailable` (not retryable), `request_rejected` (not retryable).
Route prefixes, response shapes, status codes and budget-cap messages are unchanged. `/v1/speech/stream` is unchanged.
The full provider text stays in the server log; attempt warnings there carry the `request_id`.

**json_schema limits on Gemini.** Gemini serves a `json_schema` only within its state limits, and a 400
"too many states for serving" means the schema is too complex. Keep the schema simple: avoid a large
`maxItems` on arrays of objects, very long `enum` lists, numeric `minimum`/`maximum` bounds and complex
string `format`s. When you hit the 400, remove the `maxItems` first; it was the cause of the SIM attention
schema failure.

**In-flight dedup (2026-07-16, migration 010).** An identical
`POST /v1/jobs` payload (same project, capability, and canonical request
body) submitted within **30 minutes** while the prior job is still
`pending` or `running` returns the SAME `job_id` — the client's resubmit
storm collapses onto one job it just keeps polling. A `done`/`error`/`cancelled` job
never dedups: after a failure a resubmit legitimately means "retry".
On PostgreSQL the plain (keyless) dedup is atomic: two truly simultaneous identical submits get
the same `job_id` and only one row is inserted. The insert transaction takes a transaction-level
advisory lock on the payload hash, looks again, and only then inserts. A joined duplicate spends no
request-cap unit and does not wake the dispatcher. Subscription pins (`claude-sub/...`, `codex-sub/...`)
use a row lock on the project row and are atomic as well. Client contract: resubmitting is harmless —
you'll get back the in-flight `job_id`; just poll it. A request that carries an
`Idempotency-Key` (below) opts OUT of this dedup; with a key, one job per (project, key) is guaranteed by the unique index.
For subscription pins (`claude-sub/…`, `codex-sub/…`) the dedup compares the client's request, not the
account the broker picks: an identical resubmit within the window returns the in-flight `job_id` whatever
account the broker would choose now, including a job parked waiting for quota on its account. A keyless
submit can also return an identical job that was submitted with an `Idempotency-Key`.
Keyless subscription jobs stored before this change carry a hash that included the account the broker picked.
When the new comparison finds no in-flight job, the broker also rebuilds that old hash with each in-flight job's own account and returns the matching `job_id`, so a request accepted before the deploy and resubmitted after it does not run a second time (within the usual 30-minute in-flight window). This fallback is permanent, not a temporary rollout switch, and it applies only to keyless subscription pins.

#### Subscription-first projects (2026-11-26)

For a project the owner listed in `SUBSCRIPTION_PRIMARY`, a chat job on an allowed lane (`chat:fast`, `chat:smart`, `chat:sales`, `chat:code`, `chat:edit`, `structured`, `prefilter`, `translate`, `chat:batch`) may be answered first by a subscription model (`codex-sub/&` or `claude-sub/&`; the first listed model that can serve now takes the job, and a failed one is not tried again). The client changes nothing: the same `POST /v1/jobs`, the same `job_id` and the same poll loop.

- A subscription answer finishes the job as `done`, and the poll shows the subscription evidence as for any subscription job. It is not billed per token and does not count against the project's `$` cap.
- The poll result has the same response shape as any chat job.
- `max_tokens` and `temperature` are not applied on the subscription leg, because the CLI cannot set them. A client that needs exact values on every call should not rely on this lane.
- If the subscription fails, the same `job_id` is answered later by the normal API walk. Keep polling: the job does not fail because of the subscription error. A subscription-first run that no codex worker slot claims within 20 s (`queue_timeout_s`, the default; lane full or worker down) is timed out, and the answer comes from the API walk within about 20-30 s with the default 20 s (`queue_timeout_s` plus up to ~10 s of sweep and dispatcher delay). A project's share of the codex lane is capped too (`max_concurrent`, default 2): when that share is full, the job goes straight to the API walk without queueing. The same happens when the subscription account is known to be logged out or paused on quota (see [routing.md](routing.md#subscription-first-chat-lanes-2026-11-26)); the job is still answered, from the API walk.
- A request that sets `key_tier` explicitly, or pins an API `model`, keeps its API path and is never sent to the subscription. Tool requests, client tool history and image input on a model without vision also stay on the API path.

#### Priority (migration 023)

`POST /v1/jobs` accepts an optional `priority`: `"interactive"` or `"batch"` (anything else is `422`).
Interactive jobs are claimed before batch jobs, oldest first within a priority, by both the plain job
dispatcher and the subscription (`codex-sub/…`, `claude-sub/…`) agent workers. Absent means `batch`, except when
`labels.workflow` is `"orchestra:mascot-chat"` (interactive); an explicit `priority` always wins. Agent
workers also keep `AGENT_INTERACTIVE_RESERVE` slots (default 1) free of batch work, so a chat does not queue
behind a batch backlog (priority is strict, with no aging: under a steady interactive load batch jobs can wait); a run already in flight is never preempted. The job's priority is echoed in **every**
poll as `priority` (`"interactive"`/`"batch"`). Like `trace_id` and `labels` it is **never part of the payload
hash**: an Idempotency-Key replay with another priority is still a replay (the stored job keeps its
priority), and the legacy in-flight dedup (no key) returns the existing job whatever priority the duplicate asked for.

#### Trace id and labels (migration 020)

`POST /v1/jobs` accepts two optional correlation fields; both are stored on the job, written to the
broker's job log lines (`job N enqueued/running`, `agent run N starting`, job errors), returned in the
submit response and in **every** poll (`GET /v1/jobs/{id}` and `GET /v1/deep/{id}`) as `trace_id` and
`labels` (`null` when absent), and are **never part of the payload hash**.

| Field | Where | Rule |
|---|---|---|
| `trace_id` | body, or header `X-Trace-Id` (the body wins when both are sent) | string, 1-128 chars of `[A-Za-z0-9._:-]` |
| `labels` | body | object, at most 8 keys; every key and value a string of 1-128 chars of `[A-Za-z0-9._:-]` (e.g. `{"exam_run_id": "r-7", "case_id": "c1", "sample": "2", "attempt": "1"}`) |

A value outside these rules is `422` and nothing is queued. They are what `POST /v1/jobs/cancel`
selects on.

#### Idempotency-Key (migration 020)

Send header `Idempotency-Key: <1-128 chars of [A-Za-z0-9._:-]>` on `POST /v1/jobs` to make a submit
safe to retry. The key is unique **per project** (a partial unique index on
`deep_jobs(project_id, idempotency_key)`).

| Situation | Result |
|---|---|
| New key | normal submit, `202` |
| Same key + same canonical payload | **`200`** with header `Idempotent-Replay: true` and the **same** job's current poll body (status, and the result once done) plus `poll_url`; no new job, no request-cap unit spent |
| Same key + a different payload | **`409`** `{"detail": {"error": "idempotency_key_conflict", "existing_job_id": N, …}}` |
| Different keys, identical payload | two independent jobs |
| No key | the in-flight dedup above, unchanged |

The canonical payload is the stored request: `model`, capability, `messages`, `max_tokens`, `temperature`,
`response_format`, `workflow`, `tools`/`tool_choice`, and `key_tier` only when it is not `auto` (see [Key tier](#key-tier-2026-11-21)) — key order does not matter. `trace_id`, `labels`, `priority`,
headers and timestamps are excluded, so re-sending with another trace id is still a replay (the stored job
keeps its original trace). Two simultaneous submits with one key race on the unique index; the loser gets
the winner's job (`200` replay) or the `409`. For subscription pins (`claude-sub/…`, `codex-sub/…`) the
payload compared is the client's request, so the account the broker picks never causes a `409` (the keyless
in-flight dedup compares it the same way, see the in-flight dedup paragraph above).
Equivalent requests hash equally: omitted fields and their explicit defaults (`max_tokens`, `temperature`, `model: null`)
and `null`-valued message keys (`tool_calls: null`) are the same payload. A known key is answered right after the
scope and project checks, **before** pin validation and the subscription availability/verification checks, so a
config change since the first submit cannot turn a retry into a `503`/`4xx`.

**Retention and key stability.** The key lives exactly as long as the job row: `done`/`error`/`cancelled`
rows are deleted after `JOB_RETENTION_DAYS` (default 7), after which the same key starts a fresh job. The
client must send a **stable key across retries of the same logical call** (derive it from your run/case/
attempt, e.g. `run-7:case-3:attempt-1`) and a **new key for a deliberate re-run** — the broker never
invents keys, so a per-attempt counter is the client's concern.

#### Cancel (migration 020)

`POST /v1/jobs/{job_id}/cancel` — your own project's jobs only (`404` otherwise), idempotent. The `state`
field tells what actually happened:

| `state` | Meaning |
|---|---|
| `cancelled` | the job is terminal **now**: a `pending` job (never started, or waiting out a retry backoff) became `cancelled` immediately; an `agent:*` run that had not started ended `run.cancelled` |
| `cancel_requested` | the job is `running`: a flag is set and the job ends `cancelled` at the next attempt boundary (plain LLM jobs) or when the agent worker stops the CLI; poll for the terminal outcome. The poll shows `cancel_requested: true` meanwhile. A job may still finish `done` if it completes first |
| `already_terminal` | nothing to cancel; `status` says how it ended (`done`/`error`/`cancelled`) |

`status` in the response is the job's status right now, exactly as a poll reports it.

**Billing caveat.** Plain LLM jobs are cancelled cooperatively: the flag is checked before every provider
attempt (and before a requeued job runs), never in the middle of a provider call. A call already sent to a
provider keeps running and **may still be billed**; cancel only prevents the next attempts. `agent:*` and
subscription jobs reuse the agent run's own cancel (`POST /v1/agent/runs/{id}/cancel` semantics) and need the
`llm:agent` scope (`403` otherwise); a cancelled agent run polls as `status: "cancelled"` like any other job
(it used to report `error: "run.cancelled"`; the run's own `GET /v1/agent/runs/{id}` status was already `cancelled`).

`POST /v1/jobs/cancel` cancels **all non-terminal jobs of your project** matching exactly one selector —
`{"trace_id": "X"}` or `{"labels": {"exam_run_id": "X"}}` (a labels selector matches jobs whose labels contain
all the given pairs); anything else is `422`. Response: `{"cancelled": [ids], "cancel_requested": [ids],
"already_terminal": n}`, where `already_terminal` counts matched jobs that finished before their cancel landed.
Other projects' jobs are never touched, whatever their trace or labels. Agent jobs are skipped when the key
lacks `llm:agent`. No new scope or key is needed — the ordinary `X-Project-Key`.

**Status details on every poll (2026-10-21)** (`agent/job_status.py`: `error_code`, `job_timing`,
`pending_detail`; all derived from the job row, no extra query):

- `queued_ms`: submit -> first execution start. An agent run keeps its FIRST start
  (`result_meta.first_started_at`), so a Codex auth-gate requeue or a quota wait does not reset it; an
  API job uses the row's `started_at`. While nothing has started it grows with the clock.
- `run_ms`: first execution start -> end (or now while running). It includes any later quota wait or
  client-tool wait.
- `pending_reason` (status `pending` only): `queued`, `running`, `tool_wait` (a client tool call is
  waiting for your `POST /v1/jobs/{id}/tool-results`), `waiting_quota` (the subscription hit its
  usage limit; `retry_at` = the reported reset), `capacity_busy` (requeued, e.g. the Codex start-up auth
  gate; `retry_at` = when it is runnable again).
  `retry_at` is UTC with an explicit offset (`...+00:00`). It is also set on `status: "error"` with
  `error_code: "quota_exhausted"` of a queue job, see below.
- `error_code` (status `error` or `cancelled`): a stable, machine-readable reason next to the free-text
  `error`, which is unchanged. Agent runs store their `error_class` (`result_meta.error_class`); older
  rows fall back to the `<class>: ` prefix of `error`.

| error_code | meaning |
|---|---|
| `subscription_disabled` | the provider account's organisation disabled subscription access (owner action needed) |
| `auth_refresh_failed` | the CLI could not refresh its login token (transient; retry) |
| `quota_exhausted` | usage limit hit and the reset (or, for an estimated reset of a whole refused account, the next check) is past the job's deadline; or no subscription of the job could answer because all of them are out of quota (see below) |
| `project_disabled` | the project is inactive or missing; a pending subscription-first run ends here instead of going back to the API walk |
| `tool_call_expired` | no tool result arrived within `AGENT_TOOL_WAIT_S` |
| `tool_not_called` | `tool_choice` required a tool, the model answered without one (after the reminders) |
| `worker_restarted` | the worker died mid-run (found stale after wall timeout + grace) |
| `cli_killed` | the CLI process was killed from outside, for example when memory ran out |
| `capacity_busy` | the run could not start (session / auth-gate lease) after its requeue cap |
| `project_disabled` | the project was deactivated or deleted after the submit, before any provider call was sent (see below) |
| `sent_call_not_retried` | the project was disabled after a provider call went out and that call failed (or the worker died mid-run): it may be billed; not retried, request unit kept (`SENT_CALL_NOT_RETRIED`) |
| `cancelled` | cancelled by the client |
| `internal_error` | an unclassified failure |
| any other | the run's own error class as is, e.g. `cli_error`, `route_disabled`, `model_unavailable`, `invalid_json`, `client_tool_protocol` |

**A queue job whose subscriptions are all out of quota (2026-12-24)** (`services/queue_quota.py`: `spent_quota`,
`SpentQuota`). When such a job ends without an answer (queue deadline, no step answered, last retry), it carries `error_code: "quota_exhausted"`
and `retry_at`, the earliest reset among the accounts of its subscriptions. `retry_at` is `null` when the reset of any of them is unknown.
`error` keeps the earlier reason and adds that every subscription of the job is out of quota, with the reset time.

- It applies to any `key_tier: "subscription"` job, which never walks the API steps, and to any other job only when its
  queue has only subscription steps. A queue with an API step keeps its earlier errors, because that step could have answered.
- Every account the project may use for every configured subscription has to be paused by its quota or to have refused this
  very job for it. If one of them was free, busy, logged out or failed for another reason, the error stays as before.
- The time is the reset confirmed by the CLI or the reset of a used up window in the login's latest fresh quota measurement
  (`accounts.exhausted_until`), whichever is later. The end of an unconfirmed pause is not reported: Codex prints local
  time without a zone, so with `AGENT_CLI_TZ` unset its pauses are backoffs of up to 30 minutes, not the reset.
- Routing, model order, deadlines, pauses and budgets are unchanged. `agent.office.nightly` keeps its own refusal
  `subscriptions unavailable`.

**Queued jobs of a disabled project (2026-12-14).** A queued job of a project with `is_active` false, or of a deleted project, no longer executes. Request auth
checks the flag only at submit; the job dispatcher checks it at claim (chat and the other lanes, transcription,
image, video, speech, Vivix, requeued jobs and the subscription-first handoff), before every provider attempt
of a queued job, and the agent executor checks it before the CLI starts. Synchronous routes are unchanged.

A job stopped before any provider call ends `status: "error"` with `error: "project_disabled"` and
`error_code: "project_disabled"`. An agent run ends with `project_disabled: ...` from a `run.failed` event. A
failed subscription-first run is reverted to the API walk as before, and the dispatcher then ends it
`project_disabled`; a run refused with `project_disabled` is not reverted.

A call already in flight at a provider is **not** interrupted: its answer is delivered and booked. A sent call
that fails afterwards is not retried and ends `sent_call_not_retried`. Sent video and speech jobs keep their
reconciliation states, and a sent Vivix job ends with the error text `Vivix submission requires reconciliation`
(`VIVIX_UNRESOLVED`; its `error_code` is `internal_error`) and its hold kept. Holds and the request-cap unit are described in
[budget-reservations.md](budget-reservations.md#holds-of-a-disabled-projects-queued-job) and under the lifetime
request cap above.

`poll_after_s` is the broker's suggested wait before the next poll: 2 only in
the submit response, then 5 s for a job under 30 s old, 10 s under 2 min, 20 s
after that (`next_poll_after_s`). A job belongs to exactly one project — polling someone else's
`job_id` is a `404`. Poll is a pure read; the dispatcher owns the lifecycle —
a job whose worker died mid-run sits in `running` past the stale window and is
re-queued by the next tick (so a deploy delays answers, never drops them), and
a job with no capacity is re-queued with backoff until it succeeds or gives up
after the retry cap. A dead-worker reclaim, or a graceful shutdown that interrupts a paid call, uses a per-capability
cap (`worker_deaths`): 2 for video, image and transcription, 8 for the rest (see architecture.md, Resilience).
The job's **final retry escalates to paid-tier keys only**
(`paid_only`, 2026-07-16) — the last attempt may be billed even when free
capacity would eventually recover, so a job never dies while a paid key has
budget. `chat:deep` is **async-only** (nemotron runs minutes);
`POST /v1/chat` returns `410 Gone` for every capability. `POST /v1/deep` +
`GET /v1/deep/{job_id}` remain as backward-compatible aliases of the generic
endpoints.

**Route queues: `queue=<name>` and `route` (2026-12-18).** `POST /v1/jobs?queue=<name>` runs a
chat job on a named route queue instead of `capability=`. The queue fixes the lane and the models:

- `capability`, if also given, must equal the queue's capability, else `400`. An agent chain decides its own lane, so another known chat `capability` is not refused and runs on the chain's own lane; an unknown value is `400`. An image, an inline video or PDF, or `capability=vision` runs on lane `vision`, only on the steps with vision (subscription steps verified for image input included, but not for a video or PDF); a chain without such a step answers `400`. Another `capability` and an inline video or PDF used to end with `400`, so they run as `no_paid: true`; a chain with only paid steps for them, or `key_tier: "paid"`, still answers `400`. An image sent to a chain of another lane runs as `no_paid: true` too, with the same `400`. `agent.office.nightly` still refuses another capability (`400`).
- A body `model` with `queue` is `400` (the queue chooses the models).
- An unknown queue is `404`. `owner_project_id` is stored for the console (B2) and is not enforced in B1: any project with the lane's scope may submit to any queue. Queues are on by default; with `ROUTE_QUEUES_ENABLED=false` `queue=` answers `503`, and capability calls keep their built-in route.
- A queue has 1..6 steps (`steps` JSONB; see [routing.md](routing.md#route-queues-2026-12-18)). A step may be a subscription step (`codex-sub` or `claude-sub` with its own `model`), placed anywhere among API steps. The dispatcher respects the saved order. A failed subscription resumes at the following step under the same deadline. Different models or tiers of one provider may occupy consecutive positions.
- Both refusals happen **before any job exists**: no job id is created. The body keeps FastAPI's `detail` and adds `error`:

  ```
  404 {"detail": "unknown route queue 'x'", "error": {"type": "queue_absent", "stage": "before_job"}}
  503 {"detail": "route queues are switched off", "error": {"type": "queues_off", "stage": "before_job"}}
  ```

  Only `queue_absent` and `queues_off` mean "no route queue here": a client may retry once on its old `capability=` route. Every other refusal (`400` model with `queue`, capability mismatch as described above, `403`, `429`) is final and must not fall back. The body is built by `QueueRefused` (`routes/queue_refusal.py`), an `HTTPException` that keeps `detail` and adds `error`.

Before switching on a dispatcher, call `GET /v1/queues/{name}/readiness?require_subscription=true`
with its `X-Project-Key`. The response includes `ready`, `reason`, `queue`, and `version`.
A positive result requires an active queue, the lane scope and a valid subscription configuration
for that project. Disabled routing, an inactive queue, a missing required subscription step,
or absent project and model configuration return `ready: false` with a reason.
This check reads configuration only. It creates no job, calls no provider, and measures neither
account quota nor queue load.
The `queue_readiness` handler returns `QueueReadiness` and uses
`subscription_chain.route_configured` to check whether at least one subscription step is
available to the project. A queue with a configured primary can report ready while a reserve
is disabled or unverified. The dispatcher applies each account's billing gate and skips
unavailable steps before continuing the queue.

- The queue name is stored in the job request (`request.queue`) and is part of the payload hash
  for queue jobs only, so capability jobs keep their hashes.
- The worker reads the queue fresh before the walk and runs the version active now. A retired or unknown queue fails the job (`unknown route queue`). The queue wait counts against the run deadline (`deadline_ms`, or `run_deadline_ms` for an agent chain); with no
  free slot before it the `route` trace records `queue_busy`. For an agent chain the slot wait ends earlier, once its API steps no longer fit (see routing.md, "Agent chains").
- The `202` submit answer (`ChatJobSubmitResponse`) has `wait_s`. It is `null` for capability jobs, and for a `queue=` that is not an agent chain (`agent.office.nightly` included). For an agent chain it is `ceil(longest_run_ms / 1000)`: one pass of the chain ends within this many seconds, every step at its full timeout. A client that waits less may leave before the last model answers. A client with its own shorter budget should cancel the job (`POST /v1/jobs/{id}/cancel`): no further model starts. A repeat with the same `Idempotency-Key` returns the same job, never a second one.

Poll responses of chat jobs carry a `route` object:

```
"route": {"queue": "chat-smart", "version": 0,
          "steps": [{"provider": "…", "model": "…", "ms": 812, "outcome": "ok"}],
          "chosen": {"provider": "…", "model": "…", "key_label": "…", "usage_id": 123}}
```

`chosen.usage_id` is the `usage_log` row of the answer (absent when nothing answered). The console
sums queue spend by it. `route` is filled when the job is `done`, and on `error` when a queue deadline failed. `outcome` is
one of `ok`, `timeout`, `no_key`, `deadline`, `queue_busy`, `skipped:tools|media|json|size|tier|subscription`,
`EmptyBody`, `InvalidJSON`, or the provider error kind. For capability jobs other than `chat:fast`
and `chat:smart`, `queue` and `version` are `null`. `chat:fast` and `chat:smart` run on the system
queues `chat-fast` and `chat-smart` (see [routing.md](routing.md#route-queues-2026-12-18)), so a
plain `capability=chat:fast` job reports them too. Queues are managed under `/management/queues`
(see "Owner console route queues" below).

### Long-poll job results — `GET /v1/jobs/{id}?wait` and `POST /v1/jobs/wait`

Instead of polling every 1–2 s, a client can hold a request open until its job (or any of
its jobs) finishes. Both forms return the same job payloads as the plain poll. Without `wait`
(or with `wait=0`) `GET /v1/jobs/{id}` behaves exactly as before.

**`GET /v1/jobs/{id}?wait=<seconds>`**

- `wait` is optional: a number ≥ 0, clamped to 25. Default `0` = the old immediate poll.
- If the job is already terminal (`done` | `error` | `cancelled`) the response returns at once.
- Otherwise it returns as soon as the job becomes terminal, or with the current pending state
  after `wait` seconds.
- The body is exactly the plain poll body (`DeepJobResponse`, including `poll_after_s` while pending).
- `404` unknown or another project's job; `422` negative `wait`; `429` too many open long polls
  (see caps below).

**`POST /v1/jobs/wait`**

Body: `{"ids": [123, "124"], "wait": 25}`

- `ids`: 1..100 entries, each an integer or a numeric string. Duplicates are collapsed.
- `wait`: number ≥ 0, default 25, clamped to 25.

Response `200`:

```
{"done":     [ <job payload, exactly as GET /v1/jobs/{id} returns it>, ... ],
 "pending":  [ 125, 126, ... ],
 "unknown":  [ "999", "abc" ],
 "deferred": [ 126, ... ]}
```

- The call returns as soon as ANY listed job is terminal. Terminal jobs are returned in `done`,
  in request order, up to a size budget. If some are already terminal it returns immediately.
- After `wait` seconds with nothing finished: `done: []` and all of the caller's jobs in `pending`.
- `deferred` (integer ids, always present, usually empty): finished jobs whose results did not fit
  this response. They are also listed in `pending`.
- Size budget: one response carries at most 16 MiB of stored results (result text/base64, stored
  result metadata, produced files as base64; approximate). The constant is `MAX_RESPONSE_BYTES`
  and is not configurable. Finished jobs that do not fit are put in `deferred`, not in `done`.
  The budget goes to the longest-finished job first. That job is always delivered even if it alone
  exceeds 16 MiB, so every call makes progress.
- `pending` is a list of integer ids of the caller's jobs not delivered in `done`: jobs that are not
  terminal yet, plus `deferred` jobs.
- `unknown` lists ids that are not this project's pollable jobs: another project's, pruned,
  malformed, typed speech jobs and keyed transcription jobs (they have their own poll routes), and
  agent jobs the project may no longer read. They never fail the whole batch, and the broker
  never retries them.
- Errors: `422` for an empty list, more than 100 ids or a negative `wait`; `401`/`403` without a
  valid project key; `429` with `Retry-After: 2` when the project already holds 200 open long
  polls (counted per API worker process).

**Caps.** A project may hold at most 200 open long polls per API worker process. Above that,
both forms answer `429` with `Retry-After: 2`. Plain polls are never limited by this.

**Client guidance.** Run one waiter per process that calls `POST /v1/jobs/wait` with all of its
outstanding ids and `wait=25` in a loop. This replaces per-job 1–2 s polling. The `poll_after_s`
of submit responses still applies to plain `GET /v1/jobs/{id}` polling.

Remove ids delivered in `done` from the outstanding list before the next call. A `deferred` job
then arrives on a following call, which returns immediately. Alternatively, fetch it with
`GET /v1/jobs/{id}`, which is not limited by the budget. A client that keeps re-sending already
delivered ids may never receive the deferred ones.

How the wake-up works (in-process waiters, Redis channel, sweep) is described in
[architecture.md](architecture.md#long-poll-waiters-servicesjob_waitpy).


### List jobs by label — `GET /v1/jobs?label.<key>=<value>`

Read-only list of **your project's** jobs carrying one label pair, for a client that tags every job
(e.g. `labels.exam_run_id`) and wants to see what the broker holds under that tag. Same key, scope and
project isolation as the poll `GET /v1/jobs/{job_id}`; an `agent:*` job is listed only when a poll of it
would be allowed (`llm:agent` scope, allowlist, policy) - otherwise it is silently absent.

| Query | Meaning |
|---|---|
| `label.<key>=<value>` | **required, exactly one pair**; key and value follow the label rules (1-128 chars of `[A-Za-z0-9._:-]`). Zero or two pairs, a bad key/value, or an unknown query parameter is `422` |
| `trace_id` | optional exact match |
| `status` | optional: `pending` \| `running` \| `done` \| `error` \| `cancelled` |
| `limit` | 1..200, default 100 |
| `cursor` | opaque token from `next_cursor`; a malformed or tampered one is `422` |

Items hold metadata only: `job_id`, `status`, `capability`, `model`, `requested_model`, `created_at`, `started_at`, `completed_at`,
`labels`, `trace_id`, `idempotency_key`, `retry_count`, `cancel_requested`. Never the request, prompts,
result text, error text or secrets - poll the job for those. `model` is the model that answered (null
until done), `requested_model` the pin, if any. Ordered by `job_id` ascending.

The only accepted syntax is `label.<key>=<value>` (e.g. `GET /v1/jobs?label.exam_run_id=r42`); there is
no `labels[...]` form. **Cost:** the match is a JSONB `@>` on `deep_jobs.labels` (`_has_label` coerces the column to JSONB; its generic JSON type would compile to LIKE), served by the GIN index
`ix_deep_jobs_labels_gin (labels jsonb_path_ops)`, and the keyset walk by `ix_deep_jobs_project_id
(project_id, id)` (both migration 024). Until 024 is applied the query still works but filters `labels`
row by row within the project, so its cost grows with the project's retained jobs, not with the match
count. `no_nonterminal_in_filter` is computed once, on the first page, and carried in the cursor, so later
pages do not rescan; for `agent:*` rows that first-page check reads only `model` and `account_id` of the
request, never the whole document.

Response: `{jobs, next_cursor, pagination_complete, no_nonterminal_in_filter, high_watermark,
retention_days, as_of}`.

- `pagination_complete` - there is no further page within the watermark (`next_cursor` is `null`).
- `no_nonterminal_in_filter` - computed once, on the first page (then carried in the cursor), by a separate query over the **whole** label/`trace_id`-filtered
  set up to the watermark (the `status` filter is ignored, so `status=done` cannot claim that nothing is
  in flight): no job of that set is `pending` or `running`. It is independent of paging: the last page can
  hold only `done` jobs while an earlier page had a `running` one.
- `high_watermark` - the highest `job_id` of your project when the first page was served; the cursor
  carries it, and every later page is bounded by `id <= high_watermark`.
- `retention_days` - `JOB_RETENTION_DAYS`; finished jobs older than this are purged.
- `as_of` - server time of this page.

**What a listing does not prove.**

- The snapshot is **not atomic across pages**: the *set* of ids is fixed by the watermark, but a listed
  job's `status` can change between pages.
- A job created after the first page (`job_id` above `high_watermark`) is not in this walk; start a new
  walk (no cursor) to see it.
- Finished jobs older than `retention_days` are deleted, so the list cannot prove that a job never
  existed. A client must reconcile against the job ids it submitted itself (poll the missing ones).
- A row id can become visible slightly out of order under concurrent inserts, so a job committed in the
  instant of the first page may fall on either side of the watermark.

### `/v1/embed?provider=<p>` (default `voyage`)

The broker retries **up to 5 keys of the same provider** on failure
(2026-07-02) before returning `502`. It does **not** fall back to a different
provider — `voyage-4` and `cohere embed-english-v3` are different vector
spaces, and silently switching mid-batch would poison a vector index with
incomparable embeddings. `provider` is your explicit choice; the broker only
rotates keys within it. If you need a specific fallback provider, call
`/v1/embed?provider=cohere` yourself and re-embed the affected batch — don't
mix vectors from two providers in one index.

### `/v1/decisions` — typed decisions (2026-09-23)

A **decision model** does not write text. It takes `state` (the text to judge)
and named, typed `questions`, and returns one typed answer per question with
calibrated probabilities. Served by TypeSafe **Jev** (`typesafe/jev-1.13`) on
OpenRouter's dedicated `/api/alpha/decisions` endpoint — the model refuses
`/chat/completions` outright, which is why this is not a `/v1/jobs` capability.

```json
POST /v1/decisions
{"state": "Help! My payouts have been failing for 3 days.",
 "workflow": "triage",
 "questions": {
   "urgent":  {"type": "noul",   "instructions": "Is this urgent?",
               "criteria": {"true": "time-sensitive", "false": "not urgent"}},
   "project": {"type": "choice", "instructions": "Which project?",
               "criteria": {"itstep": "the academy", "veranda": "the bar"}},
   "weight":  {"type": "score",  "instructions": "How important?",
               "criteria": ["noise", "low", "high"]}}}
```

```json
{"answers": {
   "urgent":  {"type": "noul", "noul": 0.95},
   "project": {"type": "choice", "choice": "itstep",
               "probabilities": {"itstep": 0.81, "veranda": 0.19}, "confidence": 0.7},
   "weight":  {"type": "score", "score": 1.8, "probabilities": {"0": 0.05, "1": 0.1, "2": 0.85},
               "confidence": 0.8}},
 "provider": "openrouter", "model": "openrouter/typesafe/jev-1.13",
 "model_served": "typesafe/jev-1.13-20260917",
 "tokens_in": 307, "tokens_out": 23, "cost_usd": 0.0000129,
 "latency_ms": 350, "key_label": "gemma4", "request_id": 512700}
```

Question shapes are checked **before** a key is used and a bad one returns
`422`: `noul` criteria must be exactly `true`/`false`, `choice` takes 1–255
options, `score` 2–10 ordered levels. Up to 64 questions per call — send every
decision about one `state` in a single call, it is billed once for the input.

- **Paid keys only.** The lane rotates OpenRouter keys with `tier='paid'` and
  scope `llm:decision`. A `$0` free-tier key is *not* refused by this model
  (measured: 200 OK, cost booked) — paid-only is a routing choice, so the
  spend lands on the account holding the prepaid credit and its spend limit.
- **Caps apply.** The reservation is priced at jev's own $0.042/M input rate
  (LiteLLM has no price for it and would reserve $0, letting a project run
  past its daily cap).
- **Price.** $0.042 per million input tokens, $0 output. Measured on 120 real
  Vera triage events: median 0.36 s, p90 0.46 s, ~$0.000055 per event with
  four questions.
- **Cost booked.** `cost_usd` is the `usage.cost` OpenRouter reports, even `0`. When OpenRouter omits it, the registry/LiteLLM estimate is booked instead, never a silent $0. `model_served` follows the chat-path rule: `null` when the provider just echoes the requested model.
- **Free fallback (2026-10-03).** Jev is always the primary. If the caller did
  not pin `model` and Jev fails on a key (provider error, or the project/global/key
  cap blocks the reservation), `run_decision` immediately retries on the SAME
  key with Inception **Mercury Decide** (`openrouter/inception/mercury-decide:free`,
  $0, same endpoint and response shape). The fallback is never reserved against a
  cap (it costs $0, so a spent cap such as a `$0/day` project cap must not refuse
  it); whatever `usage.cost` it reports is still booked. `model` in the response
  names the model that actually answered. Why only a fallback: measured
  2026-10-03 in series on real Vera events against her own triage (42 events x3
  runs + 42 fresh events, mean of 4 runs), Mercury vs Jev: project 69% vs 66%,
  needs_action 76% vs 80%, importance exact 30% vs 53% (both 95-98% within one
  level). Mercury is deterministic; Jev varies between identical calls. A request
  that pins `model` gets no fallback. If the fallback fails too, the key is
  skipped and the next one is tried; all failing is `502`.
- `503` — no paid key carries `llm:decision`; `502` — every key failed; an
  HTTP `402` from the provider cools the key as out-of-money.

**Code path.** Route `decisions_endpoint` (`DecisionRequest` → `DecisionResponse`)
→ `validate_questions` (a malformed question raises `DecisionRequestInvalid` → 422,
before any key is touched) → `run_decision` in `llm_service` (key pick, cap
reservation sized by `estimate_tokens`, rotation; all keys failing raises
`DecisionFailed` → 502) → adapter `decide` in `providers/decisions.py`, which
raises `DecisionHTTPError` carrying the provider body on non-2xx. Success
returns a `DecisionOutcome` (answers, cost, latency, key label).

### `/v1/speech` — text to speech (2026-11-11)

Synchronous text → audio. Gemini TTS: `gemini/gemini-3.8-flash-tts` (default), called raw over
`generateContent` with `responseModalities: ["AUDIO"]` and one of the 30 Gemini prebuilt voices or a replicated voice id. Chain:
`gemini` only (`chains.CAPABILITY_CHAINS["speech"]`). Scope `llm:speech`.

```json
POST /v1/speech
{"text": "Доброе утро! Сегодня без сюрпризов.", "voice": "Kore",
 "style": "warm, unhurried", "workflow": "persona-voice"}
```

- `text` (required): 1–5000 characters, not blank.
- `voice`: one of the 30 prebuilt voices (`SPEECH_VOICES` in `routes/proxy.py`), default `Kore`; or a replicated (cloned) voice id `voice_…` (`voice_[a-z0-9]{4,64}`, e.g. `voice_o5dxpbotuar3`), sent as `voiceConfig.voice`. The replicated voice is created once outside the Broker (Google `POST /v1beta/voices`); it works on the TTS models from paid tier 1 and expires one year after last use. An unknown voice is `422`.
- `style` (optional): a delivery hint of at most 300 characters, sent to the model as `style: text`.
- `model` (optional): a pin, as for the other lanes. Must be a speech model: `gemini/gemini-3.8-flash-tts` or the cheaper `gemini/gemini-3.8-flash-lite-tts`; a pin to a model that does not serve speech is `400`.
- `workflow` (optional): the usual tag.

Response: `{audio_base64, mime_type, voice, audio_s, provider, model, model_served, tokens_in, tokens_out,
cost_usd, latency_ms, key_label, request_id}`. `mime_type` is `audio/wav` (24 kHz mono 16-bit PCM, verified
live 2026-11-11); `audio_s` is the duration in seconds.

- **`key_tier`** (optional): `auto` or `paid`; `free` is `422` because speech runs on paid keys only. See [Key tier](#key-tier-2026-11-21). `/v1/speech/jobs` takes the same field.
- **Paid keys only.** The default lane rotates Gemini keys with `tier='paid'` and scope `llm:speech` (`run_speech`). A free key is never picked.
- **Caps apply.** The reservation goes through `run_attempt` like the other lanes. A spent project or global daily cap returns `502` with the cap message (not `503`).
- **Price.** `gemini-3.8-flash-tts`: $0.50 per million text tokens in, $9.00 per million audio tokens out (25 audio tokens per second, about $0.0135 per minute of speech). Google list price through 2026-12-31; it doubles from 2027-01-01. The lite model is $0.50 / $6.00 per million (about $0.009 per minute). See [pricing.md](pricing.md).
- **No audio.** A `200` reply with no audio (blocked or empty) is a failed attempt. If Google reported `usageMetadata`, that attempt books the reported tokens and their cost (the same price as a successful call); without it, `$0`.
- **Timeout.** `GEMINI_TTS_TIMEOUT_S` (default 60 s).
- **Bad key.** Only a 400 whose JSON body has `error.details[].reason` `API_KEY_INVALID` marks the key as bad (expired keys too); the walk then tries the next paid key. Other HTTP 400 responses are not read as a bad key.
- **Errors.** `403` without `llm:speech`; `422` invalid body or unknown voice; `400` pinned model that does not serve speech; `503` no paid key carries `llm:speech`; `502` every key failed, or a spent cap.

#### ElevenLabs explicit speech

To use ElevenLabs, pin `elevenlabs/eleven_multilingual_v2` on synchronous `POST /v1/speech`
and supply a voice ID from your ElevenLabs workspace in `voice`. Leave `style` blank for this
provider. `is_elevenlabs_pin` and `valid_elevenlabs_voice` enforce the provider-specific
inputs. `speech_pin_providers` allows the explicit model while the default still uses Gemini.
Streaming and queued speech continue to use Gemini.

```json
{"text":"Привет", "model":"elevenlabs/eleven_multilingual_v2", "voice":"YOUR_ELEVENLABS_VOICE_ID"}
```

In Providers, choose `elevenlabs` and enter an ElevenLabs API key. The catalogue supplies
`default_scope: "llm:speech"` and `default_tier: "paid"`. The selected project also needs
`llm:speech`. The key test uses the broker's read-only catalog probe and checks access to
Multilingual v2. An active synthesis request requires the key's text-to-speech permission.
Account ID is optional in the common form and ElevenLabs does not use it.
[Authentication and key permissions](https://elevenlabs.io/docs/api-reference/authentication).
[Models endpoint](https://elevenlabs.io/docs/api-reference/models/list).

`ElevenLabsTtsTransport` uses the vendor's [Create speech API](https://elevenlabs.io/docs/api-reference/text-to-speech/convert)
and returns 24 kHz mono PCM in the existing WAV response. `character_cost` prices the
vendor's reported `character-cost` at the [public Multilingual v2 rate](https://elevenlabs.io/pricing/api)
of $0.08 per thousand characters. The standard paid ledger reserves against a conservative
UTF-8 byte count. Speech usage records its dollar cost with zero language-model tokens.
An ambiguous response retains its reservation without sending another synthesis request.
Known usage is recorded even when the returned audio could not be used.
[Generation cost headers](https://elevenlabs.io/docs/api-reference/introduction/).

### `/v1/speech/stream` — streamed text to speech (2026-12-13)

Same lane, keys, caps and body as `/v1/speech` (scope `llm:speech`, paid gemini keys only, the same
key walk as `run_speech`), but the audio is streamed while Google generates it. Gemini `streamGenerateContent?alt=sse`
(`providers/gemini_tts_stream.py`), same models and voices.

```json
POST /v1/speech/stream
{"text": "Доброе утро! Сегодня без сюрпризов.", "voice": "voice_o5dxpbotuar3",
 "model": "gemini/gemini-3.8-flash-lite-tts", "key_tier": "paid"}
```

- **Body:** the `SpeechRequest` of `/v1/speech`, field for field: `text`, `voice` (a prebuilt voice or a
  replicated `voice_…` id), `style`, `model` (pin to `gemini/gemini-3.8-flash-tts` or
  `gemini/gemini-3.8-flash-lite-tts`), `workflow`, and `key_tier` (`auto` or `paid`; `free` is `422`).
- **Response:** HTTP `200` with a raw body, not JSON, no WAV header: `Content-Type: audio/l16;rate=24000;channels=1`
  (16-bit little-endian mono PCM at 24 kHz) and `X-Audio-Rate: 24000`. Chunks are sent as Google produces them,
  so the caller can start playback before the phrase is complete. Cost, tokens and key are not in the body;
  they are booked to the usage row like the other lanes.
- **Errors before the first audio** are HTTP answers with a FIXED text, never the provider's own: `403`
  without `llm:speech`; `422` invalid body or unknown voice; `400` pinned model that does not serve speech;
  `503` no paid key carries `llm:speech` for this model right now (also while its quota parks the model);
  `502` `speech failed: <category>` — `rate_limited` (the caller may ask the other TTS model), `budget` (a spent
  cap) or `provider_error` (`services/speech_stream.SpeechStreamFailed.reason`, `category`).
- **Failure after audio started** cuts the stream short (the connection ends without the rest of the phrase).
  Rotation to another key happens only before the first audio chunk reached the caller; after that the
  phrase is not started again on another key, and the failed attempt is booked like any other.
- **Hang-up (barge-in), before the first chunk or after it.** Before the first chunk the route itself waits
  for the ASGI `http.disconnect` next to the synthesis and answers `499` (`CLIENT_GONE`, nobody reads it;
  `first_part`: a hang-up wins even a race it ties with the first part, and no wait is left behind);
  after it the streaming response's disconnect closes the reader. Either way the synthesis stops: the next part raises
  `StopStream` (`providers/gemini_tts_stream.py`) out of the caller's sink, which closes Google's stream, and
  the one attempt is booked ONCE with what Google already produced (usage from `usageMetadata`, or by the
  produced audio at 25 audio tokens per second). A stream that ends with no audio at all books the usage
  Google reported, if any, like `/v1/speech`; a stream cut after audio is unchanged. The parts wait for the caller in a bounded `Relay`
  (`routes/speech_stream.py`, `QUEUE_PARTS` = 256, ~18 s of audio): a slow reader slows the synthesis down,
  memory never grows without limit. The end of the synthesis is a flag of its own (`Relay.finish`), not a
  queue item, so a full buffer never swallows it: a slow reader gets every part and then the end.
- **Latency (measured live 2026-12-13, paid key, replicated voice included):** first audio 0.37–0.45 s on
  `gemini-3.8-flash-lite-tts`, 0.54–0.62 s on `gemini-3.8-flash-tts`. `/v1/speech` returns the whole phrase
  in about 2–3 s.
- **Price and timeout** as `/v1/speech` (see above); `GEMINI_TTS_TIMEOUT_S` bounds the whole stream.
- **Penalties as on every lane.** A bad credential (Google's `reason=API_KEY_INVALID`) takes the key out, a
  throttle cools it. Google's per-model quotas of a paid project — TTS: 10 requests a minute and 100 a day
  per model on tier 1 (`quotaId=GenerateRequestsPerMinutePerProjectPerModel` / `…PerDayPerProjectPerModel`)
  — park only that (key, model) pair (`routing/cooldown.is_model_scoped_quota`), so a busy TTS model does not
  stop the live calls and the other models the key carries. The free tier's per-minute quota still cools the
  whole key. Error texts carry only Google's status, reason, quota id, limit and retry delay
  (`gemini_tts_stream.error_text`), never its message.

### `/v1/voice/reply` — the text of a spoken reply in a live call (2026-12-13)

**Off by default: `VOICE_REPLY_ENABLED=false` answers `404 voice reply is not enabled` before anything is
admitted, reserved or asked.** It is turned on only when SIM's cloned voice in calls is released.

The narrow sync exception to the async chat lane (`services/voice_reply.py`, `routes/voice_reply.py`,
`providers/gemini_voice_reply.py`). A phone call needs the text of her reply in about half a second:
through `/v1/jobs` (litellm) `gemini-3.5-flash-lite` took 1.0-1.65 s on a 30k-char call system, the raw
`generateContent` with the least thinking the model accepts (`thinking_level`: `minimal` up to 3.6, `low`
from 3.7) 0.45-0.73 s (measured 2026-12-13).

```json
POST /v1/voice/reply
{"system": "<persona + call rules>", "turns": [{"role": "user", "text": "Привет! Как дела?"}],
 "model": "gemini-3.5-flash-lite", "max_tokens": 200, "workflow": "sim-call-reply"}
```

- **Body (`VoiceReplyRequest`):** `system` 1-60 000 chars; `turns` 1-60 of `{role: user|model, text}`
  (`text` ≤ 2 000 chars); `model` a gemini chat model (`gemini-3.5-flash-lite` by default; another provider's
  model is `400`); `max_tokens` 16-400 (default 200); `workflow`.
- **Answer (`VoiceReplyResponse`):** `{text, model, tokens_in, tokens_out, cost_usd, latency_ms, request_id}`;
  `text` without thought parts.
- **Keys and money:** PAID gemini keys with scope `llm:chat` only, one attempt per key through
  `services/attempt.py` (reservation, caps, usage row, key penalties as on every lane), no other provider,
  `VOICE_REPLY_TIMEOUT_S` = 4 s per attempt and `VOICE_REPLY_TOTAL_S` = 5 s for the whole walk (every
  attempt gets the time left of it, none starts with less than `MIN_ATTEMPT_S` = 0.5 s). Cost:
  `estimate_llm_cost` on Google's usage (thoughts counted as output).
- **Hang-up.** The walk runs in its own task, awaited shielded: a request cancelled because the caller hung
  up (or a shutdown) does not cancel the attempt mid-call — it ends on its own deadline and books what Google
  answered once, through `services/attempt.py`. The caller leaving is seen two ways: the request is cancelled, or —
  under a real server, which does not cancel a non-streaming handler — the route's watcher gets the ASGI
  `http.disconnect` after the body; both set the walk's `gone` event. Each attempt's call checks `gone` and
  the time left RIGHT BEFORE it asks the provider (after the key pick and the reservation, which may both
  take time): a caller gone or less than `MIN_ATTEMPT_S` left raises `Abandoned` (a BaseException), so
  `run_attempt` releases the reservation, books nothing and penalizes no key; the walk ends with the
  category `client_gone` (`GONE`) or `timeout` (`TIMED_OUT`). A failure of the attempt already in flight
  is booked once and no other key is tried.
- **Errors** carry a fixed text only, never Google's: `403` without `llm:chat`; `422` invalid body; `400` a
  pin gemini does not serve; `503` no paid key for the model now; `502` `voice reply failed: <category>`
  (`rate_limited`, `budget`, `provider_error`, `timeout`, `client_gone`; `VoiceReplyFailed.reason`). The caller (SIM) answers with
  the live model's own voice on any failure, so failures are meant to be fast.

### `/v1/speech/jobs` — queued text to speech

`speech_job_submit` takes the same JSON as `/v1/speech` and requires
`llm:speech` plus `Idempotency-Key: tts-<unix-ms>-<lowercase-uuid-v4>`.
Use one stable key per intentional utterance, persisted before submitting.
Keys can start a job only within 24 h of creation (2 min future skew allowed).
A first admission commits the task and, where configured, one lifetime request
unit together, then returns 202. A same-key replay returns 200 and
`Idempotent-Replay: true`; different input or a different typed lane under the
same project/key returns 409. For a lost admission response, use
`speech_job_by_key` (`GET /v1/speech/jobs/by-key/{key}`) with the same key and
project. It is read-only and works while the receipt is retained, even
after the window for creating a new task closes. Do not interpret 404 as
proof the provider request did not occur.

`speech_job_status` (`GET /v1/speech/jobs/{id}`) returns only short metadata
and one state: pending/running/done/error/unknown/cancelled. Poll the same ID.
`speech_job_result` is GET on its `result_url` and returns private, non-cacheable
binary `audio/wav`, at most 8 MiB, for one hour. Only Gemini 3.8 Flash TTS and
Gemini 3.8 Flash-Lite TTS are enabled for this typed unary route. The
[Gemini migration guide](https://aistudio.google.com/docs/speech-generation#migration)
specifies native RIFF WAV for this call. Broker independently checks and
normalizes to 24 kHz mono signed 16-bit little-endian PCM in a WAV container.
No headerless PCM or unknown content type is served. A pending or unsuccessful
job has no result (409); expired bytes return 410. Outputs and reusable metadata
are separated; old keys cannot dispatch after the receipt row ages out. All
reads require the same active project and current `llm:speech`. Foreign jobs
return 404, as do speech IDs on the generic `/v1/jobs/{id}` and `/v1/deep/{id}`
routes regardless of scope. Speech is excluded from generic lists, paging
watermarks, in-flight indicators, and both generic cancellation routes.
Speech cancellation is not exposed. Repeated reads never call Gemini.

The worker commits the paid estimate hold and a prepared record in one budget
transaction. Only a verified prepared record (no send fence) can refund that
hold after a crash. A second commit fences the single bounded Gemini POST.
Queued Speech rejects compressed upstream response bodies and limits the
raw upstream response body to 12 MiB. After the send fence, timeout/uncertain
outcomes become `unknown`:
never rotate, auto-resend, or fall back to synchronous speech. No upstream
receipt is available to fetch a possibly billed reply; conservatively retain
its hold for accounting, unless Google refused it with an HTTP 4xx (see the refusal
paragraph below). Cancellation after dispatch may still be billed.
Settlement requires both usage counters and positive audio output tokens,
even when the returned WAV passes structural checks. Missing or zero output
usage leaves the outcome unknown and retains the hold.
If usage is known but audio is malformed/unsupported, the worker records the
actual cost as an unsuccessful attempt and returns terminal
`speech_result_unsupported`, with no result and no automatic retry.
Successful bytes and accounting commit together; input is stripped on
terminalization. Existing synchronous, video and live routes are unchanged.

A Google HTTP refusal of the generate call with status 400, 401, 402, 403, 404, 413, 422
or 429 is not billed: Google's billing FAQ documents an HTTP 4xx answer as not billed for
tokens (https://aistudio.google.com/docs/billing), and the TTS models are token-billed. Such an attempt books $0 with that
`http_status`, settles the hold and gets the ordinary key penalty: 429 cools the key;
401, 403 and a bad-key 400 mark it dead; a plain 400 or 404 is not penalised. The job
ends `error` with `speech_request_refused`. There is no retry and no other key. Any
other status (5xx, 408, 409, 499), redirect, timeout or broken connection keeps the
hold and ends `unknown`. Jobs already stuck `unknown` are not released by this change;
the admin resolve endpoint still accepts video only.

Speech admission is disabled by default (`ASYNC_SPEECH_ADMISSION_ENABLED`).
Enable only after all production queue workers on the same release have the
speech fence and isolated worker/HTTP/retention checks pass. Turning off
admission leaves status/results readable. Before returning to an older worker
binary, disable admission and drain or inspect outstanding speech jobs.

### `/v1/video/jobs` — prompt → video clip (2026-11-14)

Asynchronous only: `202` with a `job_id` at once, then poll `GET /v1/jobs/{id}`. Submit is `video_submit`
(`routes/proxy.py`); the job runs `run_video` (`services/video_service.py`). Chain: `gemini`, `heygen`
(`chains.CAPABILITY_CHAINS["video"]`). The request's `provider` picks one of them; there is no fallback
between them. The default is `gemini`: Gemini Omni Flash (`gemini/gemini-omni-1.2-flash`) through the raw
Interactions endpoint. `heygen` also needs the `llm:video:heygen` project scope and an `Idempotency-Key`,
see [heygen-video.md](heygen-video.md). Scope `llm:video`. Veo is no longer served on the Gemini API;
see [history/provider-choices.md](history/provider-choices.md).

```json
POST /v1/video/jobs
{"prompt": "A paper boat drifts down a rain-soaked street at dusk", "duration_s": 5,
 "aspect_ratio": "16:9", "resolution": "360p", "workflow": "video-test"}
```

Body (`VideoJobRequest`):
- `provider`: `gemini` (default) or `heygen`.
- `prompt` (required): 1–4000 characters, not blank.
- `duration_s`: whole seconds, 3–15; default `5`.
- `aspect_ratio`: `9:16` (default) or `16:9`; HeyGen also takes `1:1`.
- `resolution`: gemini `720p` (default) or `360p` (360p costs about a third of 720p); HeyGen `768p` (default) or `480p`, with a duration of at least 5 s.
- `image_base64` (optional): a reference image (first frame / subject), at most 4 MB decoded. `reference_image()` decodes and validates it; invalid base64, empty or oversize is `400`. `image_mime`: `image/jpeg` (default), `image/png` or `image/webp`.
- `image_role` (HeyGen only): `reference` (default) or `first_frame`, where the image is the literal first frame, the output follows its proportions and `aspect_ratio` is ignored. `end_on_image: true` with `first_frame` also guides the last frame with the same image. With Gemini or without an image: `422`. See [heygen-video.md](heygen-video.md#opening-on-an-exact-still).
- `model` (optional): a pin, as for the other lanes. It must be a video model of the chosen provider (`gemini/gemini-omni-1.2-flash` or `heygen/heygen-video-1`); any other pin is `400`.
- `workflow` (optional): the usual tag.

- `key_tier` (optional): `auto` (default) or `paid`; `free` is `422` because video runs on paid keys only. See [Key tier](#key-tier-2026-11-21).

Response `202`: `{job_id, poll_url, poll_after_s: 10}`.

Poll `GET /v1/jobs/{id}` as usual. A finished Gemini video job has `text: null` and carries `video_base64` (the MP4, base64), `mime_type` (`video/mp4`) and `video_s` (clip length in seconds), plus the usual `provider`, `model`, `model_served`, `cost_usd`, `latency_ms`, `key_label` and `request_id`. The queued request keeps the prompt and reference image in its `video` payload (`video_job_payload` / `video_request_from_job`); the dispatcher's `video` branch runs it through `_run_video_job`.

The staged Vivix request shape is `{ "provider": "vivix", "model": "<exact model>",
"inputs": { ...native A1/W1 fields... } }` with mandatory `Idempotency-Key` and
`llm:video` project scope. It currently returns **503 disabled**: no trusted runtime
or activation configuration is shipped. Quotes, credentials and account selection
are never accepted from this request. When a future authorized runtime is wired,
the separate durable Vivix branch returns a settled `video_url` and
`billing_status`, not `video_base64`; unknown billing stays null while pending.
See [Vivix integration and remaining gates](vivix.md).

- **Paid keys only.** `run_video` rotates the chosen provider's keys with `tier='paid'` and scope `llm:video`; a free key is never picked. With no such key the job is requeued like any job with no capacity.
- **Caps apply.** The reservation is `estimate_video_cost`, through `run_attempt`. A spent project or global cap ends the job with the normal budget message.
- **Retries.** `VideoFailed` (every key failed) is retried at most `VIDEO_MAX_RETRIES` (2) times instead of the usual eight, because every finished generation is billed. A worker that dies mid-render is reclaimed at most 2 times (`worker_deaths`). A create with an unknown outcome, and any error after an accepted create, is never resubmitted automatically; see Rejected video below.
- **Rejected video.** A create that Google answers directly with HTTP 400, 401, 402, 403, 404, 413, 422 or 429 is documented as unbilled, so the job books $0 and releases its hold. The ordinary key penalty applies (429 cools the key, 401/403 marks it dead, 400 is not penalised unless it is a bad-key error), and the dispatch fence is lifted so the job may POST again. A 400 ends the job in `error` at once (`gemini-video HTTP 400`): no other key, no retry. The other statuses try the next paid key; if all fail, the job is retried at most `VIDEO_MAX_RETRIES` (2) times.
  - A create answered with 5xx, 408, 409, 499, any other status, a redirected refusal, a timeout or a broken connection has an unknown outcome. The hold stays, the key is not penalised, and no other key or new POST is tried. The job ends in `error` with `media outcome unknown; automatic resubmit prohibited` until reconciliation.
  - Any HTTP error on a poll or download after an accepted create (any status, including 4xx), and a 200 answer with no clip (for example a blocked prompt) when a receipt id was stored, keep the hold and apply no key penalty. The job is re-checked with GET only, at most 2 times, then parked as `reconciliation_required`.
- **Timeout.** One ceiling, `GEMINI_VIDEO_TIMEOUT_S` (default 420 s), covers the create call, polling of a still-running interaction, the wait for the hosted file to become `ACTIVE`, and the MP4 download. Poll interval: `GEMINI_VIDEO_POLL_S` (default 5 s). Running out of time raises a plain `RuntimeError`, not `TimeoutError`, so the paid key (shared with speech and live) is not cooled.
- **Output.** Clips always carry a native audio track (the API has no switch for it) and Google's invisible SynthID watermark.
- **Price.** About $0.12 for a 5 s 360p clip, about $0.35 for a 5 s 720p clip. See [pricing.md](pricing.md).
- **Errors.** `403` without `llm:video`; `422` invalid body; `400` bad image or a pinned model that does not serve video. Generation failures show on the job, not at submit.

Optional headers: `Idempotency-Key` (1–128 characters of `[A-Za-z0-9._:-]`, else `400`). Same key with the same payload returns the same job with `202` and `Idempotent-Replay: true`, with no new render and no request-cap unit spent. Same key with another payload is `409 idempotency_key_conflict` with `existing_job_id`. A failed job stays under its key: retry with a new key to render again.

#### Named video queues

A caller with `llm:video` can send a clip to an active named queue at
`POST /v1/video/jobs?queue=video.generate`. Send `confirm_paid_generation: true`
for that individual clip, with an `Idempotency-Key` unique to the confirmation.
Omit `model`. Standard prompt requests select the first Gemini step. A
`NamedVivixRequest` uses `provider=vivix` with typed `inputs` and selects the first
compatible World or Avatar step in saved order. Input schemas cannot be converted
implicitly. A mismatched queue returns 422. Model selection finishes before
authorization and billing. No other step is tried after a send or uncertain outcome.
Vivix remains disabled (503) until account, quote, media and receipt checks are active.
The endpoint keeps the same `202` response and `GET /v1/jobs/{id}` polling.
Its poll response adds `route.queue` and `route.version` from admission, and
`route.chosen` with the executed model and usage ID after a finished clip
(`video_route_meta`).

The step and version are fixed when the job is admitted. If the caller loses
the response, resend the same request and key, even if the queue has since
changed. The broker compares the request through `keyed_payload_hash`. A replay
cannot create another job or spend another request-cap unit. A different clip
under the same key returns `409`. An unknown or inactive queue
returns `404` for new work. If named queues are disabled, new work returns
`503`. The existing project/key/global spend caps, billable dispatch fence,
and individual provider reconciliation apply to every named clip.

A named queue is managed with the ordinary queue endpoints. For example,
send this draft to `POST /management/queues/video.generate/versions`:

```json
{
  "kind": "request_type",
  "capability": "video",
  "steps": [{
    "provider": "gemini",
    "model": "gemini/gemini-omni-1.2-flash",
    "tier": "paid",
    "timeout_ms": 420000
  }],
  "deadline_ms": 420000
}
```

Call `POST /management/queues/video.generate/versions/{version}/check` for a
cost-free static check (`ok: true, live: false`). The ordinary
`POST /management/queues/video.generate/versions/{version}/activate` makes
that version available, and `GET /v1/queues/video.generate/readiness` checks
the active configuration with the video project key. These calls enqueue no
clips and contact no video provider.

A video queue accepts up to six distinct models with paid tier, explicit pins
and the sum of their timeouts within the queue deadline. The model catalogue
marks configurable models with `video_queue_eligible` and runtime support with
`video_queue_active`. An inactive Vivix entry in `VIVIX_VIDEO_IDS` can be configured
but does not authorize spending or enable ordinary model pins. The Vivix timeout
bounds the initial submission window. The paid Gemini step
timeout, bounded by the configured Gemini video ceiling and queue deadline,
covers the initial provider walk. Recovery of a known billable receipt uses the
existing GET-only reconciliation and its own timeout. Queue-specific budget,
concurrency, JSON, and data-policy overrides are unsupported and fail validation.
The video endpoint accepts the typed clip request. Chat requests to `/v1/jobs`
continue to use the chat queues.

### `/v1/images/jobs` — prompt → image (2026-11-21)

Asynchronous only: `202` with a `job_id` at once, then poll `GET /v1/jobs/{id}`. Lane `image`, scope `llm:image`, chain `gemini` only (`chains.CAPABILITY_CHAINS["image"]`). Submit is `images_submit` (`routes/images.py`). The job runs `run_image` (`services/image_service.py`), which calls `generate_image` (`providers/transport.py`, Protocol `ImageTransport`) and the raw Gemini transport `GeminiImageTransport` (`providers/gemini_image.py`). The Codex subscription image route (`POST /v1/jobs` with a `codex-sub` model) is unchanged and separate.

```json
POST /v1/images/jobs
{"prompt": "A paper boat drifts down a rain-soaked street at dusk, watercolor",
 "references": [{"image_base64": "data:image/png;base64,...."}],
 "aspect_ratio": "9:16", "image_size": "1K", "workflow": "sim-cover"}
```

Body (`ImageJobRequest`):
- `prompt` (required): 1–8000 characters, not blank.
- `references` (optional): 0–8 items `{"image_base64": "<base64 or data:image/...;base64,...>", "mime": optional}`. `mime` is `image/jpeg`, `image/png` or `image/webp`; the real type is read from the bytes. JPEG, PNG and WebP only. Each reference is at most 7 MB decoded and all of them together at most 20 MB. Bad base64, an unsupported format or an oversize item is `400` (`ImageReference`, `decode_references`).
- `aspect_ratio`: `null` (the model decides, the default) or one of `1:1`, `2:3`, `3:2`, `3:4`, `4:3`, `4:5`, `5:4`, `9:16`, `16:9`, `21:9` (`IMAGE_ASPECT_RATIOS`).
- `image_size`: `1K` (default), `2K` or `4K` (`IMAGE_SIZES`).
- `model` (optional): a pin. Only the image models serve the lane: `gemini/gemini-3.1-flash-image` (default), `gemini/gemini-3-pro-image`, `gemini/gemini-3.1-flash-lite-image` and `gemini/gemini-nano-banana-3` (opt-in). For Nano Banana 3 the synchronous upstream inline transport accepts 1K/2K only; 4K is rejected before enqueue, and 8K, custom dimensions and multi-layer output are not exposed. Google Standard prices per million tokens: $1.50 input, $30 image output, $7.50 text/thinking output. Unknown output modalities are estimated at the image rate. [Provider launch](https://cloud.google.com/blog/products/ai-machine-learning/announcing-nano-banana-3) and [provider limits](https://docs.cloud.google.com/gemini/platform/models/capabilities/gemini-image-generation-limitations). Any other model is `400`.
- `workflow`, `trace_id`, `labels`, `priority` (`interactive` or `batch`): as for `POST /v1/jobs`.
- `key_tier` (optional): `auto` (default) or `paid`; `free` is `422` because images run on paid keys only. See [Key tier](#key-tier-2026-11-21).

Optional headers: `Idempotency-Key` (the same key with the same payload returns `200` and the same job; the same key with another payload is `409`) and `X-Trace-Id`. An identical in-flight request without `Idempotency-Key` is deduplicated to the same job, the existing `deep_jobs` behaviour.

Response `202`: `{job_id, status: "pending", poll_url: "/v1/jobs/{id}", poll_after_s: 5, trace_id, labels}`.

Poll `GET /v1/jobs/{id}`. A finished image job has `text: null` and carries `image_base64` (a new `DeepJobResponse` field: the image bytes, base64), `mime_type` (`image/jpeg` or `image/png`, as the model returned it), `cost_usd`, `provider`, `model`, `tokens_in`, `tokens_out`, `latency_ms` and `request_id`. The queued request keeps the prompt and references in its `image` payload (`image_job_payload` / `image_request_from_job`, `services/image_service.py`); the dispatcher's `image` branch runs it through `run_image`. `run_image` returns an `ImageOutcome`.

- **Paid keys only.** `run_image` rotates gemini keys with `tier='paid'` that hold scope `llm:image`. The key and the project both need the scope. A free key is never picked. With no such key the job is requeued like any job with no capacity.
- **Caps apply.** The spend goes through the usual reservation (`estimate_image_cost`) and is booked with `image_cost` after the call. A spent project or global cap ends the job with the normal budget message. On Nano Banana 3, the broker reserves estimated spend including headroom for extra output; the Google endpoint does not accept a caller-set `maxOutputTokens` for this model. If candidate usage is missing but an image was returned, the broker counts the preset's output tokens (1,120 at 1K; 1,680 at 2K) plus any reported thinking tokens.
- **Refusals and retries.** `ImageRejected` (HTTP 400, a prompt blocked through `promptFeedback.blockReason`, or a reply with no image) ends the job in `error` at once, with no other key and no retry. A `200` reply with no image that reports `usageMetadata` books the tokens Google counted (same prices as a returned image); the size-table fallback is not used for it, and without reported tokens it books `$0`. A bad or expired key is also HTTP 400 at Google. It is an auth failure only when the JSON body's `error.details[].reason` is `API_KEY_INVALID` (Google sends it for expired keys too); then a plain error is raised, the key is marked dead (`auth`) and the job tries the next paid key. Any other 400, including a non-JSON body or free text such as "API key expired", stays `ImageRejected`. Other failures are retried at most `IMAGE_MAX_RETRIES` (2) times (`job_queue._max_retries_for`, the same cap as video), because every finished image is billed. `ImageFailed` is the outcome when every key failed. A paid call that times out (`ImagePaidTimeout`, a plain `Exception`, not an `ImageFailed`) is never re-run and no other key is tried: the render may still be billed, so the job ends in `error` with `IMAGE_UNKNOWN` (see Unknown outcome below). Other errors, a 429, an auth failure or a timeout on a key that cannot be billed rotate to the next key and retry as before.
- **No media fence.** The generation is one synchronous Google call with no remote job id to resume. A worker that dies after Google has answered runs the call again and pays for one more image; the worker-death cap (2) bounds that. A read or write timeout is different: that job is not re-run at all.
- **Timeout.** `GEMINI_IMAGE_TIMEOUT_S` (default 180 s). A read or write timeout raises `ImageTimedOut` (a `RuntimeError`, not `TimeoutError`), so the paid key is not cooled. Its `may_still_bill` flag is set: Google may still render and charge. The usage row books $0, but the budget hold is not settled: it stays `held` until an operator resolves it (see Unknown outcome below). The key is not penalised. A connect or pool timeout means the request never left: it is an ordinary `gemini-image unreachable` error and rotates keys as before.
- **Unknown outcome.** A read or write timeout of a billable image call ends the job in `error` with `IMAGE_UNKNOWN` (`image outcome unknown: the paid call timed out and may be billed; it is not re-run and its budget hold is kept`), written by `end_unknown_image` (`services/image_unknown.py`). There is no re-run: one POST, no other key, no key penalty. The job's `image` payload (prompt, references) is removed. The in-app purge skips the job, but the nightly retention script (`infra/aibroker-retention.sh`, see deploy-ops.md) deletes finished job rows past `RETENTION_DAYS`, unknown ones included; the receipt and the hold survive, because `media_dispatch` has no foreign key to the job. Both resolutions then work from the receipt and the hold alone (`job_allows_resolution`: the receipt's model says what kind of job it was). Kept provider responses are lost with the row, so for video the accepted-submission refusal cannot be applied. The operator needs the job id and project id (from the server log warning, the audit log or the `media_dispatch` table). The usage row books $0 but does not settle the hold: the reservation stays `held`, tied to the job by a `media_dispatch` row in phase `unknown`. A held hold never expires and counts against the key, the project (daily and monthly) and the global caps until an operator resolves it. Two admin routes (`X-Admin-Key`; body `{project_id, evidence}`, `evidence` 3 to 200 characters; `409` if refused): `POST /admin/media/jobs/{job_id}/resolve-no-submission` (`resolve_unknown_without_submission`, shared with video) when Google did not bill, which releases the hold; `POST /admin/media/jobs/{job_id}/resolve-billed` (`resolve_media_billed`, `MediaBilledRequest`, `resolve_unknown_billed`) when Google billed, which settles the held estimate as spend (usage row booked on the day of resolution) and sets the job's `error_message` to `image outcome resolved: billed (evidence)` (`RESOLVED_BILLED`). Gemini gives no per-call receipt, so the operator decides from the Google invoice or usage; the job id is in the server log warning with the hold id. Free-key timeouts, connect or pool timeouts, 429, auth and other errors behave as before.
- **Errors.** `403` without `llm:image`; `422` invalid body (blank prompt, unknown `aspect_ratio` or `image_size`, more than 8 references); `400` bad reference or a pinned model that does not serve `image`. Generation failures show on the job, not at submit.

### `/v1/live` — real-time voice call (2026-11-13)

WebSocket-based real-time speech-to-speech via Gemini Live. The caller streams audio and receives
the model's voice + transcript in real time. Chain: `gemini` only. Scope `llm:live`.
An explicit `model` pin of `gpt-live-1.2` (2026-12-27) runs OpenAI GPT-Live instead; its differences
are in "OpenAI GPT-Live pin" below.

A project in a container on the same server can skip the public address: join the external Docker network
`aibroker_clients` and call `ws://aibroker-api:8000/v1/live` (all routes work there, with the same project key).

**Protocol** (one socket = one call; `X-Project-Key` header on handshake):

```
client → {"type": "start", "voice": "Kore", "system": "...", "language": "ru-RU",
          "greeting": "...", "model": null, "workflow": "call", "max_seconds": 300,
          "tools": [{"name", "description", "parameters"}]}   (tools optional)
broker → {"type": "ready", "model", "voice", "input_rate_hz": 16000,
          "output_rate_hz": 24000, "max_seconds"}
client → binary frames: audio 16 kHz mono 16-bit PCM little-endian
         {"type": "text", "text": "..."}  (optional typed turn)
         {"type": "end"}                  (hang up; closing the socket does too)
broker → binary frames: audio 24 kHz mono 16-bit PCM little-endian
         {"type": "transcript", "role": "user" | "assistant", "text": "..."}
         {"type": "interrupted"}         (caller talked over audio)
         {"type": "turn_complete"}
         {"type": "tool_call", "id", "name", "args"}   (model asks for a tool; needs a tool_result)
         {"type": "tool_cancel", "id"}                 (the pending call was cancelled, e.g. caller talked over it)
client → {"type": "tool_result", "id", "result": "..."}  (answer for a tool_call id; forwarded to Gemini as toolResponse)
broker → {"type": "done", "transcript": [...], "duration_s", "tokens_in", "tokens_out",
          "cost_usd", "request_id", "end_reason"}, then close 1000.
```

Errors: `{"type": "error", "code": ..., "detail": "..."}` then close with `4000 + HTTP status`:
- `4400` (400) — bad request
- `4401` (401) — invalid/missing `X-Project-Key`
- `4403` (403) — project lacks scope `llm:live`
- `4408` (408) — no `start` message within `LIVE_START_TIMEOUT_S`
- `4422` (422) — invalid start message body
- `4429` (429) — project cap exhausted
- `4502` (502) — every paid key failed to open a session (the error frame's `detail` is the public provider summary, see "Provider error text in client responses" above, e.g. `provider gemini: timeout, retryable`)
- `4503` (503) — no paid key carries `llm:live` on this project

**Message fields:**

- **start.** `voice` (one of 30 prebuilt voices, default `Kore`; a replicated `voice_…` id is `422`, since Live needs Paid Quota Tier 3 for replicated voices on `gemini-4-live`, see [history](history/provider-choices.md)); `system` (system prompt, max 60k chars);
  `language` (BCP-47, e.g. `ru-RU`); `greeting` (optional typed first user turn — model speaks first);
  `model` (optional pin: `gemini-4-live` is a valid pin besides the default `gemini-3.8-live`, 2026-12-06; `gpt-live-1.2` or `openai/gpt-live-1.2` pins OpenAI, 2026-12-27); `video` (optional, default `false`; `true` only with the OpenAI pin, else `422`); `workflow` (optional tag); `max_seconds` (session ceiling in seconds, default/max `LIVE_MAX_SESSION_S`=540); `key_tier` (optional: `auto` default, `paid` accepted and changes nothing since live runs on paid keys only; `free` or any unknown value is `422` and the socket closes, see [Key tier](#key-tier-2026-11-21));
  `tools` (optional, default `[]`; max 16, names unique). Each item: `name` (regex `^[A-Za-z_][A-Za-z0-9_.-]{0,63}$`), `description` (max 1000 chars), `parameters` (JSON Schema object, default `{"type":"object","properties":{}}`). Validated by the `LiveTool` model (`src/aibroker/routes/live.py`); sent to Gemini as function declarations. The caller's answer is built by `tool_response_message` (`src/aibroker/providers/gemini_live.py`). Invalid tools are `422` and the socket closes with `4422`. Without `tools` nothing changes.
- **tool_call.** `id`, `name`, `args` (the model's arguments object). Reply with one `tool_result`.
- **tool_cancel.** `id`. The model cancelled that pending call (e.g. caller talked over it); do not answer it.
- **tool_result.** `id` (from `tool_call`), `result` (string). Forwarded to Gemini as a `toolResponse` for that id. A result for an unknown or already-cancelled id is dropped silently.
- **ready.** `input_rate_hz` (16000), `output_rate_hz` (24000), `max_seconds` (effective ceiling after constraints).
- **transcript.** `role` (`user`|`assistant`), `text` (one fragment; consecutive same-role fragments are merged in the final transcript).
- **done.** `transcript` (cleaned: fragments merged, whitespace normalized, blank turns dropped); `model`, `voice`, `duration_s` (wall-clock), `tokens_in`, `tokens_out`, `cost_usd`, `key_label`, `request_id` (usage row id), `end_reason` (`caller_hung_up`, `caller_ended`, `upstream_closed`, `upstream_error`, `time_limit`, `upstream_go_away`).

**Implementation:** The broker dispatches to the `LiveTransport` protocol on `ModelSpec.transport`, with `open_live()` opening a session. The Gemini transport is `GeminiLiveTransport` (`providers/gemini_live.py`).

**Constraints:**

- **Paid keys only.** The default lane rotates Gemini keys with `tier='paid'` and scope `llm:live` (`run_live`). A free key is never picked.
- **Session ceiling.** `LIVE_MAX_SESSION_S` (default 540 s / 9 min). Google's Live socket closes with `goAway` after ~10 min; we enforce a hard wall-clock timeout at the session ceiling. Reservation covers the full ceiling.
- **Key rotation only while connecting.** Once the session is set up (`ready` sent), the caller's audio has committed to that key. An upstream failure later ends the call (booked with usage so far) instead of silently rotating to another key. If sending the greeting upstream fails, the upstream session is closed and the next paid key is tried. If sending `ready` to the caller fails (the caller hung up first), the call ends with `end_reason` `caller_hung_up`: the key is not penalised, no other key is tried, the greeting is not sent, the upstream session is closed, and the usage row is booked as an ok call with whatever usage the session reports (zero, as nothing was sent). If closing the upstream session itself fails on either of these two early exits, the close failure is only logged and does not change the outcome.
- **Costs split by modality.** Text tokens in/out are billed at the text rate; audio tokens in/out at the audio rate. See [pricing.md](pricing.md).
- **Billing covers what was sent and received.** Audio is counted from PCM bytes as well as Google's usage frames, so `tokens_in`, `tokens_out` and `cost_usd` in `done` and in usage_log can exceed what Google reported (e.g. a turn cut off by hang-up or the time limit, or trailing silence after the last frame). Per direction, booked audio is the larger of Google-reported audio tokens plus uncovered local estimate and the local estimate for the whole session; the exact rule is in [pricing.md](pricing.md). The counting is deliberately conservative; the WebSocket protocol is unchanged.
- **Connect timeout.** `LIVE_CONNECT_TIMEOUT_S` (default 15 s) per key attempt (socket open + setup).
- **Errors.** `403` without `llm:live`; `422` invalid start body or unknown voice; `400` pinned model that does not serve live; `408` start message did not arrive in time; `429` project/global cap exhausted; `503` no paid key carries `llm:live`; `502` all paid keys failed to open.

#### OpenAI GPT-Live pin (`gpt-live-1.2`, 2026-12-27)

Provider readiness has been observed in a live video session. End-to-end camera and playback
verification is pending. Source: `providers/openai_live.py`, `providers/openai_live_webrtc.py`,
`routes/live.py`, `services/live_service.py`.

- **Selection.** Only by `start.model`: `gpt-live-1.2` or `openai/gpt-live-1.2`. It is not in the default
  `live` chain (`gemini` stays first and only; `routing/chains.py` `live_pin_providers()`). A key is a
  paid `openai` key with scope `llm:live`; the project needs `llm:live` too. One key attempt: a failed
  open or session ends the call with `502` / `4502`; there is no rotation to another key and no fallback.
- **Start.** `voice` default `marin`; one of the 48 names in `VOICES` (other names `422`). `greeting` and
  `tools` are `422` (socket closes `4422`). `video: true` is accepted only with this pin.
- **Audio.** Caller sends binary frames of PCM 24 kHz mono 16-bit little-endian; the broker sends the same
  format back. `ready` carries `input_rate_hz` 24000 and `output_rate_hz` 24000 for this pin (Gemini: 16000 in).
  Broker to caller events: `transcript` and `delegation_required` (`{"type": "delegation_required", "id"}`,
  only when upstream creates a delegation for the client; answer it with `tool_result`, which the broker
  forwards upstream as a commentary append; an unknown id is dropped). This pin does not emit
  `interrupted`, `turn_complete`, `tool_call` or `tool_cancel`. A typed `{"type": "text"}` message mid-call is
  refused by the audio adapter and ends the call with `end_reason` `caller_error`.
- **Upstream session.** The broker opens `wss://api.openai.com/v1/live/sessions` with the paid key as a
  bearer token and sends `session.start` (model `gpt-live-1.2`, `audio/pcm` at 24000, client delegation,
  `store: false`). The served model must be `gpt-live-1.2`, else startup fails. The connect and startup
  share `LIVE_CONNECT_TIMEOUT_S`.
- **Video (`video: true`).** The broker, not the caller, owns a WebRTC peer to the upstream: it creates
  the upstream session by `POST https://api.openai.com/v1/live/sessions` with a `transport` of type
  `webrtc` and its own SDP, then attaches a WebSocket at `/v1/live/sessions/{id}/attach` for events. No SDP
  and no key reach the caller. The peer uses no ICE servers (`iceServers=[]`). The broker sends `ready` only
  after both the served model and WebRTC peer connection are confirmed within the startup deadline. Caller messages:
  `{"type": "video_frame", "jpeg": "<base64 JPEG>"}` and `{"type": "video_stop"}`. `ready` then carries
  `"video_input": "jpeg"`. Caps: a decoded JPEG of at most 256 KiB, at most 1280x720 pixels, at most one
  frame decoded per 0.2 s, and only the newest frame is kept. The broker trims one edge pixel from
  odd dimensions for the H.264 encoder. Invalid JPEG input and a camera stop timeout leave the voice
  stream running. On this path a caller audio message longer than 2 s ends the call with `caller_error`,
  and the audio buffer keeps only the newest one second.
- **Finish.** On hang-up, `end`, or the session ceiling (`max_seconds`, capped by `LIVE_MAX_SESSION_S`), the
  broker sends `session.close` and waits up to 15 s for the final usage (`session.closed`), then closes the
  socket. If the final usage is not confirmed, `done` has `usage_finalized: false`, `end_reason`
  `upstream_finalization_unconfirmed`, and the cost stays the conservative estimate. `done` carries
  `usage_finalized` for this pin only. A startup failure after `session.start` closes upstream and books the
  estimate, with a 15 s startup floor. If WebRTC creation may have been accepted but the sideband fails,
  the broker closes its own peer and tries only the same returned session ID for finalization, never
  creates a second session. This also applies on startup cancellation. Explicit create rejection (including
  400/401/429) or a connect/pool failure before a request is sent releases the hold; a write/read timeout
  or unconfirmed finalization retains it for reconciliation. A confirmed final receipt settles actual cost
  even when startup is cancelled. A failure before `session.start` (socket not opened) books nothing.
- **Video diagnostics.** For `video: true`, `done.media` carries the relay's `end_reason` even
  if the final billing receipt is absent, along with `audio_bytes_in`, `audio_bytes_out` and
  `video_frames_in`. These counts are at the Broker boundary: audio accepted by the upstream
  adapter or sent to the client, and JPEG messages handled by the adapter, including
  rate-limited frames. RTP delivery and Telegram playback require separate verification.
  When applicable, `media` includes `video_frames_rejected`, `video_stop_timeouts`, and
  `last_camera_issue` (`invalid_base64`, `jpeg_size`, `jpeg_dimensions`, `invalid_jpeg`,
  `camera_track_stopped`, or `video_stop_timeout`). Caller errors include `failed_command`
  (`receive`, `audio`, `text`, `tool_result`, `video_frame`, or `video_stop`).
  A best-effort `live_video_ended` audit entry retains these fields and `usage_finalized`
  against the usage ID. The matching management request detail exposes them as `live_media`.
  Media bytes, transcripts and provider error text stay out of this audit entry.
- **Cost and hold.** See [pricing.md](pricing.md) (rates, booked cost) and
  [budget-reservations.md](budget-reservations.md) (pre-call hold). The hold does not depend on
  `CONSERVATIVE_RESERVATIONS`.
- **Errors (this pin).** `400` unknown model; `422` unknown voice, or `video` without this pin; `4422`
  `greeting` or `tools` on this pin; `4503` no paid `openai` key carries `llm:live`; `4502` startup or the
  session failed upstream.

### Vision (`?capability=vision`)

Submitted through the generic async job endpoints
(`POST /v1/jobs?capability=vision`, poll `GET /v1/jobs/{id}`). Payload is one
message whose `content` is a block list —
`[{"type":"text",...},{"type":"image_url","image_url":{"url":...}}]`, i.e. an
image plus a prompt.

Chain: `gemini` → `sambanova` → `openrouter` → `deepseek` → `openai`. The regular walk
tries the free keys of the whole chain in chain order: every free Gemini key, then
sambanova free, then openrouter free. No paid key is called on the regular walk.
A job that got no answer goes back to the queue, also when the chain has no live free key
at all. No paid call is made.

Paid keys, in chain order (gemini, sambanova, openrouter, deepseek, openai), are used
only on the job queue's final retry (`paid_only`, `FREE_WALK_CAPABILITIES`,
`free_first_walk`).
Budgets, caps and the refusal of unpriced paid calls are unchanged: a spent
budget outside the final retry returns the job to the queue; only the final retry ends
as budget exhausted.

Where pictures go: every picture goes to a cloud provider. Google (Gemini) is first,
then SambaNova, then OpenRouter (which passes the picture to the host of the free Gemma
model); on the final retry also DeepSeek or OpenAI, if they have a key. The set of cloud
providers is the same as before. Video and PDF go only to Gemini.

The response fields `vision_type` and `vision_format` stay, but they are deprecated
and always `null` since 2026-12-23, when the self-hosted vision model was removed.

#### Inline video and PDF (2026-11-21)

The vision lane also takes video and PDF attachments, inline only: base64 `data:` URLs in `messages[].content`. A remote URL is `400`.

- video: `{"type":"video_url","video_url":{"url":"data:video/mp4;base64,..."}}`, MIME `video/mp4`, `video/webm` or `video/quicktime`. A `file` block that carries a video data URL works too.
- PDF: `{"type":"file","file":{"file_data":"data:application/pdf;base64,...","filename":"x.pdf"}}` (OpenAI's file block shape).

Limits: each attachment is at most 20 MB decoded, and all video and PDF bytes of one request together are at most 20 MB (`MAX_MEDIA_BYTES` in `services/vision_payload.py`). The bytes must match the declared container (MP4/MOV `ftyp`, WebM EBML, PDF `%PDF-`), otherwise `400`. nginx caps the `/v1/jobs` body at 28 MB, so inline video or PDF must fit in that body after base64.

Gate (`routes/proxy.py` `_require_image_access`): any `video_url` block, or a `file` block with video, needs `llm:vision` (`403` without it) and `capability=vision` (`400` otherwise). Validation is `inline_media_problem` (`services/vision_payload.py`, `400`). A pinned `model` must read the media (`_validate_media_pin`, `400` "does not read inline ..."). `inline_image_problem` now hints "send video as a video_url block" or "send a PDF as a file block" when an `image_url` block actually holds a video or PDF.

Routing (`services/llm_service.run_chat`): when a request carries video or PDF, the walk keeps only the models whose `ModelSpec.media_inputs` cover those kinds (`reads_media`, `providers/registry.py`). Today that is the gemini vision models only: gemini-3.5-flash-lite, gemini-3.5-flash and gemini-3.1-flash-lite (`GEMINI_MEDIA_INPUTS`). The other chain providers (sambanova, openrouter, deepseek and openai) are skipped. Free gemini keys go first; the paid gemini key is taken only on the final retry (see Chain above). Image-only vision requests are unchanged and start at `gemini`. `GET /v1/models` shows the gemini vision models with `"modalities": ["text","image","video","pdf"]`.

Gemini adapter: `gemini_media_messages` (`providers/media_inputs.py`) rewrites `video_url` blocks into litellm `file` blocks inside `_GeminiAdapter.prepare` (`providers/adapters.py`). It works on a copy and never mutates the stored request. The leaf helpers in that module are `data_url_of`, `declared_mime`, `block_kind`, `media_kinds` and `media_chars`; `media_chars` is the token proxy that `estimate_prompt_tokens` uses (about 1000 tokens per MB of video, 4000 per MB of PDF, at least 1000). The constants are `VIDEO_MIMES`, `PDF_MIME`, `GEMINI_MEDIA_INPUTS` and `MEDIA_BLOCK_TYPES`.

Live-verified 2026-11-21 with the paid gemini key through litellm 1.103.2 on gemini-3.5-flash-lite: an mp4 sent as a `video_url` block (converted to `file`), an mp4 sent as an `image_url` block, and a PDF sent as a `file` block were all answered correctly.

### `/v1/transcribe` (audio → text)

Multipart upload, field name `file` (≤25 MB — Whisper's limit). Optional
`?workflow=` query tag and `?key_tier=auto|paid|free` (see [Key tier](#key-tier-2026-11-21)). Chain (2026-10-04): `gemini` (`gemini-3.5-transcribe`)
→ `groq` whisper-large-v3-turbo (free fallback) → `openai` whisper-1. Returns
`{text, provider, model, cost_usd, latency_ms, key_label, request_id}`.

**Why gemini leads (2026-10-04 bake-off, 15 real voice notes).** gemini
1-3.4 s, 15/15 ok, the most faithful and verbatim transcript; groq 0.2-0.7 s
but it normalizes surzhyk / Ukrainian speech into literary Ukrainian and made
meaning errors; the self-hosted whisper that used to sit in the chain was
16-84 s with the worst quality and one 180 s timeout, and was retired
entirely (no `local` transcription provider, no self-hosted ASR service, no
proofreading pass). **Privacy:** on the gemini free tier Google may use the
audio to improve its products; the paid tier ($0.005/min) does not.

### `X-Request-Id` — grouping every attempt of one request (2026-10-03)

Every response carries `X-Request-Id`. Each provider attempt of the request (every key
tried, every fallback hop, every dispatcher retry of a queued job) is written to
`usage_log` with that id in `usage_log.request_id` (migration 015), so a fallback trail
(`groq 429 → gemini ok`) groups with one `WHERE request_id = …`. Sync endpoints get a fresh
32-hex id (a sane client-supplied `X-Request-Id` of 8-64 `[A-Za-z0-9._-]` characters is
honoured instead). Queued jobs use `job-<job_id>` — returned on submit AND on every poll —
and it is shared by all retries of the job. The body field `request_id` below is a
different thing: the `usage_log.id` of the winning attempt's row (unchanged).

### `request_id` (body) — correlating a call across both sides

A completed chat `DeepJobResponse` and `EmbedResponse`/`TranscribeResponse`
all carry `request_id` — the `usage_log.id` for that exact call. Log it on
your side; if a call misbehaves, quote it back to us and we can
look the row up directly (`/dashboard/projects/{id}` — the "Recent 50 calls"
table's leading `req id` column, sortable, also usable as a search target)
instead of grepping timestamps against provider/model/workflow.

### Scopes a project must hold

| Endpoint | Required scope |
|---|---|
| `/v1/jobs?capability=chat:*` | `llm:chat` |
| `/v1/jobs` or `/v1/deep` with any `image_url` block, any capability | `llm:vision` in addition to the capability scope (403 otherwise) |
| `/v1/jobs?capability=vision` | `llm:vision` |
| `/v1/jobs?capability=<cap>` | scope per capability (`chat:*`→`llm:chat`, `vision`→`llm:vision`, `chat:deep`→`llm:deep`) |
| `/v1/deep` | `llm:deep` (+ `llm:vision` when a message has `image_url` blocks) |
| `/v1/embed` | `llm:embed` |
| `/v1/transcribe` | `llm:audio` |
| `/v1/decisions` | `llm:decision` |
| `/v1/speech` | `llm:speech` |
| `/v1/speech/stream` | `llm:speech` |
| `/v1/live` | `llm:live` |
| `/v1/video/jobs` | `llm:video` |
| `/v1/images/jobs` | `llm:image` |
| `/v1/usage` | none (any project key) |

## Admin (X-Admin-Key required)

| Method | Path | Description |
|---|---|---|
| `POST` | `/admin/projects` | Create project — returns one-time `project_key` |
| `GET` | `/admin/projects` | List all projects |
| `POST` | `/admin/keys` | Create OR upsert an API key (encrypted at rest) |
| `GET` | `/admin/keys?provider=…` | List keys, optional provider filter |
| `POST` | `/admin/keys/{id}/disable` | Soft-disable |
| `DELETE` | `/admin/keys/{id}` | Hard delete |
| `GET` | `/admin/media/jobs/{job_id}/reconcile?project_id=<id>` | State of a video job: `{job_id, project_id, status, reason, expected_claim}`; `404` if the project has no such video job |
| `POST` | `/admin/media/jobs/{job_id}/reconcile` | Body `{project_id, expected_claim}`: one manual, GET-only run of a job waiting in `reconciliation_required`; `409` otherwise. See [media-receipts-plan.md](media-receipts-plan.md) |
| `POST` | `/admin/media/jobs/{job_id}/resolve-no-submission` | Body `{project_id, evidence}` (3-200 characters): close an image or video job with an unknown outcome and no provider receipt, releasing its budget hold. Returns `409` on refusal |
| `POST` | `/admin/media/jobs/{job_id}/resolve-billed` | Body `{project_id, evidence}` (3-200 characters). Settle the held estimate for an unknown image job confirmed billed. Returns `409` on refusal |

`POST /admin/projects` and `POST /admin/keys` answer 422 and store nothing when a scope is not in the known list (`dashboard_scopes._PROJECT_SCOPES` for projects, `_KNOWN_SCOPES` for keys), or when `daily_cost_cap_usd` / `monthly_cost_cap_usd` is NaN, infinite or negative. `0`, omitted and `null` stay valid. An empty scope list is still accepted. Existing projects and keys are not changed. The check is `_reject_bad_grant` in `routes/admin.py`.

## `model` vs `model_served` (2026-09-13)

Every response that names a model carries two fields:

| field | what it is |
|---|---|
| `model` | the **routing** name the broker asked for — `deepseek/deepseek-flash`. Prices the call, keys the dashboard's by-model aggregates, stable. |
| `model_served` | the **exact** model that answered, when that says more: `DeepSeek-V4.1-Flash` behind the DeepSeek family alias. `null` when the routing name is already the exact model id (most cloud models), so a client reading only `model` sees no change. |

Present on `GET /v1/jobs/{id}` / `GET /v1/deep/{id}` (done jobs), `POST
/v1/embed` and `POST /v1/transcribe`. Derived by
`providers/model_identity.py:served_model` and stored per call in
`usage_log.model_served` (migration 011) — see `docs/providers.md` for why an
alias is not always the model that ran. The dashboard's "Recent 50 calls"
shows `model_served` when present, with the routing name in the cell tooltip.

## `GET /v1/usage` — what this project spent (2026-11-13)

For all projects, retained jobs and separate subscription counts see
[owner usage](dashboard.md#owner-usage). The owner endpoint requires dashboard
authorization. This project endpoint never grants cross-project access.

Returns the broker's own spend numbers for the calling project, so a client can show them
instead of re-counting. It reads the same `usage_log` rows the cost guard sums for the
project's daily and monthly caps (`services/project_usage.py`, route `usage_endpoint` in
`routes/proxy.py`).

```
GET /v1/usage?from=2026-11-01&to=2026-11-14
X-Project-Key: <project key>
```

- Any project key works; no extra scope is required.
- `from` and `to` are UTC dates. `to` is exclusive. Omitted, the range is the current UTC
  month up to and including today (`from` = the 1st, `to` = tomorrow).
- The range may span at most 366 days. `to <= from`, or a range longer than 366 days,
  returns `422`.
- Flat-rate subscription agent runs are not in `usage_log` and are not counted here.

Response:

```json
{
  "from": "2026-11-01",
  "to": "2026-11-14",
  "currency": "USD",
  "total": {"calls": 412, "cost_usd": 3.817254, "tokens_in": 1834200, "tokens_out": 96150, "cache_read_tokens": 1020000, "cache_hit_ratio": 0.556},
  "by_capability": [
    {"capability": "chat:deep", "calls": 37, "cost_usd": 2.91, "tokens_in": 1200000, "tokens_out": 40100, "cache_read_tokens": 900000, "cache_hit_ratio": 0.75},
    {"capability": "chat:fast", "calls": 375, "cost_usd": 0.907254, "tokens_in": 634200, "tokens_out": 56050, "cache_read_tokens": 120000, "cache_hit_ratio": 0.1892}
  ],
  "by_day": [
    {"day": "2026-11-12", "calls": 200, "cost_usd": 2.0, "tokens_in": 900000, "tokens_out": 50000, "cache_read_tokens": 500000, "cache_hit_ratio": 0.5556},
    {"day": "2026-11-13", "calls": 212, "cost_usd": 1.817254, "tokens_in": 934200, "tokens_out": 46150, "cache_read_tokens": 520000, "cache_hit_ratio": 0.5566}
  ],
  "by_workflow": [
    {"workflow": "sim-reply", "calls": 300, "cost_usd": 3.0, "tokens_in": 1000000, "tokens_out": 60000, "cache_read_tokens": 900000, "cache_hit_ratio": 0.9},
    {"workflow": "other", "calls": 112, "cost_usd": 0.817254, "tokens_in": 834200, "tokens_out": 36150, "cache_read_tokens": 120000, "cache_hit_ratio": 0.1438}
  ],
  "limits": {"daily_cap_usd": 5.0, "monthly_cap_usd": 60.0, "today_usd": 1.817254, "month_usd": 3.817254}
}
```

- `total`, `by_capability`, `by_day` and `by_workflow` share one shape: `calls`, `cost_usd`,
  `tokens_in`, `tokens_out`, `cache_read_tokens`, `cache_hit_ratio`, summed over the range.
  `by_capability` and `by_workflow` are sorted most expensive first; `by_day` is in date order
  and lists only days with calls.
- `cache_read_tokens` is the prompt-cache subset of `tokens_in`. `cache_hit_ratio` is
  `cache_read_tokens / tokens_in`, rounded to 4 decimals, and `null` when `tokens_in` is 0.
- `by_workflow` groups by the request's `workflow` (key `workflow`); calls without one are
  listed under `"other"`.
- `limits` holds the project's caps (`null` when a cap is not set) and the spend for today and
  for the current UTC month. These two figures are independent of `from` / `to`.
- `currency` is always `"USD"`. Costs are rounded to 6 decimal places.

Implementation: `services/project_usage.py` builds the response in `project_usage`, which returns a `ProjectUsage` dataclass; each total, capability and day is a `Bucket` holding calls, cost and tokens. `default_range` produces the current UTC month up to and including today, and `check_range` requires `to` to be after `from` and at most `MAX_DAYS` (366) days apart, otherwise the request gets a 422.

## Pinning a model (exact, 2026-10-03)

`model` in the body of `POST /v1/jobs` (`/v1/deep`, `/v1/embed`, `/v1/decisions`, `/v1/speech`, `/v1/video/jobs`)
pins **exactly that model**. Valid values are the ids and names listed by
`GET /v1/models` (below): a routing id (`"gemini/gemini-3.5-flash-lite"`) or a bare
canonical name (`"gpt-oss-120b"`, which several providers serve).

| `model` | effect |
|---|---|
| absent | normal walk: the chain's providers in policy order, each with its default model and rotation |
| `gemini/gemini-3.5-flash-lite` | exactly that model on its provider; never another provider, never rotated |
| `gpt-oss-120b` (served by cerebras, groq, cloudflare) | exactly that model on each provider that serves it, in a **fixed order**: free-tier keys of every provider first (providers by `ProviderSpec.rank`), then paid keys. No shuffling — the same request walks the same way every time |
| not in the catalog | **`400`** with close-match suggestions, before anything is queued |
| in the catalog but not a model for that capability, or no provider of the capability's pin chain serves it (see the next section) | **`400`** (`does not serve …` / `not served by any provider of the … chain`) |

Pin-only models are never in the default walk and are served only when pinned. They are listed in [providers.md](providers.md) (Gemini pinned text models, and "Catalog refresh 2026-11-21") and priced in [pricing.md](pricing.md). Examples: `gemini/gemini-4-neon`, `gemini/gemini-3.8-flash`, `anthropic/claude-sonnet-5-5`, `openai/gpt-6.2-sol`, `openrouter/moonshotai/kimi-k3.1-pro`, `cohere/command-a-plus-05-2026`, `cloudflare/@cf/zai-org/glm-5.3`.

**Pin chain for chat-family lanes (2026-11-21).** For a chat-family lane (`chat:fast`, `chat:smart`, `chat:sales`, `chat:code`, `chat:edit`, `chat:deep`, `chat:batch`, `structured`, `prefilter`, `translate`) a pinned `model` may be served by **any** provider that registers a chat-family model, not only by the lane's own chain. The order is the lane's own chain first, then the providers of the other chat lanes, then providers that sit in no chat walk (mistral, cohere). Unpinned fallback walks are unchanged. So `POST /v1/jobs?capability=structured` with `"model": "openrouter/moonshotai/kimi-k3.1-pro"` works although openrouter is not in the structured walk. A JSON request still filters out JSON-incapable providers (zai). The chain is `pin_chain_for(capability)` in `routing/chains.py`; `chain_for` is the unpinned walk.

Chat lanes are interchangeable for pinning (a model wired for `prefilter` may be pinned
on `chat:fast`); an embedding model cannot be pinned on chat. The project still needs the
capability's scope and a key of that provider — pinning grants nothing. The final-retry
paid escalation keeps the pin and walks the paid pass only. A job queued before a registry
change whose pin is no longer in the catalog ends `status=error` with the suggestions (no
retries).

Before this (2026-09-26) a qualified `provider/model` merely restricted the walk to that
provider and an unqualified name was applied to whatever provider the chain reached;
unknown names were forwarded and failed at the provider. History: `docs/routing.md`.

The model actually used comes back in `model` (what was asked for) and, when it says more,
in `model_served`.

### `GET /v1/models` — what can be pinned

Any authenticated project key (no scope needed). Built from the provider registry, so a
new registry entry shows up here with no other change. The `opencode-sub/<name>` models come from the OpenCode subscription's own list while its runs are on ([opencode-login.md](opencode-login.md#models)).

```json
{"object": "list", "data": [
  {"id": "cerebras/gpt-oss-120b", "object": "model", "owned_by": "cerebras",
   "name": "gpt-oss-120b", "intelligence_index": 11.6,
   "capabilities": ["chat:code", "chat:fast", "chat:smart", "structured"],
   "supports_tools": false, "modalities": ["text"],
   "job_request": {"max_tokens": {"default": 1024, "accepted": {"minimum": 1,
     "maximum": 16384}, "forwarded": true}, "temperature": {"default": 0.7,
     "accepted": {"minimum": 0.0, "maximum": 2.0}, "forwarded": true},
     "message_roles": null, "message_content": null, "tools": false,
     "tool_history": null, "stream": null, "response_format_types": null,
     "json_schema_refs": null, "max_prompt_chars": null},
   "also_served_by": ["groq/openai/gpt-oss-120b", "cloudflare/@cf/openai/gpt-oss-120b"],
   "price": {"kind": "litellm", "input_usd_per_mtok": 0.35, "output_usd_per_mtok": 0.75}}
]}
```

`price.kind`: `litellm` (litellm's map), `override` (our list price), `per_minute`
(`usd_per_minute`), `free`, `subscription`, or `unknown` (not priced anywhere —
a bug the registry test catches). A subscription price has
`input_usd_per_mtok: 0`, `output_usd_per_mtok: 0`, and
`subscription_fee_excluded: true`: token usage has no variable API charge, while
the subscription fee is outside this price. An unknown price has no invented zero.
Entries are ordered the way a bare name resolves (free providers by rank,
paid last). Free-tier keys bill $0 whatever the nominal price shows.

`intelligence_index` is the Artificial Analysis Intelligence Index (v4.3) as a float, or `null`.
It is looked up by the model's exact canonical name (`providers.catalog.canonical_name`: last
path segment, lower-cased, version included) in the static table in `providers/model_scores.py`.
That table is a snapshot captured 2026-10-03 from Orchestra's `aa_snapshot_2026-10-03.yaml`, plus rows added 2026-11-21 from the live leaderboard: `claude-fable-5-2` 65, `gpt-6.2-astra` 62, `gemini-4-neon` 61, `gemini-4-carbon` 60, `gpt-6.2-sol` 57, `gemini-4-hydrogen` 54, `gpt-6.1-terra` 51, `gemini-4-argon` 50, `kimi-k3.1-pro` 46, `glm-5.3` 32, `minimax-m3.1-flash` 29, `glm-5.3-flash` 28, `deepseek-v4-pro` 23 and `qwen3.8-27b` 20. `gemini-3.8-flash` has no AA row, so it is `null`. The rows are the same in the `/v1/models` `intelligence_index` field; the attribution above applies.
There is no fuzzy or nearest-version matching: a model missing from the table is `null`, not a
guess. Wherever a score is shown, the attribution `Benchmarks: Artificial Analysis` goes with it.

Subscription rows also carry two informational fields: `tested` (bool) and `evidence`
(object mapping a capability to a job id or a short note, or `null`). `tested: true` means
a live test proved that route; it never decides selection, which is still `available`.
Non-subscription rows have neither field. `offered` (`true`, `false` or `null` for unknown) says
whether a signed-in account lists the model now. Use it only to leave a model out of a new choice: it
changes neither `available` nor whether a request is accepted. See [subscription-models.md](subscription-models.md#what-a-chooser-sees).

`modalities` lists input types accepted on this route's configured Broker lanes:
`["text", "image"]` for a vision lane, `["audio"]` for transcription and live (`["audio", "video"]` for the OpenAI GPT-Live pin, 2026-12-27), and
`["text"]` for chat, embedding and speech, `["text", "image"]` for video, and `["text", "image"]` for image jobs (their output is `output_modalities: ["image"]`). The gemini vision models list `["text", "image", "video", "pdf"]`. It is `null` when the lane does not define
one of these inputs. For API models, `supports_tools` is `true` only when native
tools are enabled for the provider in Broker and the installed LiteLLM model
map confirms function calling. It is `false` when Broker's adapter rejects tools, and `null`
when the enabled model's support is unknown. Subscription routes report
`supports_tools: false` unless the caller's project is in the Claude tools canary
(project 12) and the exact pin has a live tool-callback attestation (today only
`claude-sub/claude-sonnet-5-5`); the rows of `GET /v1/models` are built per caller
project (`catalog.listing(ctx.project.id)`). Codex subscription rows keep the global
verified list. Only exact
Codex or Claude IDs separately verified for input vision (claude-sub since 2026-10-28) list image input on the
`vision` lane, limited to embedded data URLs. The input-vision verified list
defaults to empty. Any `image_url` block on `/v1/jobs` or `/v1/deep` requires `llm:vision`, not only
for `vision`; `llm:agent` and the capability's usual scope are also required for subscription pins.
These fields summarize the model across its configured lanes; tools still require
a chat capability and cannot be combined with `response_format`.
`output_modalities` lists what the route returns: `["text", "image"]` only for a Codex
subscription model whose image generation was verified live
(`AGENT_SUBSCRIPTION_IMAGE_OUTPUT_VERIFIED_MODELS`; the image comes back as a PNG in the poll's
`files`, from a job without client tools), `["text"]` for chat, subscription and transcription
routes, `["audio"]` for speech and live routes, `["video"]` for video, `null` otherwise.

`POST /v1/jobs` request field `key_tier` (`auto` default, `paid` or `free`): which tier of provider keys serves the request, see [Key tier](#key-tier-2026-11-21).

**Public Stepan text jobs** (2026-12-31). Reserve `stepan-public` for the site's server-side key.
Set only `stepan.public` in project scopes, daily cost cap 0 and monthly cost cap unset or 0.
Enable agent policy with `account_only=false`, models `["gpt-6.1-sol"]`, accounts `["owner"]`.
The key remains unusable if this combination is incomplete. Keep it off the public client.

The only submit operation is `POST /v1/jobs?capability=chat:fast`. Send exactly `workflow="stepan.public"`,
`model="codex-sub/gpt-6.1-sol"`, `key_tier="subscription"`, `strict_provider=true`, `no_shell=true`
and `messages`. Each message has only `role` and nonempty text `content`. Start with a system message,
then send user or assistant messages, ending with a user message. Omit trace and idempotency headers.
Use `GET /v1/jobs/{job_id}` with optional `wait` to retrieve that project's public text result.
Direct agent runs, tools, attachments, sessions, other routes and paid fallback are unavailable.
Codex runs in an ephemeral, read-only workspace with web, apps, MCP and memory disabled.
Its effective CWD is `/opt/aibroker-public-text`, an empty root-owned directory with mode 0555
in the worker image, outside the denied workspace parent. The private run directory still holds
HOME and temporary files. Both the sandbox probe and the session use the read-only permission
profile; denials for the workspace parent, sibling runs and CODEX_HOME remain in place. This
avoids Codex 0.171.0 failing local-environment initialization when CWD has a denied ancestor.
On a terminal agent event the broker removes the input prompt from the job request. Results and
technical records follow normal job cleanup (`JOB_RETENTION_DAYS`, default 7 days).

`POST /v1/jobs` request field `no_shell` (boolean, default `false`): for a `codex-sub` model
without `tools`, the Codex CLI runs with every command tool disabled (shell, unified exec, code
mode, browser, computer use, apps), so the model cannot write a file
through a shell. `400 unsupported_for_subscription_model: no_shell` on a `claude-sub` model, on a
model that is not a subscription route, and (`... no_shell with tools`) together with `tools`. It
enters the Idempotency-Key payload hash only when `true`, so the hashes of requests without it do
not change. What such a run still has is the role `TEXT` in [tool profiles](agent-runs.md#tool-profiles).
Recheck the feature names in `codex_cli.FEATURES` after every Codex CLI upgrade. Use it for image jobs: a model that skips the built-in image generation and draws
with a script otherwise leaves a file it wrote itself. A `no_shell` subscription job is never moved by quota failover to Claude.

`POST /v1/jobs` request field `strict_provider` (boolean, default `false`): for a subscription model
only. `true` pins the job to its provider: it is never moved by [quota failover](agent-runs.md#quota-failover).
`400 unsupported_for_api_model: strict_provider` with an API model. Runs created through `/v1/agent/runs`
are never moved either, so the field has no effect there.

**Known limitation (Codex CLI 0.167.1, since 2026-11-12): `no_shell` also disables image
generation.** 0.167.1 runs the image tool through code mode, which `no_shell` turns off: the model
still lists `image_gen.imagegen` but cannot call it, so no image is made and `files` is empty
(canary jobs 613072 and 613088; the same prompt without `no_shell`, job 613075, returned a PNG).
On 0.162.1 images worked with `no_shell`. For an image, send the job without `no_shell`.

`files[]` of a finished subscription job holds: files the run reported as changed (inside the
workspace only: an absolute path inside the workspace is listed relative, one outside it is not
listed at all), the PNGs Codex generated, and every PNG/JPEG/WebP the run wrote under `out/`
itself (`collect_out_images`: sha256, width, height and content like a generated image, never twice
for the same bytes or path). A rejected file is listed with `skipped` and no content:
`unsafe_path` (a symlink, a hardlinked or non-regular file; for a generated PNG also a link in the workspace or `out/`, or a platform without the pinned-directory open, e.g. Windows), `empty`, `too_large`, `not_an_image`,
`total_budget` (all images of one job together are capped by `AGENT_IMAGES_TOTAL_BYTES`, 24 MiB).
The catalog builds the fields with `input_modalities()`, `output_modalities()` and `supports_tools()`. The image flag comes from `subscription_image_output_verified()`, which fails closed (`False`) on an invalid setting without touching the catalog or routing; it lists only verified `codex-sub` models.
`job_request` describes the Broker's validation of `POST /v1/jobs` for each
model. It is `null` for routes served by other endpoints, such as embedding or
multipart transcription. `accepted.const` means the field may be omitted (the
shown default is inserted), or sent with exactly that value. `forwarded: false`
means the backend does not apply the field. A `null` feature means Broker makes
no model-specific support claim; it does not mean the feature works. The range
for ordinary API jobs is Broker's input range, not a guarantee that every
upstream model accepts its extremes.
The catalog builds this field through `job_request_contract`. Subscription
submission uses `subscription_request_problem` and
`subscription_prompt_problem` to enforce the stated acceptance rules before
enqueue.
For subscription jobs, `max_prompt_chars` is `null`: Broker no longer applies
the former 200,000-character limit. `max_prompt_bytes` is 3,000,000 UTF-8
bytes for the assembled message prompt, including the serialized transcript
and response format. Invalid Unicode is rejected before enqueue. The API proxy
separately caps `/v1/jobs` requests at 28 MiB, including JSON escaping and
attachments. Codex and Claude CLI runners can append attachment filenames
after Broker checks this prompt size. Neither limit claims that a provider
accepts the input within its context window. No paid fallback is enabled by
this change.
For subscription pins, `supports_tools` reports an exact-model callback
attestation. `job_request.tools` and `job_request.tool_history` report whether
Broker currently accepts those fields for this caller: the provider tools
switch must be on and the pin must be verified or enabled for the existing
project-12 tools route. Thus an authorized project-12 pin can show
`supports_tools: false` and `job_request.tools: true` until a real job proves
its callback. Acceptance is not a promise of upstream success; failed jobs
return their terminal error through `GET /v1/jobs/{job_id}`. The POST route
still enforces its project, account, model and tools policy independently.

### Cache affinity (2026-10-03)

For **every** capability a request family — `(project, workflow, capability, pinned model)` —
is pinned to the `(provider, model, key)` that last served it, for `AFFINITY_TTL_S`
(default 2 h; Redis-shared, fail-open). The next request of the family tries that exact key
first, so the provider-side prompt cache stays warm, and moves on only when it is cooling,
capped or errored; the walk then re-pins to whatever succeeded. A paid pinned provider is
never promoted ahead of a free chain head (free-first stays policy), and the affine leg
never spends a paid key where the walk heads with a free provider. Callers need to do
nothing; send a stable `workflow` to get a stable family. A stable `prompt_cache_key`
derived from the family is sent to providers that document one (OpenAI, Mistral, Cerebras:
`prompt_cache_key`; OpenRouter: `session_id`).

Since 2026-11-22 the family also includes the prompt prefix: `(project, workflow, capability, pinned model, prefix)`, where `prefix` is `prefix_fingerprint` of the system messages and the first 4096 characters of the history before the last message. Requests with different system prompts (for example several personas of one workflow) keep separate pins and separate `prompt_cache_key` values. Details in [routing.md](routing.md).

## Prompt caching tips (2026-11-22)

The broker never prepends anything to the prompt, so the cache is decided by how the client builds each request. For the same conversation, keep the start of the prompt byte-identical:

1. Send a stable `workflow` and one prompt family per persona. The route pin and the provider `prompt_cache_key` both follow the prompt prefix, so parallel personas with different system prompts each keep their own warm key (see [routing.md](routing.md), 2026-11-22).
2. Gemini FREE keys have small per-model daily quotas. A pin on one breaks at 429 and the walk re-pins. Send `key_tier: "paid"` to keep a request family on the single paid key.
3. What does and does not break prompt caching:
   - Does not break it (broker side): the json_schema downgrade hint is appended to the END of the last user message, so the prefix stays intact. `workflow`, `labels`, `trace_id`, `priority`, `key_tier` and `Idempotency-Key` never reach the provider. `response_format` and `max_tokens` go to generation config, not the cached prefix. On Gemini, `temperature` is dropped for gemini-3.x. Anthropic cache breakpoints are placed by the broker (`providers/prompt_cache.py`); anthropic and deepseek are cache-sticky per key.
   - Breaks it (caller side): anything that changes per request inside the system prompt or the early history (timestamps, random ids, re-ordered memory blocks); changing the model; sending `tools` in a different order or with different definitions (tools are part of the cached prefix on Anthropic and OpenAI); on Gemini, prompts shorter than the implicit-cache minimum (about 1024 tokens for Flash, 4096 for Pro; check Google's current minimum).

## Key tier (2026-11-21)

Successful `POST /v1/embed` responses and completed `GET /v1/jobs/{id}` results
expose `key_tier` for the provider key that actually answered. Values are
`free`, `trial` or `paid`. Subscription runs, missing historical evidence and
non-successful jobs return null. The tier can differ from a request preference
after retries. It identifies the key class only. A paid key does not prove a debit,
and `cost_usd` may be a price estimate. Keep unknown tiers separate in usage reports.

`key_tier` lets the caller choose which tier of provider keys serves a request. It is an optional
field, default `"auto"`.

| `key_tier` | Behaviour |
|---|---|
| `auto` (default) | Today's walk: free-tier keys first, paid keys after. The job queue's final retry walks paid keys only. |
| `paid` | Paid-tier keys only, from the first attempt; no free-key attempts. For latency-sensitive replies: measured Gemini 3.5/3.6-flash at 20-50 s on free keys against 2-3 s on the paid key. |
| `free` | Free keys only: tier `free` or `trial` (both cost nothing; `trial` covers the NVIDIA trial key). Keys of tier `paid` are never used, not even on the final retry. |

**Where it is accepted**

- JSON body of `POST /v1/jobs`, for every capability (`chat:*`, `structured`, `vision`, `prefilter`, `translate`, `chat:deep`).
- Query parameter `?key_tier=` on `POST /v1/transcribe`, `POST /v1/transcribe/jobs` and `POST /v1/transcribe/keyed-jobs`. These routes are multipart; the audio stays in the body.
- JSON body of `POST /v1/speech`, `POST /v1/speech/jobs`, `POST /v1/images/jobs` and `POST /v1/video/jobs`, and the `start` message of the `/v1/live` WebSocket.

Subscription models (`claude-sub/...`, `codex-sub/...`) run on their own accounts and ignore the field.

**`no_paid`** (JSON body of `POST /v1/jobs`, default `false`) promises that nothing billed answers the job:

- Subscription steps of the lane or route queue run as usual. An explicit `key_tier` skips them, so `key_tier: "free"` is not a replacement.
- After them only keys of tier `free` serve the job, on the final retry too. A `trial` key is not used: its calls may be booked with a cost. Paid providers and models that debit a balance on a free key (`bills_on_free_key`, OpenRouter) are skipped; a queue step skipped this way is `skipped:tier` in `route.steps`.
- The flag is stored in the request, so it still holds when a failed subscription returns the job to the API walk. It is part of the payload hash only when `true`.
- With no free key able to answer, the job ends with an error.
- With `key_tier: "paid"` it is `422`. With a pinned subscription model it is `400` (`unsupported_for_subscription_model: no_paid`).

`GET /v1/queues/{name}/readiness?no_paid=true` returns `"no_paid": true`. A Broker without this rule ignores the unknown field, so check the readiness reply before relying on it.

**Subscriptions only.** `key_tier: "subscription"` (JSON body of `POST /v1/jobs` only) promises that no API key, free or paid, ever gets the
payload: only `claude-sub/...` and `codex-sub/...` models may serve the job. Use it for private data. `no_paid` is
weaker: it still allows free providers.

| Field | Meaning |
|---|---|
| `key_tier: "subscription"` | Only the subscription steps of the route queue run, or without a queue the project's `SUBSCRIPTION_PRIMARY` models of the lane. API steps are skipped wherever they stand. A pinned subscription `model` is accepted too. |
| `subscription_models` | Optional, 1 to 16 exact catalog ids, for example `["claude-sub/claude-sonnet-5-5", "codex-sub/gpt-6.1-sol"]`. No other model runs. A `follow_latest` step whose own model is listed runs that exact model; a newer one runs only when it is listed itself. A quota failover of a pinned model stays inside the list. |

- The Broker enforces it at every claim, from the queue version active at that moment: first run, retry, the final
  retry, a reclaim after a restart, and the return of a failed or timed-out subscription. A queue changed to free or
  paid models after submit therefore ends the job; it never moves the payload.
- While an allowed, untried model is only busy or out of quota, the job waits with the normal retry backoff, within the
  queue deadline. A queue with a deadline of 60 s or less does not wait. When nothing is left, the job ends with
  `status: "error"`, `error_code: "subscription_only_unavailable"` and the reason in `error`. When the reason is only the
  spent quota of all its subscriptions, `error_code` is `quota_exhausted` with `retry_at`.
- Both fields are stored with the job and are part of the payload hash. `max_tokens` is accepted but not stored,
  because subscriptions ignore it.
- The result names what ran: `provider`, `model` (the exact id the Broker started) and `route.chosen`. `model_served`
  is set only when the CLI reported the answering model, otherwise it is `null`; `evidence` holds weaker observations.

Refusals, all before a job exists:

| Status | When |
|---|---|
| `422` | Unknown `key_tier`; `subscription_models` empty, without this tier, or with an id that is not in the subscription catalog; an API `model`; a `model` outside the list; any unknown body field together with this tier (a misspelled restriction is not ignored). |
| `400` | The request cannot run on a subscription CLI (client tools without a pinned subscription model, tool history, prompt too long, images without a vision model), or the queue is `agent.office.nightly` or `video.recognize`. |
| `403` | The project lacks `llm:agent` or may not use agent runs. |
| `409` | `error.type: "subscription_only_unavailable"`: the active queue or lane has no allowed subscription step, or none is configured for the project. |

**Detecting support.** A Broker without this tier answers the submit itself with `422`, because it does not know the
`key_tier` value. It stores and sends nothing, so a client that sets the field fails closed without a separate check:
never retry such a refusal without the field. To check without sending data, call
`GET /v1/queues/{name}/readiness?key_tier=subscription&subscription_models=<id>&subscription_models=<id>`. A Broker
with the rule returns `"key_tier": "subscription"`, and `ready` covers only the allowed subscription steps; an older
one returns no such field. Readiness can change before the submit, the submit rule cannot.

**Speech, image, video and live** run on paid keys only. `auto` and `paid` are accepted and change nothing. `free` is rejected with `422`.

**Errors**

- An unknown value is `422` (JSON body and query alike).
- `free` on `/v1/speech*`, `/v1/images/jobs`, `/v1/video/jobs` or the `/v1/live` start message is `422` (on live the socket then closes with `4422`):
  `key_tier 'free' is not available for <lane>: only paid keys serve it`.
- `free` or `paid` with no key of that tier able to serve: the job keeps retrying as usual and finally
  errors with `no provider available for <capability> with a free key (key_tier=free)` (or `with a paid key (key_tier=paid)`).

**Idempotency.** `key_tier` is part of the stored request and of the payload hash only when it is not
`auto`, so the hashes of existing clients do not change. The same `Idempotency-Key` with a different
`key_tier` is a `409` (`idempotency_key_conflict`), like any other body change.

**Examples.**

```json
POST /v1/jobs?capability=chat:smart
{"messages": [{"role": "user", "content": "Reply in one sentence: has the order shipped?"}],
 "max_tokens": 200, "key_tier": "paid"}
```

```
POST /v1/transcribe/jobs?key_tier=paid      (multipart, field `file`)
POST /v1/transcribe?key_tier=free           (multipart, field `file`)
```

**Measuring it.** Every attempt records the tier of the key that served it in `usage_log.key_tier`
(migration 032, copied from `api_keys.tier` at insert; NULL on older rows). Latency by tier:

```sql
SELECT provider, model, key_tier, percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms)
FROM usage_log WHERE status='ok' AND created_at > now()-interval '7 days' GROUP BY 1,2,3;
```

## Request body limits (2026-10-02)

nginx (`infra/nginx-aib.conf`) allows 4 MB by default, 26 MB on
`/v1/transcribe*` and 28 MB on `/v1/jobs` and `/v1/images/jobs` (2026-11-21; inline video and PDF on `/v1/jobs` count against the same 28 MB). Application limits behind it: 25 MB
audio (`_MAX_AUDIO_BYTES`) and 20 MB per decoded image (`_MAX_IMAGE_BYTES`).
Over the nginx limit the caller gets `413` from nginx before the app sees the
request.

## Vision jobs: what is rejected at submit (2026-09-12)

`POST /v1/jobs` and `POST /v1/deep` validate every inline `data:` image before queueing, for any
capability and non-subscription models (`services/vision_payload.py:inline_image_problem`):
if the bytes cannot be decoded as an image the submit is refused with **400** and a reason
such as `inline image #1 is an MP4/MOV video container — the declared
image/jpeg cannot be decoded by any vision provider`. Before this, such a
payload walked the whole provider chain, was re-queued eight times and
resubmitted by the client — the same MP4 was processed 8 times in one day.
Clients should treat the 400 as permanent for that file. Remote `http(s)`
image URLs are not checked (only cloud providers fetch them).

Vision results are also served from the in-process response cache for 24h:
an identical payload (same bytes, same prompt, same params) returns the
earlier description with `provider: "cache"` and no provider call.

## Video MCP (`Authorization: Bearer <project key>`)

| Method | Path | Description |
|---|---|---|
| `POST` | `/mcp/video` | Stateless Streamable HTTP MCP for a private video-only project, see [video-mcp.md](video-mcp.md) |
| `GET` | `/mcp/video/jobs/{job_id}/result` | The MP4 of a finished job submitted by this project over MCP |

## Dashboard (cookie OR X-Admin-Key)

Pages and their filters are described in [dashboard.md](dashboard.md) and
[subscription-logins.md](subscription-logins.md).

| Method | Path | Description |
|---|---|---|
| `GET` | `/dashboard?range=today\|7d\|30d\|all` (or `from=&to=`) | Overview page; the default range is `7d` |
| `GET` | `/dashboard/requests`, `/dashboard/requests.csv`, `/dashboard/requests/queue`, `/dashboard/requests/{ref}` | Request list, its CSV export, the live queue strip and the request drawer |
| `GET` | `/dashboard/projects`, `/dashboard/projects/new` | Project cards and the new-project form |
| `GET` | `/dashboard/providers`, `/dashboard/keys/new`, `/dashboard/keys/{id}/edit` | Providers page and the add / edit key drawers |
| `GET` | `/dashboard/audit`, `/dashboard/settings` | Audit log and settings |
| `GET` | `/dashboard/keys`, `/dashboard/models`, `/dashboard/jobs` | Old addresses, `301` to the pages that replaced them |
| `POST` | `/dashboard/projects/{id}/agent` | Save the project's agent access (models and accounts) |
| `GET` | `/dashboard/subscriptions`, `/dashboard/subscriptions/{provider}/{account_id}/login` | Subscription logins page and the sign-in panel of one slot |
| `POST` | `/dashboard/subscriptions/{provider}/{account_id}/login` | Start a sign-in in that slot's worker |
| `POST` | `/dashboard/subscriptions/login/{session_id}/code`, `/dashboard/subscriptions/login/{session_id}/cancel` | Hand over the sign-in code, or cancel the sign-in |
| `POST` | `/dashboard/keys/create` | HTML form: add or upsert key |
| `POST` | `/dashboard/keys/{id}/edit` | HTML form: rename, change tier/scope/cap, rotate token |
| `POST` | `/dashboard/keys/{id}/test` | probe one key, returns a status chip |
| `POST` | `/dashboard/projects/{id}/rotate-token` | new project key (shown once); see dashboard.md |
| `POST` | `/dashboard/keys/{id}/disable` | Toggle active |
| `POST` | `/dashboard/keys/{id}/delete` | Hard delete (confirm prompt) |
| `POST` | `/dashboard/projects/create` | HTML form handler — shows the one-time key in the flash |
| `POST` | `/dashboard/projects/{id}/edit` | HTML form: rename, change scopes/cap/email |
| `POST` | `/dashboard/projects/{id}/delete` | Hard delete a client project (confirm prompt; `dash_delete_project`, 2026-09-12). The key stops authenticating at once; usage history keeps its project_id. |
| — | project page breakdown cards | Long workflow and model names are truncated with an ellipsis; hover shows the full name (2026-09-26 — `sinhrm.candidate_screening` pushed the workflow sparklines past the tile edge). Fixed table layout in `.brk-card-split` / `.brk-card-models`. |
| `GET` | `/dashboard/projects/{id}` | Drill-down: one project's usage, models, keys and settings tabs |

## Owner console project management

The server-only routes in `routes/management.py` are independent of dashboard cookies,
project keys and admin access. `console_projects` serves `GET /management/projects` with
`projects:read`. `management_projects` returns the project ID, name, active flag, daily
and monthly USD caps, total request cap, used request count and a version. Responses
are not cached. The counter can change while the user edits the limits.

`console_limits` serves `PATCH /management/projects/{project_id}/limits` with
`limits:write`. Send a `LimitsPatch` containing the last version and one or more
of `daily_cost_cap_usd`, `monthly_cost_cap_usd` and `total_request_cap`.
Only non-negative finite amounts and integer counts up to 2147483647 are accepted.
Zero is a limit. Null removes a limit and requires `confirm_clear` set to true.
Omitted fields and the used counter are preserved. `update_project_limits` locks
the row, checks the version and commits each effective change with a single
`project.edit` audit event. The response is the updated project.

`console_usage` serves `GET /management/usage?from=YYYY-MM-DD&to=YYYY-MM-DD` with
`usage:read`. It returns the same report as the owner page `/dashboard/usage`
(`owner_usage`: spend and request counts per project, model and provider, plus coverage)
for the period; without parameters it uses the current month (`default_range`). An invalid
period gives 422. The response is not cached.

A missing configuration or failed transaction gives 503. Bad credentials give 401,
missing scope 403, absent project 404, stale version 409 and invalid changes 422.
After a conflict or uncertain response, reload before explicitly retrying.
See the server-only setup in [deploy-ops](deploy-ops.md).

Vera's MCP hub connector `aib/broker` has its own key, never the console key.
Set `HUB_MANAGEMENT_KEY_SHA256` and `HUB_MANAGEMENT_SCOPES`. The connector sends its key
in `X-Console-Key`. The hub may hold the same scopes as the owner console, for all projects.
Every scope must be one of the known scopes listed in [deploy-ops](deploy-ops.md#optional-console-management).

- The hub sees what the console sees. Projects, limits, usage, queues, health,
  providers, subscriptions and project runs are not limited to one project.
- Each hub write is journaled with the calling agent as `hub:<agent>`. The name comes from
  the `X-Vera-Hub-Agent` header, which is read only with the hub key. A missing or invalid name
  (1 to 32 characters: letters, digits, `.`, `_` or `-`, starting with a letter or digit)
  is journaled as `hub`. The console keeps its own names: `console:owner` for projects,
  limits, queues and models, and `vera-console` for providers and subscriptions.
- Provider addresses are limited for the hub. It may not set a `key_id` saved for another provider, and it may
  not change a provider's address while the provider has a lent or saved key. Only the owner console does that.
  See [model-table](model-table.md#adding-an-openai-compatible-provider).
- The hub never receives a project key. Its project views have `project_key_prefix: null`,
  creating a project returns the project without a key, and `rotate-token` answers `403`.
  Provider key values are never returned to any client.
- An empty grant or an unknown scope makes the hub key answer `503`. The console key is not affected.
- If both keys have the same digest, requests with that key are refused for both roles (`403`).
  `management_clients` lists both grants independently.

## Management job runs

The `jobs:run` scope starts a job for a chosen project. The `jobs:read` scope reads it.
The owner console key and the hub key can both hold these scopes. A run is the project's own
`/v1` submit: the project's scopes, daily and monthly cost caps, request cap and queues apply
unchanged. The project key is neither needed nor returned. Routes live under
`/management/projects/{project_id}` and send `X-Console-Key`. Responses use `Cache-Control: no-store`.

| Method and path | Handler | Scope | Result |
|---|---|---|---|
| `POST /management/projects/{id}/jobs` | `console_job_run` | `jobs:run` | Chat job, body as `/v1/jobs`. Query `capability` and `queue`. `202` with the job. |
| `POST /management/projects/{id}/video-jobs` | `console_video_run` | `jobs:run` | Video job, body as `/v1/video/jobs` (Vivix bodies included). Query `queue`. `202`. |
| `POST /management/projects/{id}/image-jobs` | `console_image_run` | `jobs:run` | Image job, body as `/v1/images/jobs`. `202`. |
| `GET /management/projects/{id}/jobs/{job_id}` | `console_job_result` | `jobs:read` | The job as `/v1/jobs/{id}` shows it, with the media changes below. Query `wait` (0 to 25 seconds) long polls. |
| `POST /management/projects/{id}/jobs/{job_id}/cancel` | `console_job_cancel` | `jobs:run` | Cancels one job of this project. Another project's job gives `404`. |
| `GET /media/jobs/{job_id}?expires=...&signature=...` | `job_media` | none (signed link) | The clip (`video/mp4`) or image (`image/png`) bytes. Outside `/management`. |

**Idempotency.** Every run needs an `Idempotency-Key` header. Without it the answer is `422`.
A repeat with the same key and request returns the job as it is now, with `"replayed": true`,
and starts nothing new. The same key with another request gives `409`.

A finished job is deleted `JOB_RETENTION_DAYS` days after it finishes (default 7). A repeat of its key
after that answers `409` with the old job id and starts nothing. The check reads the `job.accepted`
journal rows, which carry the key and are kept `AUDIT_RETENTION_DAYS` days (default 365). If that row
could not be written, the check cannot see the run. Once its job is deleted, a repeat of that key can
start a second run. A refused submit writes no `job.accepted` row, so its key stays free.

**Journal.** A run writes a `job.submit` row before the submit (target `project:<id>`, with the
kind and the key). If that row cannot be written, the answer is `503` and nothing starts.
After the job is accepted, a `job.accepted` row is written (target `project:<id> job:<job_id>`).
If that second write fails, the job still stands and the error is only logged. A cancel writes
`job.cancel` first. The actor is `hub:<agent>` or `console:owner`. An unknown project gives `404`,
and a disabled project gives `409` on a run.

**Result.** A run answers `202` with `job_id`, `status` (`pending`) and `poll_after_s`.
The result route returns the poll body with two changes:

- A finished clip or image is removed from the body and replaced by `result_url`. It is a
  one-hour link, `https://<PUBLIC_HOST>/media/jobs/<id>?expires=...&signature=...`, signed with
  `INTERNAL_SECRET`. It carries no credential. After it expires, or when the job is not done,
  the link answers `404`. The file is sent with `Cache-Control: private, no-store`.
- A file whose base64 content is over 100,000 characters gets `content_b64: null` and
  `content_omitted: true`.

## Owner console project management

The `projects:manage` scope gives the owner console and the hub access to project settings
and credential lifecycle. It is separate from the existing `projects:read`
and `limits:write` scopes. All successful responses use `Cache-Control: no-store`.

The hub differs from the console in these ways:

- `POST /management/projects` returns the project without its key, and `project_key_prefix` is `null` in every view.
- `POST /management/projects/{id}/rotate-token` answers `403`. Only the owner console issues a project key.
- Audit rows carry the hub's `hub:<agent>` actor.

| Method and path | Handler | Result |
|---|---|---|
| `GET /management/project-options` | `console_project_options` | Known project scopes, subscription models and account choices. |
| `GET /management/projects/{id}` | `console_project_detail` | `ConsoleProjectDetail`, including configuration, usage counters and the key prefix. |
| `POST /management/projects` | `console_project_create` | `ConsoleProjectCreate` requires name and a nonnegative daily cap, including zero for free-only. Returns a `ConsoleProjectReceipt` with the new key (the hub gets no key). |
| `PATCH /management/projects/{id}` | `console_project_edit` | `ConsoleProjectEdit` changes name, contact, notes, scope grants or status. Limits remain writable through their own endpoint. |
| `PUT /management/projects/{id}/agent` | `console_project_agent` | `ConsoleAgentAccess` selects exact legacy models or switches explicitly to provider-qualified accounts. An empty account-only selection denies access. |
| `POST /management/projects/{id}/rotate-token` | `console_project_rotate` | Immediately invalidates the old key and returns a `ConsoleProjectReceipt`. Answers `403` for the hub. |
| `DELETE /management/projects/{id}` | `console_project_delete` | Removes the project and its queued jobs, using the same lifecycle as the owner dashboard. Usage history remains auditable. |

Creation and rotation reuse `new_project` and `rotate_project_key`. The key is
returned only in the mutation response. The server stores its hash and prefix,
and the audit event records the operation without logging the plaintext.

## Owner console observability

The `observability:read` scope grants the following server-to-server GET routes, all with
`X-Console-Key` and `Cache-Control: no-store`. Responses use UTC timestamps.

| Route | Response |
| --- | --- |
| `/management/overview?period=24h` | Also requires `usage:read`. Rolling 24h (hourly), 7d or 30d (daily) in UTC. Each series entry reports logical requests, errors (final failed state) and succeeded, plus provider attempts, failed attempts, spend, latency and cache metrics. The two edge buckets can be partial. `activity.chains` and `activity.models` each list all active groups as `{name,calls,errors}` with integer arrays aligned to `series` (zero for empty buckets). Chains count logical requests and final failures, including jobs without attempts. Group by requested queue (including the keyed video snapshot), else system capability mapping (chat-fast/chat-smart), else capability or Без цепочки. This is request attribution, not proof of which version ran. Models count attempts and non-ok attempts by model (fallback provider), including failed retries. Legacy `models` still groups the tail as other. |
| `/management/requests` | `items` and `next_page` for grouped requests. Rows include `ref`, outcome, project, provider, model, tokens, spend, wait and latency. Subscription agent runs use `kind: "agent"` and `billing: "subscription"`. |
| `/management/requests/{ref}` | `summary`, `job` (if queued) and the ordered `attempts`, plus `live_media` when a GPT-Live video completion audit exists. Use the `ref` returned by the list. |
| `/management/requests.csv` | Up to 20,000 matching rows with the same summary columns and spreadsheet formula protection. |
| `/management/requests/queue` | Counts by job state, oldest pending/running timestamps, stuck flags and failures in the last 24 hours. |
| `/management/audit` | `items` with event ID, actor, action, target and timestamp, plus `next_before`. Accepts `before`, exact `actor` and `action` prefix. |
| `/management/holds` | `items`, `next_page`, `total_amount` for matching rows and `age_hours`. Accepts `project`, `kind` and boolean `aged`. USD amounts are decimal strings. |
| `/management/settings` | Version, global daily cap, usage retention, public host, effective `tz` and supported provider capability scopes. |

Request details use the list row's `ref` to read the corresponding request and its
attempts, including when the client's `X-Request-Id` consists only of digits.
When the job recorded a route, `job.route` shows the queue and the exact route
version used at execution time, the selected step, and the ordered step outcomes
with durations. Built-in system routes report legacy version `0`.
`job.route.plan` shows configured candidates after the quick review and media
filters for named, non-legacy routes. A legacy or older receipt can have
`plan: null`. Each plan candidate shows its key `tier` and whether `follow_latest`
can replace the displayed model pin. Request policies such as subscription-only
and runtime availability can narrow the plan further.

The time fields measure different things. `deadline_ms` is the queue's run budget.
Each candidate's `timeout_ms` is its configured step budget. An attempted step's
`ms` is the elapsed time of that attempt. When a subscription-first job takes a
configured subscription before the built-in API walk, that attempt is included
in the receipt.

`job.route.skipped_steps` lists excluded candidates. Each entry gives a provider,
model, configured timeout in milliseconds when available, and a fixed reason.
`dispatcher_quick` and `media_capability` record dispatcher and media filters.
The initial subscription dispatch can evaluate several subscription steps together.
When that handoff succeeds, the receipt explains why it passed over earlier candidates.
The configured timeout is included when the model ID matches a step in the plan. It may
be null for a dynamically resolved `follow_latest` model. A later retry or an interleaved
subscription/API walk retains its existing attempt records without accumulating earlier
handoffs' exclusions. The reasons are `subscription_already_tried`, `subscription_model_unverified`,
`subscription_route_blocked`, `subscription_no_account`, `subscription_policy_blocked`,
`subscription_billing_blocked`, `subscription_logged_out`, `subscription_account_paused`,
`subscription_account_unavailable`, and `subscription_lane_full`. These entries contain no
account identity, request contents, or attempt timing and do not count as new attempts. If a newly
active version has no compatible media step, an already queued job keeps that
version and records the excluded candidates in its error receipt. When a version
change interrupts an interleaved route, the error keeps the receipt from the
original version. Older jobs without a route receipt return `job.route: null`.
The candidate plan and excluded-step details are available through management
observability. The client-facing job response keeps its existing route fields.

The request list and CSV accept `range=today|7d|30d|all` (default `7d`) or custom
`from` and `to` calendar days (YYYY-MM-DD, inclusive). `tz` is an IANA time zone,
defaulting to UTC. Filters are `project` ID, `workflow`, `capability`, `provider`,
`model`, `status`, `type=job|direct|agent`, job `label` and exact request search `q`.
The `provider` and `model` filters match any attempt. Use `request_id`,
`project_name`, `provider_name` and `model_name` for case-insensitive literal
substring filters on the displayed ID, project, provider and model.
`request_kind=job|direct|agent` matches the displayed kind exactly, while
`type=job` covers all queued jobs including subscription agents. The model uses the served value
when available and the requested model otherwise. Numeric filters accept
inclusive `latency_min` / `latency_max` (milliseconds), `tokens_min` / `tokens_max`
(input plus output) and `cost_min` / `cost_max` (USD). Latency and tokens use
nonnegative integers. Cost accepts nonnegative finite numbers. Reversed ranges
and invalid bounds return 422.

Sort by `time`, `id` (request ID), `project`, `type`, `status`, `provider`,
`model`, `latency`, `tokens` or `cost`, with `dir=asc|desc`. The default is
newest first. Other columns place missing values last and break ties by newest
request, then by request ID. Filters and sort apply before pagination and export.
The request and hold lists use zero-based pages of 50 results. The audit list
uses a cursor and the same page size. Null `next_page` or `next_before` means the
end of the list.

Projections omit request and result bodies, raw provider error messages, credentials,
audit metadata and IP addresses, and provider hold references. This scope can only read
the routes listed here. Managing queues or project limits requires its own scope.
Deploy a build that recognizes the scope to every serving API instance before adding it
to `CONSOLE_MANAGEMENT_SCOPES`. Older builds reject management requests with 503 if
the scope list contains an unknown entry. This scope needs no schema migration.

## Owner console route queues

Served by `services/queue_admin.py` under `/management`, with the same `X-Console-Key` auth
and `Cache-Control: no-store` as above. Viewing and validating (the reads and `check`) need `queues:read`; changes need `queues:write`. A `queues:*` key reaches no project, limit or usage route, and the project and usage scopes reach no queue route.

- `GET /management/queues` lists every queue. `chat-fast` and `chat-smart` always appear, with
  their built-in version 0 when no row is active. The queue view includes `editable: true`
  for clients that can edit versioned queues. The immutable `agent.office.nightly` also always
  appears, with its actual built-in active version, model pins and timeouts from the runtime
  definition, `editable: false` and no rollback target. It is not a database queue; any
  existing database row of that name is ignored. Draft, save, activate and rollback requests
  for this name return 409 without changes.
- `GET /management/queues/{name}` returns one queue with its versions, status and `problems`. Each version view, here and in the list, carries `deadline_ms` (stored) and `run_deadline_ms` (read-only: the time a job of that version runs under, see routing.md "Deadline"). For a row whose steps do not parse, `run_deadline_ms` shows the stored `deadline_ms`. The built-in version 0 carries it too.
  Unknown names other than the built-in queues give 404.
- `GET /management/queues/{name}/stats?hours=` (1 to 168, default 24) gives jobs, `spend_usd`
  (summed by `chosen.usage_id`), each step's answer share and the attempt outcomes per step.
- `POST /management/queues/{name}/save` (`console_queue_save`) validates and applies the full
  configuration in one audited transaction. The `SaveIn` body takes the normal version fields
  plus `expected_current` (the observed `active_version`, including `null` for inactive or new
  queues and `0` for a built-in chain) and `op` (a new 32-character lowercase hex ID per save).
  The `save` service returns the same queue view as GET. Invalid configuration gives 422 and
  stale configuration gives 409, with no changes to the active configuration or existing drafts.
  Repeating an applied operation ID returns the current view without writing another snapshot.
- `POST /management/queues/{name}/versions` saves a new draft (the queue is created on the first
  save). The body is the version shape of `routing/queues.py`. For an agent chain `capability` and `deadline_ms` may be left out (the same in `save`): a saved chain keeps its own lane, a new chain gets the first of `chat:smart`, `vision`, `structured`, `translate` and `prefilter` that all its steps serve (`chat:smart` when none does, and the save then reports the step that breaks), and an omitted `deadline_ms` is the sum of the step timeouts. A save does not take away what the replaced version had: a `deadline_ms` above the sum of its own steps is kept, and a chain that retried (`deadline_ms` over 60000) keeps its retries, so it is stored with at least 60001. Other kinds answer `422` with `{"detail": {"problems": ["capability is required"]}}` or `deadline_ms is required`. A draft that breaks a rule gives
  422 with `{"detail": {"problems": [...]}}` and nothing is saved.
- `POST /management/queues/{name}/versions/{v}/check` is a static check. It applies the rules of
  `routing/queues.py` and lists the steps. It makes no provider call, costs nothing, bills no project
  and writes nothing (not even the journal), so `queues:read` is enough. The response has `ok`,
  `problems`, `steps` and `live: false`. A live test against a provider is not part of this release;
  it will need its own right, an explicitly chosen test project and a cost limit. The immutable
  `agent.office.nightly` check validates its actual runtime version and ignores database shadows;
  other version numbers for that name give 404.
- `POST /management/queues/{name}/versions/{v}/activate` makes the version active. Rules are
  checked again (422 on failure) and the previous active version is retired.
- `POST /management/queues/{name}/rollback` takes the body `{"expected_current": <version>, "to": <version>, "op": <operation id>}` (`0` means a system queue's built-in chain, or, for any other queue, back to inactive: its versions are kept and it can be activated again). The queue view also has `extra_models`: models this queue may use that are not in `GET /v1/models` (empty for most queues). The console reads the target from `rollback_to` in the queue view, which is the version that was active just before the current one (from the journal), or `0` when there is none. If `to` is already active the call is a retry: 200 with the same view, nothing written. If `expected_current` is not the active version, 409. `to` must be a version that was active before (a never-active draft gives 409). `op` is an id the console makes once per click (8–64 of `A-Za-z0-9_-`), stored in the journal row; a request whose `op` was already applied to the queue writes nothing and returns the current view, even if the versions match again later. `activate` accepts the same optional body `{"op": ...}`. Undoing a rollback is a new request with the other version as `to`.
- The system queues `chat-fast` and `chat-smart` carry async chat jobs that use the default
  routing for their capability. The same management routes create drafts, check, activate and
  roll back versions of these queues. A draft must keep the queue's capability, and can contain
  up to 20 steps. The built-in version 0 is immutable and remains in use until a saved version
  is activated. Rollback to 0 restores the built-in capability walk. Explicit model pins keep
  their capability walk and project permissions apply to every version.
  `kind: "system"` for any other name gives 422.
- `GET /management/health` reports per provider: keys `usable`, `cooldown` and `dead`, `spend_today_usd`,
  and `calls_1h` and `errors_1h`.

Every draft, activate and rollback writes one `audit_log` row (`queue.draft`,
`queue.activate`, `queue.rollback`, actor `console:owner`); the static check writes none. No schema migration is
needed. A missing configuration or failed transaction gives 503. The worker reads the active
version fresh before each walk. Submit reads are cached for 10 s per process, so a new active
version can take up to that long to apply to new `queue=` submits.

The operator may grant one project subscription tool handoff on `agent.sniffer` via
`SNIFFER_SUBSCRIPTION_PROJECT_ID` (default `0`, disabled). The `chat:sales` job must supply exactly
the no-argument `catalog_search` and `catalog_coverage` function schemas, with `tool_choice=auto`
or omitted and `key_tier=free`. The handoff goes to the queue's Codex, Claude and OpenCode subscription steps
in queue order, each only when `subscription_tools_accepted` admits the model for this project
(provider tools switch on and the model belongs to the subscription catalog). An OpenCode step needs only its runs switch (see [Tools of the client](opencode-login.md#tools-of-the-client)). A Claude step also needs
the project in `CLAUDE_HANDOFF_PROJECT_ID`. The two read tools use a dedicated direct-only namespace,
and the code-mode host and command tools remain disabled on Codex. On Claude the tools go over the
stream-json MCP channel with built-in tools off (see `docs/subscription-tool-loop.md`, "Claude
transport"). Broker requires at least one catalogue callback before accepting a subscription answer.
Poll the same job and submit each pending callback through `POST /v1/jobs/{job_id}/tool-results`.
Free API fallback is available until a callback has been published. A failure after publication
ends the job without replaying the turn elsewhere. The Broker's `sniffer_catalog_tools` validator
checks the exact two schemas both at dispatch (for both providers) and again before the Codex App
Server starts.


## Owner console provider and subscription management

These server-to-server routes extend the existing `X-Console-Key` boundary. Enable
`providers:manage` and `subscriptions:manage` on the Broker's management credential only
when their owner pages are wired through the console server. Responses use `Cache-Control: no-store`.
The owner session authenticates at that server. The console server keeps the management key.

After enabling the approved scopes, verify them from the Vera dashboard environment with
the configured `BROKER_MANAGEMENT_KEY`. Request `GET /management/providers` and
`GET /management/subscriptions` using the same Broker origin as the console client. Check
for 200, `Cache-Control: no-store`, and the response envelopes below. A 403 means the key
lacks the scope. Report status and field shape only. Provider tests and subscription
sign-ins are separate owner actions.

### Providers and API keys

- `console_providers` serves `GET /management/providers`. `Providers` contains provider cards
  (`Provider`), registered models (`ProviderModel`), configured `ProviderKey` records, known
  scopes, and the applicable choices in each `CatalogueEntry`. Provider status, quotas
  (`QuotaAxis`), and model cooldowns (`CoolingModel`) are calculated by the same
  `provider_inventory` as the standalone Providers page. Daily token usage uses UTC.
- `console_provider_key_create` serves `POST /management/providers/keys`. The `ProviderKeyCreate`
  body takes `provider`, `label`, `token`, `tier` (`free`, `paid`, or `trial`), plus
  `scopes`, `is_reserve`, nullable `daily_cost_cap_usd`, nullable `account_id` and nullable
  manual quotas `manual_req_limit`, `manual_tok_limit`, `manual_tok_in_limit`, `manual_tok_out_limit`.
  Select scopes from the provider catalogue. A duplicate provider and label returns 409.
- `console_provider_key_patch` serves `PATCH /management/providers/keys/{id}`. Send changed
  fields only (`ProviderKeyPatch`). Set `is_active` to enable or disable. Send a replacement
  `token` to rotate the credential. Use null to clear a cap, quota or account ID.
- `console_provider_key_test` serves `POST /management/providers/keys/{id}/test`. It runs the
  same provider probe as the legacy page and returns a `ProbeResult` with `verdict` and
  `http_status`. Paid keys use the provider's usual billing probe if available. Vivix uses
  its read-only model entitlement check.
- `console_provider_key_delete` serves `DELETE /management/providers/keys/{id}` and returns 204.

The API encrypts new provider credentials before saving. Key data and probe results omit
credential fields and upstream error text. Background quota discovery applies to the
credential that was tested. Writes and explicit probes are recorded in the audit log.
`SecretManagementRoute` returns a generic 422 for invalid credential-bearing HTTP bodies.

Vivix uses the `vivix` provider ID. Its catalogue entry has `routing_status: "credential_only"`,
`default_tier: "paid"`, the `llm:video` scope, and an empty routing model map. A successful key
test returns `entitled_models`, the model IDs and exact tags enabled for that key. An empty
`entitled_models` list has verdict `no_models`. The test uses Vivix's authenticated `GET /v1/models`.
Video generation remains gated on the provider quote and receipt integration.
[Vivix model entitlement documentation](https://docs.vivix.ai/overview/models).

### Subscription accounts

- `console_subscriptions` serves `GET /management/subscriptions`. The `Subscriptions` response
  contains each `SubscriptionAccount` with its model provider, worker account ID, login
  health, last check, and the most recent visible sign-in. The existing login status
  evaluator computes the verdict.
  The nullable `model_evidence` field uses `ModelEvidence` for a fresh proof from that
  account. It has the exact `model_id`, evidence `kind` (`configured_and_completed`
  for Codex or `response` for Claude), and UTC `verified_at`. Unverified candidates
  and expired evidence are omitted. The endpoint retains its existing scope.
  The nullable `account_models` field uses `AccountModels`: the last model list the worker read
  from its own CLI, with `checked_at` (UTC) and `current`. `models` are `ListedModel` entries
  `{id, catalog, proven_at}`. `catalog` is the Broker-wide `verified`, `unverified` or `absent`;
  `proven_at` is when this account last answered with the model. `missing` lists the catalog ids
  this account does not offer. The field is null when there is no list, including after a
  sign-out. See
  [subscription-models.md](subscription-models.md#models-an-account-offers).
  `shares_limits_with` lists the other accounts of the provider that are the same real subscription
  and spend the same limits; null when that is unknown.
  `can_sign_out` (bool) is true for an OK OpenCode Go account. `notice` and `notice_url` (nullable) carry the
  billing step the owner must do before signing in (OpenCode Go only, otherwise null). `LoginPanel.user_code`
  (nullable) is the code the owner confirms on the OpenCode page while a sign-in is awaiting it; it is never
  pasted back. See [opencode-login.md](opencode-login.md).
- `console_subscription_logout` serves `POST /management/subscriptions/{provider}/{account_id}/logout` for the
  OpenCode Go account (`opencode-sub/owner`). It returns 204. It returns 404 for any other account, and 409 while
  a sign-in or a task runs, or the OpenCode container does not answer.
- `console_subscription_login` serves `GET /management/subscriptions/{provider}/{account_id}/login`
  for polling one account. The `LoginPanel` is null if no sign-in is visible. It provides
  the state, activity flags and, while awaiting owner input, the vendor `auth_url` and
  code expiry. `visible_session` keeps finished states visible for one hour.
- `console_subscription_login_start` serves `POST /management/subscriptions/{provider}/{account_id}/login`.
  A repeat start returns the account's active flow. Cancel it first to request a fresh one.
  The PostgreSQL start transaction serializes requests while login status remains readable.
- `console_subscription_login_code` serves `POST /management/subscriptions/login/{session_id}/code`.
  The `LoginCode` body is `{"code":"..."}`. Paste the Claude sign-in code or the Codex loopback
  callback address, as required by the worker. Broker seals the input for its worker,
  which consumes it using the flow in [subscription-logins.md](subscription-logins.md).
- `console_subscription_login_cancel` serves `POST /management/subscriptions/login/{session_id}/cancel`.
  A sign-in which has already finished returns 409. The UI can then refresh the account panel.
