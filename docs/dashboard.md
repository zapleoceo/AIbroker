# Admin dashboard (UI)

## Production entry point

Compose enables `CONSOLE_ONLY_HTML=1`. The owner UI lives at [the console](https://my.zapleo.com/#broker-admin).
Old HTML bookmarks return a non-cacheable 303 to a fixed section, without forwarding filters,
form data or identifiers. The descriptions of the standalone admin pages below apply to rollback.
No new powers are granted to the console.

* Project bookmarks open project limits. Models, pool, jobs and usage have their own targets.
* The landing page, CSS, login, Telegram callback, logout, subscription authentication, write
  endpoints, CSV export, management API and JSON usage report keep their original gates.
* A pending one-time project credential is shown locally as a no-store text receipt after owner
  authentication. It never goes to the console.

For rollback, set `CONSOLE_ONLY_HTML=0` on the API service and recreate that service through the
standard release process. Verify the old login redirect, JSON report authentication and public
landing page. No migration, permission change or session reset is required.


Server-rendered: Jinja2 templates (`src/aibroker/web/templates`), HTMX + Alpine.js and
uPlot **vendored** under `src/aibroker/web/static/vendor` (htmx 2.0.4, alpinejs 3.14.9,
uplot 1.6.32 — no third-party CDN at runtime; only the Telegram login widget loads from
telegram.org, on `/login`). One hand-written stylesheet (`css/app.css`) on design tokens
(`css/tokens.css`, light/dark via `prefers-color-scheme`); the landing and health pages
use the same tokens (`css/public.css`). No Node build.

Static files are served at `/dashboard/static/<path>?v=<ASSETS_VERSION>` (long-cached,
content-hashed, `dashboard_static`). `render` / `render_html` (web/render.py) render
templates; `build_env` builds the Jinja environment; formatters live in web/format.py
(`num`, `pct`, `ms`, `ms_ru`, `ago`, `age`, `spark`, `time_tag`, `iso_utc`; the `ms_t` / `age_t` filters emit both languages).

## Pages (left rail on desktop, bottom tab bar + "More" sheet on phones)

The standalone project list opens the native limits editor at
`https://my.zapleo.com/#broker-admin` through an explicit link. It sends no
referrer or project details. The link stays hidden in an embedded page and
while a newly generated key is visible. The existing forms and landing page
remain available during migration.

| Page | Route | Notes |
|---|---|---|
| Overview | `/dashboard` (`overview`) | KPI strip with sparklines and delta vs previous period, stacked usage-by-model chart (spend/calls), "needs attention" list (an item for open unknown holds, `bad` when any is aged past 72 h, else `warn`; links to Unknown holds), provider health grid, top projects, job queue summary whose tiles link to the filtered Requests page |
| Requests | `/dashboard/requests` (`requests_page`) | **one row per client request**, queued jobs included (the former Jobs page). Slim sticky live queue strip (`requests_queue_strip`, HTMX poll every 10 s: one line of chips for pending, running, failed 24 h, oldest pending; each chip is a filter link). The filter panel stays collapsed on phones; active filters show as removable chips under it. Columns: time, project · workflow, capability, final status, "N tries → provider/model", queue wait + response time (jobs wait; direct calls only respond), cost and tokens summed over the attempts. Filters: range picker, project, workflow, capability, provider and model (any attempt), status (`ok`/`failed`/`pending`/`running`/`cancelled`), type (`job`/`direct`), request-id search (`q`), "Only failed". Server-side sort and "load more"; CSV `/dashboard/requests.csv` (`requests_csv`, one row per request, capped, formula-injection safe) |
| Request drawer | `/dashboard/requests/{ref}` (`request_drawer`) | `ref` is a usage_log id or `job-<id>`. Status, copyable request id, job block (queued at, waited, retries, final error), the attempt trail (provider, key, model served, latency, cost, tokens, cache) and totals; `?open=<ref>` deep-links |
| Projects | `/dashboard/projects` (`projects_page`) | cards: today's spend vs daily cap, lifetime-request meter (`request_cap_view`, only when a cap is set), cache-hit badge, sparkline, a **self-signup** badge and a `?signup=1` filter chip for projects from the former public registration; "New project" drawer (`project_new_form`) |
| Project detail | `/dashboard/projects/{id}?tab=usage\|models\|keys\|settings` (`project_detail`, `render_project_detail`; `render_projects` re-renders the list after create) | settings: edit (incl. **lifetime request cap**, blank = unlimited, with a used/limit progress bar), rotate token, delete |
| Providers | `/dashboard/providers` (`providers_page`) | **Keys and Models merged into one page.** Toolbar: search (model id or provider), capability filter chips (`capability_filters`, derived from the registry: Chat, Structured, Vision, Voice (transcription and speech), Embeddings, Decisions), "Only with live keys", "Add key". Then one card per provider (`build_providers`; live keys first, then registry rank): free/paid badge, status dot, "N of M keys alive", paused / dead / disabled counts, aggregate quota-burn bar (`_quota_burn`), errors in the last hour. Two Alpine tabs per card, last tab (and collapsed state) remembered per provider in localStorage: **Models** (capability chips, copy-able pin id, price per token / per minute / free from `catalog.price_info`, 7-day p50 and success, `rotation` / `unrouted` hints, "N keys cooling") and **Keys** (status chip, cooldown countdown, a `model cooling` line per running `api_key_model_cooldowns` row, quota meters, last success/error; Test / Edit / Enable-Disable / Delete). Search or a capability filter shows only matching models and opens the Models tab; filters seed from `?q=&cap=&live=1`. Providers with no keys and no routed model fold under "Inactive providers". `/dashboard/keys` (`keys_page_moved`) and `/dashboard/models` (`models_page_moved`) answer 301 to it (query string kept, the old `provider` filter becomes `q`) |
| Add/edit key drawer | `/dashboard/keys/new` (`key_new_form`), `/dashboard/keys/{id}/edit` (`key_edit_form`) | advanced quota overrides collapsed |
| Audit log | `/dashboard/audit` | `audit_log`, actor/action filters, keyset paging |
| Unknown holds | `/dashboard/holds` (`holds_page`, `dashboard_holds.py`; nav key `holds`, in the "More" sheet on phones) | paid calls whose provider outcome is unknown and whose money is still held: amount, project, kind, provider reference, job link, and an "estimate / not reconciled" chip once aged past 72 h. Per hold, a **Charge** and a **Refund** form (amount, currency `USD`, invoice or ticket reference), or a disabled button with the reason when that action is blocked. A provider reference blocks both at any age. Rules and ageing: [budget-reservations.md](budget-reservations.md#unknown-outcome-holds). Nothing is closed automatically |
| Settings | `/dashboard/settings` (`settings_page`) | version, caps, links to `/docs` and `/v1/health`, language, logout |

The header range picker (today / 7d / 30d / all / custom from-to) is one `DateRange`
(`resolve_range`, `range_links`) carried in the query string on every page; default 7d.
Bounds are the viewer's calendar days (aib_tz cookie).

Language is applied client-side: `data-i18n` elements (`t()`, `tn()`) carry `data-en`/`data-ru`, and the JS re-translates the whole document after every HTMX swap (drawers, load-more, the polled queue strip). A `<select>` option must use the `option` macro in `_macros.html` (i18n attributes on the option itself), since a span inside an option is dropped by the HTML parser.

## Owner usage

The **Управление** view uses the owner's console session for project limits.
The console server reads projects and sends confirmed limit changes through
the scoped management API described in api.md. It never embeds the dashboard.
Other operations still open the standalone owner pages, which retain their
Broker session, CSRF checks and audit. The older frame protocol remains
available for compatible clients under the restrictions in security.md.

`GET /dashboard/usage` returns an aggregate for the signed-in owner. It
uses the same live session and revocation checks as the dashboard.
`owner_usage_report` delegates to `owner_usage` in `services/owner_usage.py`.
Only the console at `https://my.zapleo.com` can read a credentialed
cross-origin response. The browser sends the Broker cookie only to Broker.
The response is private and uncached. Project keys do not authorize this
endpoint. `GET /v1/usage` still reports a single project.

Use `from` and `to` as UTC dates. The end is exclusive, the default is
month-to-date and the maximum is 366 days. The response contains `total`,
`by_project`, `by_day` and `by_capability`. The fields have the following meanings.

- `cost_usd`, `tokens_in`, `tokens_out`, `cache_read_tokens` and
  `cache_hit_ratio` from API attempts on their actual days. `calls`
  includes retries and failed attempts. Unattributed usage stays in
  the total as `(unattributed)`.
- `requests` counts each project and request id once across the window.
  A job and its `job-<id>` attempts count once on the job creation day
  and capability, or on the first visible attempt if the job is absent.
  Direct calls use their first visible attempt. Each missing id counts
  separately. Client reuse of an id within a project groups those attempts.
- `jobs` and `jobs_done` count retained queue records and their successes,
  including jobs without attempts. `subscription_runs` counts subscription
  jobs and handoffs recorded in `agent_runs`. `subscription_done` counts
  subscription successes only. A failed handoff followed by API success
  is one successful job and one unsuccessful subscription run.
  These measures overlap and must never be added together.

`subscription_cost_usd` is null because the flat fee is unknown.
`coverage` gives the first and last observed UTC timestamps in the retained
API, job and subscription sources, independent of the filter. Empty sources
have null bounds. Observations do not guarantee uninterrupted history.
Retention can remove jobs before their attempts. No workflow, prompts,
account details, tokens used for access, or per-request identifiers are returned.

## Unknown holds

The overview links to `GET /dashboard/holds` when a paid media, speech or Vivix
request has an unresolved reservation. The page uses the usual dashboard access
check. It shows the project, job, provider reference when available, reserved
amount and next step. It excludes running and pending jobs. After 72 hours
the label changes to “estimate / not reconciled”. A missing Vivix job date
also gets this label. The reservation continues to count toward limits.

The overview and the detail page both call `list_holds` in
`services/unknown_holds.py`. For each `Hold` with a provider receipt,
`reference_state` checks the saved job, project and key. It returns
`reconcile_next` guidance when reconciliation is available or an
`undetermined` explanation with the remaining options.

The GET request reads only local data. Reconciliation and settlement are
separate operations. See the operator requirements below.

## Actions (POST)

`/dashboard/keys/create|{id}/edit|{id}/disable|{id}/delete`,
`/dashboard/projects/create|{id}/edit|{id}/delete`. New: `/dashboard/keys/{id}/test`
(`dash_test_key`: one probe, answers a status chip, audited as `key.test`) and
`/dashboard/projects/{id}/rotate-token` (`dash_rotate_project_token`: new key shown once,
audited as `project.rotate_token`). Forms may send a hidden `next` (a plain `/dashboard…`
path, else ignored) to land back on the page they came from.

Unknown holds (`dashboard_holds.py`): `POST /dashboard/holds/{ref}/charge` and
`POST /dashboard/holds/{ref}/refund`, where `ref` is the reservation id or `vivix-<job id>`.
Owner session only: a request with `X-Admin-Key` is refused, since the operator must be identified
(`tg:<id>`). Same-origin (CSRF) check as the other dashboard POSTs; both are in the CSRF test's
unsafe list. Form fields: `amount`, `currency` (only `USD`), `reference`; all validated server-side.
Each answers `303` back to `/dashboard/holds` with a flash message. The hold is looked up fresh, so
a stale page cannot close a hold that is already settled. Audit rows, actor `tg:<telegram id>`:

- `hold.charge` / `hold.refund`: on success, written in the same transaction as the money; target =
  the reference (lower-cased); metadata holds the hold ref, job, project, kind, `amount_usd`,
  currency, reference and operator. Nothing else (no model, held amount, IP or attempt id).
- `hold.charge_refused` / `hold.refund_refused`: on refusal; target = the hold ref; metadata
  `reason` only. The submitted input is not recorded.

The refusal rules and what each action does are in
[budget-reservations.md](budget-reservations.md#unknown-outcome-holds).

## Data layer

`routes/dashboard_queries.py` — read-only, **portable** SQL (Postgres and SQLite):
`range_totals`, `latency_percentile`, `time_series`, `usage_by_model_series`,
`provider_activity`, `project_range_stats`, `project_breakdown`, `request_facets`,
`get_request`, `request_attempts`, `get_job`, `key_activity`, `model_cooldowns`, `gather` (parallel on Postgres, sequential on SQLite), `observed_model_stats`, `job_overview`, `audit_page`, `bucket_starts`,
`floor_bucket`. `routes/dashboard_views.py` shapes rows into view-models (pure functions:
`build_kpis`, `build_attention`, `build_key_rows`, `group_by_provider`,
`build_project_cards`, `build_providers`, `capability_filters`, `cap_group`, `pct_change`);
`routes/dashboard_labels.py` holds friendly error labels and `key_status` (`KeyStatus`,
`reason_labels`); `provider_catalogue` drives the add-key drawer.

### Subscription agent runs (project page and journal)

`agent:codex` / `agent:claude` jobs (`deep_jobs` + `agent_runs`) never write `usage_log`, so
`routes/dashboard_agent.py` counts them separately and folds them into the project page
(`project_breakdown_with_agents` = `project_breakdown` + `agent_breakdown` + `merge_agent`):
Usage KPIs (an "Agent runs" tile, calls = API + agent), "Requests by day", by provider / model /
capability, the Models tab (pinned model, plus `result_meta.model_served` when present) and a
"Recent agent runs" table. Provider is `result_meta.provider`, else derived from the capability
(`agent_provider`: `agent:codex` -> `codex-sub`, `agent:claude` -> `claude-sub`); model is
`agent_runs.model` (the pinned CLI model); tokens in/out/cache come from `agent_runs.usage_*`;
cost is always 0 (billing = subscription, no invented price); duration = `completed_at -
started_at`. **No double counting:** a plain job's attempts are counted only through `usage_log`,
an agent job only through `deep_jobs`/`agent_runs` (`agent_breakdown` also skips any job that has `usage_log` rows, the same
NOT EXISTS rule as the journal). The project-page "Top models" cut keeps agent rows: they cost 0, so
they are appended after the top-12 API models instead of competing for the cut.

**Cache hit for agents** (`cache_denominator`, capped at 100%): the Claude CLI reports
`input_tokens` excluding cache reads, so `agent:claude` is measured against input + cache reads;
Codex `cached_input_tokens` / `cachedInputTokens` are a subset of its input, so `agent:codex` is
measured against input. The journal's latency sort orders agent rows by their run duration.

The Requests journal reuses the existing `job-<id>` machinery: agent jobs are rows of the
"job without attempts" branch, now LEFT JOINed to `agent_runs`, so they show provider, pinned
model, status (ok / failed / cancelled / pending / running), tokens in/out/cache, duration, time
and "subscription" as cost. New filters: `type=agent` (agent runs only) and `label=` (`exam_run_id`
/ `run_id` of the job; `label=exam_run_id:ex-1` pins the key, a bare value matches either);
`provider` and `model` now also match agent jobs; labels are shown as pills linking to the label
filter and exported to the CSV (`billing`, `labels` columns). `parse_label` parses the filter value.

### One row per client request

`routes/dashboard_requests.py` builds the Requests list (`query_requests`, `RequestFilter`,
`search_target`, `request_detail`). `usage_log` has one row per provider **attempt**; the
attempts of one request share `request_id` (a uuid for direct calls, `job-<id>` for queued
jobs, migration 015) and are aggregated in the database with `GROUP BY`. Rows with a NULL
`request_id` (older than the migration) are each their own request (`u-<usage id>`). Queued
jobs are LEFT JOINed on `'job-' || deep_jobs.id`, and a job with no attempt yet still appears
straight from `deep_jobs`, so `pending` / `running` work is visible. The final state is the
job's own state while it is live or once it ended, otherwise `ok` iff some attempt succeeded.

Cost control: only the requested page is joined to its served attempt, project and key, and
the newest-first page is cut from a recent slice (1 d, 7 d, 30 d, then the whole range) that
reaches one day further back than it keeps, so a request started just before the cut is still
aggregated whole. On 1M `usage_log` rows the default view answers in about 0.2 s (EXPLAIN
shows `ix_usage_created_at`, and `ix_usage_request_id` for the id search and job lookups);
a rare filter (e.g. one provider over the whole retention window) still scans the range.
`/dashboard/jobs` answers 301 to `/dashboard/requests?type=job` (`jobs_page_moved`).

## Landing and health

`/` is generated from the provider registry and routing tables: `wired_providers` (registered provider AND a seat in a
chain — mistral is absent), `client_endpoints` (read from the real `/v1` router) and
`llms_text` (`/llms.txt`). The provider list is deliberately not derived from which
providers hold active keys (the public pages must not reveal per-provider key state).

## Request cap (2026-10-03)

`projects.total_request_cap` (NULL = unlimited, all pre-existing projects) and
`total_requests_used` back the lifetime cap. Only the owner creates projects (see [api.md](api.md#getting-a-project-key)). The project form has a "Lifetime request cap" field;
`dash_edit_project` only applies it when the form carries the `req_cap_present` marker (FastAPI
turns a blank form value into "absent", so a blank value alone cannot mean "unlimited" - this also
keeps an older client from silently lifting a cap). `_parse_request_cap` accepts a whole
number >= 0 (0 blocks every request). The daily cost cap stays required on create (`0` = free-only).
Raising the cap takes effect on the next request (`admit_request` and `admit_keyed_request` re-read the live row).

## Review fixes (2026-10-03)

- **Caps are never unlimited by default.** Creating a project requires `daily_cost_cap_usd`
  (prefilled 0.20). In `cost_guard` `NULL` = no cap, `0` = free-only (every paid call's cost
  estimate exceeds 0, free calls cost 0 and pass); the form says so. Server-side, a blank cap on
  create is refused.
- **One-time secrets are refresh-safe.** Project create and `rotate-token` answer
  POST -> 303; the new key travels in a 5-minute encrypted HttpOnly cookie (`set_once` /
  `take_once` in dashboard_pages.py, stateless so both workers work) and is shown once, then the
  cookie is deleted.
- **Plurals.** `plural_en` / `plural_ru` (web/format.py) and the `tn()` template global give
  "1 error / 2 errors" and "1 ошибка / 2 ошибки / 5 ошибок".
- **Request drawer.** `request_attempts` groups by `usage_log.request_id` (migration 015) and falls back to the timing inference only for rows with a NULL id.


### Subscriptions page (2026-11-11)

`/dashboard/subscriptions` (nav: Subscriptions / Подписки) shows every subscription worker slot
with its live login state, mailbox and a **Sign in again** button that runs the official CLI
sign-in inside that slot's own worker. A dropped login sends one Telegram message and one more
when it recovers. Details: [subscription-logins.md](subscription-logins.md). The Agent runs card
below still shows bare worker IDs; the page shows the `CLD_XXXX` / `GPT_XXXX` display names.

### Subscription account selection (account-only draft)

The Agent runs card renders subscription account choices, not model checkboxes. The form is
always enabled for everyone who manages projects in the Broker dashboard; each save must include
the account-access confirmation. Each checkbox identifies both provider and worker account ID: `claude-sub/claude-2`,
`claude-sub/owner`, or `codex-sub/owner`. Labels show the actual worker ID and the
subscription type; they do not infer a person's name or claim that the login is healthy.
The inventory matches the currently supported worker topology, not live discovery.

Existing dashboard and env policies remain unchanged merely by opening Settings or
upgrading. To replace one, select the required accounts, explicitly confirm the
access change (including removal of project model restrictions), and save. No accounts
are silently preselected when converting a legacy policy. The previous models/accounts
are displayed for comparison. Every account-only save requires the confirmation field
on the server as well as in the browser. Unknown accounts and stale legacy forms on an
already converted project are rejected without writing. Both save modes take a PostgreSQL
`SELECT FOR UPDATE` row lock before reading the policy marker, so a concurrent legacy save
cannot erase a completed conversion. This guarantee requires the upgraded handler; an old
API can still erase the marker. See [rollout precautions](deploy-ops.md#account-only-policy-rollout-precautions).

Selected accounts may use every model in their provider's subscription catalog;
provider verification, global switches, request validation, tool gates, project scopes
and budgets remain in force. Clearing every account denies access, without env fallback.
Turning off Agent runs overrides the env allowlist for that converted project. A project
still needs `llm:agent`; this form never grants it or changes a budget.

Opening the form does not restore model checkboxes or change an existing stored policy. Legacy
POSTs remain compatible only for unconverted projects. Upgrade all API and worker processes, and
confirm they have loaded their snapshots, before the first account-only save.
