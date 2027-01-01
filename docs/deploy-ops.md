# Deploy & ops

## Auto-deploy

A change ships on a short check; the whole suite runs after the merge and holds nobody (owner
decision, 2026-12-29).

- **Before the merge**, `.github/workflows/deploy.yml`. A draft pull request targeting `master`
  runs `docs` and `quality`. A ready one also runs `affected`, the tests of its change, on every
  push and when it leaves the draft state. A new revision supersedes the earlier checks of the PR.
- **After the merge**, `.github/workflows/full-tests.yml`, title `Full tests of master`: the jobs
  `test` and `integration` on the merge commit, at the same time as the deploy. One run
  goes at a time and only the newest merge waits: it replaces an older one that has not started and covers
  its change, so a red run may come from any merge since the previous run. A run that goes is never cancelled. The run summary holds the revert
  command, the owner gets a short Telegram message in Russian without commands. Production keeps the new version until that merge is reverted.

1. **`docs` job** — any file under `src/`, `infra/`, `services/`, or
   `monitor/` changed must be matched by a `docs/` change. Opt-out per
   commit: literal `docs-not-needed`.
2. **`affected` job** — the test files that import or name the changed modules and files
   (`scripts/affected_tests.py --list`), on a real `postgres:16`, where both the common and the
   Postgres-only tests run. More than 30 files are split into three jobs. A change of `uv.lock`,
   `pyproject.toml`, `tests/conftest.py` or `tests/_isolation.py` selects every file. A test that
   depends on the change only through other modules is not selected: the full run finds it.
3. **`test` job** (full run) — `pytest` on in-memory SQLite, must pass. Repo-wide
   coverage gate **85%** on the `aibroker` package. The same test run writes the
   coverage report for **diff-cover**, which requires at least **75%** coverage on
   changed lines when the baseline diff includes Python under `src/`.
4. **`integration` job** (full run) — the full suite again against a real `postgres:16`
   service container (`aibroker_test` database, health-checked with
   `pg_isready`), so the Postgres-only paths that SQLite skips — selector,
   reserved lane, `SKIP LOCKED` job queue, cost guard — run for real.
   It runs as 3 matrix legs (`pytest-split --splits 3 --group N`, by test count),
   each with its own Postgres service, installed with uv. `ci.yml` runs the standalone suites for PRs targeting branches other
   than `master` and can also run them on demand.
5. **`quality` job** — strict static analysis on the diff:
   - **Ruff** with `E,F,W,I,B,UP,SIM,C4,RET` (simplify, comprehensions,
     unreachable-after-return). E501/E402/B008 ignored (no formatter; tests
     set env before import; a `Depends()` default is FastAPI's idiom). Diff-only: legacy code is grandfathered,
     strict rules apply to whatever this push touched.
   - **Vulture** `--min-confidence 80` on changed files — surfaces dead
     funcs/classes ruff's F401/F841 doesn't see. It checks each changed file as a whole,
     so touching a file can surface unused names that were already in it.
6. **Production gate** — for a normal push to `master`, the merged pull request must have green
   `docs`, `quality` and `affected` jobs on its own head (`.github/scripts/require-green-ci.py`). The deploy does not wait for
   the full run of `master`, so several green PRs can be merged one after another without new
   runs (owner decision, 2026-12-29). Two changes that are green apart can still break together:
   a failed deploy puts the previous version back, see "Return of the previous version", and the
   full run reports the rest. A release is a
   two-parent merge commit; a squash or a direct push stops before SSH. When several merges wait,
   GitHub keeps the newest run, and it ships all of them. An explicit
   `workflow_dispatch` on `master` performs full cumulative recovery from the prior verified
   deployed SHA, running the full suite (`full` job, the same `full-tests.yml`) and the static gates before deployment.

   SSH to
   `aib.zapleo.com`; key on the server is wired to
   `command="/usr/local/bin/aibroker-deploy"` in `authorized_keys`.
   After those gates, the `images` job publishes API/monitor and shared worker images with
   the commit SHA as a tag and returns both content digests. The worker is built on the API digest
   from the same run. The deploy sends `GITHUB_SHA API_DIGEST WORKER_DIGEST` via the existing
   forced command. The wrapper validates all three values and the branch, checks Compose and the
   database schema, pulls and verifies both images, and preserves the running images for rollback
   before moving the checkout. It then performs `up -d --no-build --pull never --remove-orphans`
   → checkpoint shutdown of running executor
   runs ("Executor checkpoint before replacement") → recreate of the workers that
   were running → drift gate (exit 12) → health gate, up to 180s (exit 11). The workflow
   requires receipts for the exact deployed SHA and both images.
   See "Deploy entrypoint" below.

   A commit merged while another one was in its gates is never shipped untested: the server
   gets the commit that was tested, not whatever `origin/master` points to at deploy time.

### Dependency parity

The release test and integration jobs run on Python 3.12 and use the checked-in
`uv.lock` with lock validation enabled. The Docker
runtime installs the production-only `requirements.lock` exported from that same
lock. Do not install floating project dependencies in a release gate.

The native OpenAI GPT-Live video-input path uses locked `aiortc`/PyAV runtime
dependencies and an outbound Broker-owned WebRTC peer. No default third-party
STUN/TURN service is configured; real ICE/UDP reachability must be verified on
the deployment host before treating video input as production-ready.

The PR checks compare the merge of the PR into the current `master` with its base. The run still
publishes `tested-tree-*` and `qa-checkout-*` artifacts for the Office; the deploy does not read
them. Manual recovery uses
the last verified deployment as its cumulative baseline, so Ruff, Vulture, and the
applicable diff-coverage check cover merged and unshipped changes. The workflow verifies run
evidence through the GitHub Actions API.

The deploy-only Ruff (0.7.4), Vulture (2.13) and diff-cover (9.2.0) tools keep
their existing versions and run in separate uv tool environments. Their tool
dependencies never override the locked project environment used by pytest.

### What this guarantees

Production requires green affected tests, static checks and the documentation gate on the merged
pull request. The rest of the suite, the 85% coverage floor and the applicable 75% diff-coverage
threshold are checked right after the merge. The release workflow stops before deployment
when required evidence or a gate fails.

If a gate, including the check of the merged PR, or the deploy itself fails on `master`, the `notify-failure` job tells `OWNER_TELEGRAM_ID` in plain Russian what production runs now, from the bot
behind the `TELEGRAM_BOT_TOKEN_VERA` GitHub secret (the Vera bot, not
`@aibzapleo_bot`). `docs-check.yml` provides a quick docs check on feature
branch pushes and PRs targeting branches other than `master`.

## Restricted SSH key

Generated once on a dev box:
```
ssh-keygen -t ed25519 -f aibroker_gh_deploy -N "" -C "github-actions-aibroker-deploy"
```

Public part appended to `/root/.ssh/authorized_keys` on the server:
```
command="/usr/local/bin/aibroker-deploy",no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty ssh-ed25519 AAAA…
```

If this key leaks, the worst an attacker can do is ask the deploy script to
deploy a commit that is on `origin/master` and not older than the server's
checkout. No shell, no scp, no port-forward, and no way to roll the server back.

## Job retention (2026-07-26)

`deep_jobs` had no retention and had grown to **1.6 GB / 103k rows** — every row
stores the FULL request payload (Stepan's system prompt alone is ~79k chars, and
async transcription parks base64 audio there too), so the nightly dump was
~886 MB of finished work nobody would ever read again. Only 51 rows were
actually live (`pending`).

`job_queue.purge_finished_jobs()` deletes terminal jobs past
`JOB_RETENTION_DAYS` (default **7**), batched at `JOB_RETENTION_BATCH`
(default 5000) so a big first sweep can't hold a long lock — it simply takes
several passes. The dispatcher calls it every `JOB_RETENTION_EVERY_TICKS`
(default 300 ≈ 25 min at the idle poll), Postgres only. Both workers running it
is harmless: the DELETE is idempotent.

Only `done`/`error`/`cancelled` rows with a `completed_at` are eligible — a `pending` or
`running` job is untouchable regardless of age, so nothing can be deleted out
from under the dispatcher or while a caller might still poll it. Verified
against real Postgres before shipping (old done/error deleted; fresh done,
pending and running all kept).

No client change is needed: nothing but the queue itself reads `deep_jobs`, and
callers poll their result within seconds.

Tune per environment with `JOB_RETENTION_DAYS` / `JOB_RETENTION_BATCH` /
`JOB_RETENTION_EVERY_TICKS`.

## Retention

`infra/aibroker-retention.sh` is a nightly host script (owner decision 2026-12-12) that
deletes old rows from the broker database:

- `usage_log` rows older than `RETENTION_DAYS` (default **90**);
- `agent_run_events` older than `RETENTION_DAYS`;
- finished `deep_jobs` (not `pending` or `running`) older than `RETENTION_DAYS`;
- expired `deep_job_files`.

`RETENTION_DAYS` must be a whole number of at least **35**; the script refuses smaller values
because the monthly caps add up the current month's `usage_log` rows. Deleting a `deep_jobs` row
cascades to `agent_runs`, their events and `deep_job_files`.

Unknown media outcomes do not stop this. The script deletes an unknown image or video job's row like any other finished job, because `media_dispatch` has no foreign key to `deep_jobs`. The receipt and its budget hold survive and are resolved from the admin routes without the job row (`job_allows_resolution`, see api.md); the operator needs the job id and project id, from the server log warning, the audit log or the `media_dispatch` table.

Consequence: `GET /v1/usage` and the dashboard show no history older than the retention window.
Caps are unaffected: they read the current day and month and the request counter.

Install on the server (as root):

```
install -m 0755 infra/aibroker-retention.sh /usr/local/bin/aibroker-retention
```

`/etc/cron.d/aibroker-retention`:

```
45 4 * * * root /usr/local/bin/aibroker-retention >> /var/log/aibroker-retention.log 2>&1
```

Before the first real run:

1. Run `aibroker-retention --dry-run`. It prints the row count per rule and deletes nothing.
2. Take a full dump. Keep it in a directory with mode 700 and the file with mode 600:
   ```
   install -d -m 700 /var/backups/aibroker
   umask 077
   docker exec aibroker-postgres pg_dump -U aibroker -Fc aibroker > /var/backups/aibroker/<name>.dump
   ```

To restore a single table from that dump:

```
docker exec -i aibroker-postgres pg_restore -U aibroker -d aibroker --data-only --table=<name> < /var/backups/aibroker/<name>.dump
```

`--data-only` adds rows and does not clear the table first, so empty the table or restore into
a copy before you rely on the result.

The script vacuums with `PARALLEL 0`: parallel vacuum workers do not fit the container's
`/dev/shm` and fail with "No space left on device".

The older host cron job that prunes `done`/`error` `deep_jobs` after 7 days (see "Job retention")
is separate. This script does not replace it.

### Codex sessions

`infra/aibroker-codex-sessions.py` removes old sessions of the Codex worker (owner decision 2026-12-29): 24 hours after
a successful run, 56 hours after any other end (`failed`, `timed_out`, `cancelled`). The time and the outcome come from
the last run of the session in the broker database, not from the date of the file.

Without `--delete` it only counts sessions and MiB per group:

- `due_ok`, `due_failed`: these go;
- `recent`: the time has not come yet;
- `live`: a run of the session is queued, waiting or running;
- `card_open`: the session belongs to an unfinished Office card (`room_tasks` of the Vera database), whose next run may
  continue it;
- `unknown`: the broker has no run of the session (finished jobs are pruned after 7 days). Never touched here.

The script removes only the session file. The rows in the Codex databases stay, as with the older 30-day cleanup.
`codex delete` would remove them too, but it took about two minutes and 1.5 GB of disk reads per session (measured
2026-12-30). Right before each file goes, the script asks both databases about the session again and compares the size
and write time of the file with the listing: a resumed session stays. If either database does not answer, the script
stops. A session that cannot be deleted is reported, the rest goes on, and the exit code is 1.

Set up by hand after the owner agrees, like the other host jobs:

```
install -m 0755 infra/aibroker-codex-sessions.py /usr/local/bin/aibroker-codex-sessions
```

`/etc/cron.d/aibroker-codex-sessions`:

```
15 5 * * * root /usr/bin/flock -n /run/aibroker-codex-sessions.lock /usr/local/bin/aibroker-codex-sessions --delete >> /var/log/aibroker-codex-sessions.log 2>&1
```

### Host cron jobs

The host runs a few jobs outside docker compose (job pruning, log retention, CLI transcript expiry).
They are set up by hand on the server.
A deploy does not install them.
The file `infra/host/cron-jobs.example` is a disabled, comment-only example.

## Graceful shutdown returns in-flight jobs (2026-10-13)

A deploy recreates `aibroker-api`. Before this, a job it was executing stayed
`running` after the SIGTERM with no executor until the 25-minute stale reclaim
(2026-10-13: vision jobs 552804/552805 sat 22 min after a restart).

On a graceful SIGTERM the dispatcher waits up to `JOB_SHUTDOWN_GRACE_S` (default
**5 s**, clamped to a **max of 8 s**, see the budget below) for the jobs it
has in flight. Jobs still running after that are cancelled, and every job this
process claimed and has not finished is returned to the queue by
`release_claimed_jobs()`: `running` → `pending`, `started_at` cleared,
`run_after = now`, `retry_count` unchanged (an operator restart is not a failed
attempt). The release is guarded by the claimed `started_at`, so a job that
finished, or was re-claimed elsewhere, is left alone. Released jobs are picked up
within seconds; each one logs an INFO line `shutdown: job N claim resolved`.

The one exception is a paid call. If the job had sent a paid provider call (paid-tier key, or a free
key on a paid OpenRouter model) that was still in flight, or had answered without the result being
stored, the release also increments `worker_deaths` (the counter of the stale reclaim, see migration
035). Past the per-capability cap (video, image and transcription 2, others `JOB_MAX_RETRIES`) the job
ends in `error` with "gave up after repeated interruptions of a paid call" instead of being released;
a job with `cancel_requested` is not ended this way. A job that never reached a provider, a free-key
call and a paid call that had already failed with an error are not counted, except a timed-out paid image call (`ImagePaidTimeout`): it may still have been billed, so a shutdown that cancels before the job is closed counts it (the job then ends `unknown`, see api.md). Video calls under the
media_dispatch fence follow the receipt rules unchanged.

Shutdown budget (SIGKILL arrives `stop_grace_period` after SIGTERM, so the whole
sequence must fit in it): uvicorn first drains open HTTP requests, capped by
`--timeout-graceful-shutdown 10` (Dockerfile) = **10 s**; then the lifespan gives
the dispatcher **15 s** (`wait_for` in `main.py`: in-flight grace <= 8 s + cancel +
release); 10 + 15 = **25 s** < `stop_grace_period: 30s` (`aibroker-api` in
docker-compose.yml). Without those two settings a long HTTP request would eat the
default 10 s and the container would be killed before the release ran. The release
runs shielded, so the `wait_for` timeout cannot abort it. `aibroker-monitor` runs no
dispatcher and keeps the default.
The 8 s clamp on `JOB_SHUTDOWN_GRACE_S` exists so the grace always ends inside that
15 s dispatcher wait, leaving time for cancel and release.

The 25-minute stale reclaim now covers only hard crashes (SIGKILL, OOM, host loss).

The uvicorn supervisor pings each worker and SIGKILLs one that does not answer in time. The default is
5 s, and a host short of memory misses it: on 2026-12-23 six workers were killed between 12:06 and 15:33
UTC while the container was inside its own memory limit, and jobs 692704 and 692706 stayed `running`
with no executor. `--timeout-worker-healthcheck 30` (Dockerfile) gives a slow but live worker time to
answer. A worker that really hangs is replaced after about 30 s instead of 5 s; one that exits is still
replaced at once.

Residual risk: a paid provider call that completed but whose finish had not
committed within the grace is re-run, so double billing is possible in that
narrow window (the `worker_deaths` cap bounds how often one job can repeat it). Agent jobs are untouched; they are executed by agent workers, not
by this dispatcher.

## Schema migrations

Applied via `psql` directly against the running container — there is no
Alembic. Every file in `infra/sql/migrations/` is idempotent
(`IF NOT EXISTS`), so re-running is safe:

```
ssh hetzner-root
docker exec -i aibroker-postgres psql -U aibroker aibroker \
  < /var/www/aibroker/infra/sql/migrations/010_deep_jobs_payload_hash.sql
```

Apply a migration BEFORE merging the code that depends on it (the deploy
pipeline ships code only). Migration 016 (`016_projects_self_signup.sql`) adds
`projects.total_request_cap`, `total_requests_used`, the self-signup flag column and `signup_ip` (kept as they are for projects from the former public registration; no data change) -
the ORM selects them on every authenticated request, so it MUST be applied before the code lands. `infra/sql/init.sql` mirrors every migration for
fresh-DB bootstrap (enforced by `tests/test_init_sql_mirrors_migrations.py`;
it now includes migration 011, `usage_log.model_served`). Migration 010 (2026-07-16) adds `deep_jobs.payload_hash`
plus the `ix_deep_jobs_dedup` index for in-flight job dedup — the code
degrades to plain inserts (with a logged warning) if it lands first, but
dedup stays off until the migration is applied.

Migration 033 (`033_projects_signup_verification.sql`, 2026-11-21) adds the nullable `projects.signup_verified_at` and `projects.signup_telegram_id` columns, plus a partial index on the latter, for the former Telegram-verified public registration. The registration is removed, but the columns and the index stay (no new migration, no data change), and the ORM selects both columns on every authenticated request. `infra/sql/init.sql` mirrors it too. Existing projects are unaffected: both columns are nullable and stored caps are kept.

**Rollout order for migration 020 (important).** On `master` the dispatcher claims with
`UPDATE … RETURNING *` and builds `DeepJobRow(**row)` after the commit, so once the new columns exist
that code raises `TypeError` on the unknown keys: claimed jobs sit in `running`, are dropped, and only the
25-minute stale reclaim recovers them (burning a retry). Therefore:

1. Deploy PR #76 first (it contains #71: explicit column lists for the claim and the key pick, plus the
   shutdown requeue). It works with and without the new columns.
2. Apply migration 020 (below) and run the post-check. The migration file's own header repeats this
   order and the `psql -v ON_ERROR_STOP=1` invocation.
3. Deploy the branch with the 020 code (`feat/jobs-trace-idempotency-cancel`). It keeps an explicit
   `_JOB_COLUMNS` claim (the same idea as #71; expect a trivial conflict in `services/job_queue.py` when
   rebasing on #76 — keep one explicit list that includes `trace_id, labels, idempotency_key,
   cancel_requested`).

Never apply 020 while plain `master` code is still serving, and never deploy this branch before 020: the
ORM selects every `deep_jobs` column on each poll and claim.

Migration 020 (2026-10-13, job trace / idempotency / cancel) adds four columns to `deep_jobs` —
`trace_id varchar(128)`, `labels jsonb`, `idempotency_key varchar(128)` (all nullable) and
`cancel_requested boolean NOT NULL DEFAULT false` (the ORM model carries the same server default, so
`create_all` / init.sql and raw `INSERT`s that omit it agree with the migration) — plus two partial
indexes: the UNIQUE
`ux_deep_jobs_idempotency (project_id, idempotency_key) WHERE idempotency_key IS NOT NULL` and
`ix_deep_jobs_trace (project_id, trace_id) WHERE trace_id IS NOT NULL`. Purely additive; the new status
value `cancelled` needs no DDL (`deep_jobs.status` is a plain `varchar(20)`, no CHECK or enum).
Apply it after #76 is live and before the 020 code (order above).

```
docker exec -i aibroker-postgres psql -v ON_ERROR_STOP=1 -U aibroker aibroker \
  < /var/www/aibroker/infra/sql/migrations/020_deep_jobs_trace_idempotency.sql
```

Post-check (both rows must show `indisvalid = t`):

```
docker exec -i aibroker-postgres psql -U aibroker aibroker -c \
  "SELECT indexrelid::regclass, indisvalid FROM pg_index WHERE indexrelid IN ('ux_deep_jobs_idempotency'::regclass, 'ix_deep_jobs_trace'::regclass);"
```

- Run it exactly like that (stdin / `-f`, autocommit, `-v ON_ERROR_STOP=1`), **not** with `psql -1` or inside a
  transaction: the two `CREATE INDEX CONCURRENTLY` statements cannot run in one. The file does `RESET lock_timeout`
  before the builds, because the 5 s `lock_timeout` would otherwise abort a `CONCURRENTLY` build and leave an
  INVALID index that `IF NOT EXISTS` skips. `deep_jobs` is moderately large and written
  on every submit/claim/finish, so a plain index build would block those writes; both indexes are partial
  over all-NULL history, so the builds are tiny. If a concurrent build is interrupted it leaves an INVALID
  index that `IF NOT EXISTS` would skip — `DROP INDEX CONCURRENTLY IF EXISTS <name>` and re-run.
- `ADD COLUMN … NOT NULL DEFAULT false` is metadata-only on PostgreSQL 11+ (the stack runs `pgvector/pgvector:pg16`):
  no table rewrite, no long lock; `SET lock_timeout = '5s'` makes the `ALTER`s fail fast instead of queueing
  behind a long transaction. `infra/sql/init.sql` mirrors the columns and indexes.
- **Why the order matters.** With plain `master` code still running, the claim `UPDATE … RETURNING *` returns the
  four new columns (through the transaction-pooling pgbouncer cached prepared statements also fail with
  "cached statement plan is invalid" until the connection is recycled) and `DeepJobRow(**row)` raises on the
  unknown keys after the commit. #76/#71 and this branch name the claimed columns explicitly, so they survive any
  later `ALTER`. After step 3 recreate `api` (the deploy does) so no worker keeps a stale prepared statement.
- **Retention.** `cancelled` rows are pruned with `done`/`error` after `JOB_RETENTION_DAYS`; an
  `Idempotency-Key` therefore lives exactly as long as its job row (see
  [api.md](api.md#idempotency-key-migration-020)).

**Migration 024 (job-list indexes).** Adds `ix_deep_jobs_project_id (project_id, id)` and the GIN index
`ix_deep_jobs_labels_gin (labels jsonb_path_ops)` for `GET /v1/jobs?label.k=v`. Additive, no code ordering
dependency (the endpoint works without them, but scans `labels` row by row per project). Apply like 020:
`psql -v ON_ERROR_STOP=1 -f` (autocommit; both are `CREATE INDEX CONCURRENTLY`, so no write lock on
`deep_jobs`, but each build scans the whole table and the GIN index adds write cost to every insert and
`labels` update). No `lock_timeout` is set because there is no ALTER. An interrupted build leaves an INVALID
index that `IF NOT EXISTS` skips: `DROP INDEX CONCURRENTLY IF EXISTS <name>` and re-run; post-check
`SELECT indexrelid::regclass, indisvalid FROM pg_index WHERE indexrelid IN ('ix_deep_jobs_project_id'::regclass, 'ix_deep_jobs_labels_gin'::regclass);`
must show `t` for both.

Migration 019 (2026-10-13, monthly caps) adds `api_keys.monthly_reset_at DATE` (nullable) and
backfills it once. **Apply it BEFORE deploying this code.** Key selection (`pick_and_reserve`)
references the column on every request, so code that lands first breaks key selection
until the column exists. Operator command:

```
docker exec -i aibroker-postgres psql -U aibroker aibroker \
  < /var/www/aibroker/infra/sql/migrations/019_api_keys_monthly_reset.sql
```

Existing `monthly_cost_used_usd` values were never reset (lifetime sums). The migration
sets `lock_timeout = '5s'` and then backfills, once and idempotently (guard
`monthly_reset_at IS NULL`), every key that has a `monthly_cost_cap_usd`: its counter becomes
the real spend of the current UTC month from `usage_log` (`created_at` is naive UTC), so a
capped key keeps its month-to-date spend. Keys without a monthly cap keep a NULL stamp and
read as 0. `infra/sql/init.sql` mirrors the DDL of 019 only (the backfill is data, not schema).

Migration 036 (`036_agent_runs_executor_project.sql`) adds the nullable `agent_runs.executor_project_key VARCHAR(63)` and the partial unique index `ux_agent_runs_executor_project` (`WHERE executor_project_key IS NOT NULL AND outcome IS NULL`) that lets the database allow only one unfinished agent-executor run per project. The ORM selects every `agent_runs` column, so it MUST be applied BEFORE this code is deployed. Run it with `psql -v ON_ERROR_STOP=1 -f` and NOT inside a transaction (`psql -1`): the index is built `CONCURRENTLY`, which cannot run in a transaction. Post-check that the index is valid (`indisvalid = t`); if a failed build left it invalid, `DROP INDEX CONCURRENTLY IF EXISTS ux_agent_runs_executor_project;` and re-run. The column add is metadata-only, and all existing rows are NULL, so the index build is tiny. `infra/sql/init.sql` mirrors it. Once `infra/install-deploy.sh` has installed the script that brings the gate, a deploy stops with exit 16 while the column or the valid index is missing (see [schema gate](#schema-gate)). Until then the server runs the old script, which checks nothing: the first release of this code depends on the operator alone. Migration 036 is independent of migration 035 of PR #214 (`035_deep_jobs_worker_deaths.sql`, a different table) and applies on top of it.

Migrations 046 (`046_agent_runs_claude_executor_project.sql`) and 047 (`047_drop_agent_runs_executor_project.sql`) let several Codex runs of one project go at once. 046 adds `ux_agent_runs_claude_executor_project`, the same rule as 036 for `agent:claude` only: apply it BEFORE the merge, the deploy stops without it. 047 drops the index of 036: apply it right AFTER the deploy, until then a second Codex run of a project is refused with 409. Both run with `psql -v ON_ERROR_STOP=1`, not in a transaction (`CONCURRENTLY`), change no row and may be repeated. Runs that go or wait for quota during the switch keep their directory. To go back, let the runs end, apply 036 again and deploy the older commit: its schema check asks for that index.

Migration 018 (agent session leases) adds `agent_session_leases`. Apply it BEFORE deploying
code that takes session leases (the agent worker lane); the agent worker itself connects only
through pgbouncer, so it needs no direct Postgres access for this. The owner checklist is in
[agent-runs.md](agent-runs.md#owner-checklist-all-on-the-server-in-the-compose-project-directory).

Migration 015 (2026-10-03, core refactor) adds `usage_log.request_id VARCHAR(64)` and a
partial index `ix_usage_request_id` — the request trace behind the `X-Request-Id`
header. `record_usage` degrades gracefully (drops only the column the live schema lacks,
warns once) if the code lands first, but apply it before deploying so the trail is
recorded from the first request. The index line should be run separately with
`CREATE INDEX CONCURRENTLY` on the live table. Also new, no action needed: setting
`AFFINITY_TTL_S` (default 7200) and Redis keys `aib:raff:*` (route affinity; fail-open).

### Worker-death counter: migration 035

Migration 035 (`035_deep_jobs_worker_deaths.sql`) adds `deep_jobs.worker_deaths INTEGER NOT NULL DEFAULT 0`: the number
of dead-worker reclaims (media parkings by the stale reclaim included, and shutdown releases of an interrupted paid call)
a job has survived. The stale reclaim and the shutdown release compare it, not
`retry_count`, with the per-capability cap. It is additive and idempotent. Apply it BEFORE deploying the code: the ORM
model names the column (`DeepJobRow.worker_deaths`), so job claiming and job reads fail without it.

```
docker exec -i aibroker-postgres psql -v ON_ERROR_STOP=1 -U aibroker aibroker \
  < /var/www/aibroker/infra/sql/migrations/035_deep_jobs_worker_deaths.sql
```

`infra/sql/init.sql` mirrors the DDL.

### Route queues: migrations 039-040 (2026-12-18)

Migration 039 (`039_route_queues.sql`) creates `route_queues` (name, kind, `active_version`, `owner_project_id`: NULL = shared; stored for the console (B2), not enforced in B1).
Migration 040 (`040_route_queue_versions.sql`) creates `route_queue_versions` (one row per version: steps as
JSONB, `deadline_ms`, `max_concurrency`, `json_required`, `data_policy`, status draft / active / retired).
Both are new tables that nothing else reads; both are idempotent. Numbers 036-038 are reserved by open PRs.

Apply 039, then 040, BEFORE deploying the code that reads them. Without the tables a `queue=` submit
for a non-system queue answers 404; the system queues `chat-fast` and `chat-smart` fall back to their
built-in version, so chat keeps working.

```
docker exec -i aibroker-postgres psql -v ON_ERROR_STOP=1 -U aibroker aibroker \
  < /var/www/aibroker/infra/sql/migrations/039_route_queues.sql
docker exec -i aibroker-postgres psql -v ON_ERROR_STOP=1 -U aibroker aibroker \
  < /var/www/aibroker/infra/sql/migrations/040_route_queue_versions.sql
```

`infra/sql/init.sql` mirrors both DDLs. Rollback: deploy the previous code; the tables can stay.

**Setting `ROUTE_QUEUES_ENABLED`** (default `true` since 2026-12-31, `config.py`; both tables are in `infra/sql/required-schema.txt`, so a deploy stops without them). `false` makes `POST /v1/jobs?queue=` answer
`503` and keeps capability calls from reading the tables (they run the built-in system versions; a read error does the same). Leases need no migration: they
live in Redis (`aib:qslot:<name>`) and are per process without it. Set it
in the server `.env` and recreate `api` (`docker-compose.yml` passes it to `api` only; the route queue dispatcher runs there), as for any `.env` change. See
[routing.md](routing.md#route-queues-2026-12-18) for the queue rules. While on, named queues work for any project with the lane's scope.

### Removing the compare page (migration 034)

Migration 034 (`034_drop_compare_tables.sql`) drops `compare_requests` and `compare_results`, the
tables of the removed public `/ask2many` page. It is destructive and is applied by hand, in this order:

(a) BEFORE deploying this code, ideally before merging (a merge to `master` deploys): deactivate
project `model-compare` in the dashboard, so the old page accepts no new questions. Then wait until
this query returns no rows:

```sql
SELECT id, status, created_at FROM deep_jobs WHERE labels->>'page' = 'compare' AND status IN ('pending','running');
```

Reason: the new worker no longer removes command tools from jobs based on the `page=compare` label.
Runs waiting for quota end at their job deadline (7 days by default).

(b) Deploy.

(c) Back up both tables, then apply migration 034 by hand, using the exact commands in the header of
the migration file. The dump contains user prompts and IP addresses: keep it private.

```
docker exec aibroker-postgres pg_dump -U aibroker -t compare_requests -t compare_results \
  aibroker > /root/aibroker-compare-tables.sql
docker exec -i -e PGOPTIONS='-c aibroker.allow_destructive_ddl=on' aibroker-postgres \
  psql -v ON_ERROR_STOP=1 -U aibroker aibroker \
  < /var/www/aibroker/infra/sql/migrations/034_drop_compare_tables.sql
```

(d) Optional: remove the `model-compare` project id from `AGENT_ALLOWED_PROJECT_IDS`. Keep the
project row: its jobs and `usage_log` rows stay.

### Key tier: migration 032 (2026-11-21)

Migration 032 (`032_usage_log_key_tier.sql`) adds the nullable column `usage_log.key_tier VARCHAR(10)`: the tier
(`free`, `paid` or `trial`) of the key that served each attempt, copied from `api_keys.tier` at insert. It is additive,
does not rewrite the table and is not backfilled; old rows stay NULL. Apply it BEFORE deploying the code: the ORM
model maps the column (`UsageLogRow.key_tier`). `record_usage` degrades gracefully if the column is missing (it retries
the insert without it and logs a warning once), but the per-tier data stays empty until the migration is applied:

```
docker exec -i aibroker-postgres psql -v ON_ERROR_STOP=1 -U aibroker aibroker \
  < /var/www/aibroker/infra/sql/migrations/032_usage_log_key_tier.sql
```

`infra/sql/init.sql` mirrors the DDL.

### Job priority: migration 023 (2026-10-21)

Migration 023 (`023_deep_jobs_priority.sql`) adds `deep_jobs.priority SMALLINT NOT NULL DEFAULT 1` (0 = interactive,
1 = batch; every old row and old client is batch). A constant default does not rewrite the table on Postgres 11+.
It also builds `ix_deep_jobs_claim_order (status, priority, created_at)` with `CREATE INDEX CONCURRENTLY` and then
drops `ix_deep_jobs_claimable` (009) with `DROP INDEX CONCURRENTLY`: only the two claim scans (`claim_agent_runs`,
the LLM dispatcher's `_claim_batch`) used it, and both now `ORDER BY priority, created_at` (`run_after` stays a
filter, not an index column). Apply it BEFORE deploying the code (the ORM model names the column; see the
pgbouncer rule below), with `psql -v ON_ERROR_STOP=1` in autocommit (never `psql -1`: CONCURRENTLY cannot run in
a transaction; `lock_timeout` covers only the ALTER and is RESET before the build, as in 020):

```
docker exec -i aibroker-postgres psql -v ON_ERROR_STOP=1 -U aibroker aibroker   < /var/www/aibroker/infra/sql/migrations/023_deep_jobs_priority.sql
```

`infra/sql/init.sql` mirrors the DDL (plain `CREATE INDEX`: it runs on an empty DB). An interrupted build leaves
an INVALID index that `IF NOT EXISTS` skips: `DROP INDEX CONCURRENTLY IF EXISTS ix_deep_jobs_claim_order` and re-run;
post-check `indisvalid = t` in `pg_index`. Mixed-version window: workers from before this change ignore `priority`
(claim by `created_at`, explicit column lists tolerate the new column), so they keep running between the migration and
the deploy but do not honour priority. Rollback: `CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_deep_jobs_claimable ON
deep_jobs (status, run_after, created_at)`, `DROP INDEX CONCURRENTLY IF EXISTS ix_deep_jobs_claim_order`, then drop the column. Set
`AGENT_INTERACTIVE_RESERVE` only after the migration, together with the worker image that reads it.

### Subscription login health: migration 027 (2026-11-11)

Migration 027 (`027_agent_logins.sql`) adds `agent_login_status` and `agent_login_sessions`
(see [subscription-logins.md](subscription-logins.md)). Idempotent; apply as the schema owner
BEFORE the new images start, because the workers write these tables from their first loop:
```sh
docker exec -i aibroker-postgres psql -v ON_ERROR_STOP=1 -U aibroker aibroker   < /var/www/aibroker/infra/sql/migrations/027_agent_logins.sql
```
Default privileges from 013 grant DML to `aibroker_app`. Without the migration a worker logs
`login check failed` every probe and jobs are unaffected.

### Agent access on the dashboard: migration 026 (2026-11-06)

Migration 026 (`026_project_agent_settings.sql`) adds `projects.agent_enabled BOOLEAN NOT NULL DEFAULT FALSE`,
`agent_models` and `agent_accounts` (`JSONB NOT NULL DEFAULT '[]'`); constant defaults, no table rewrite, one
transaction with `lock_timeout = 5s` (on `lock timeout` re-run it, it is idempotent). Apply it BEFORE deploying the
code (the ORM model names the columns):

```
docker exec -i aibroker-postgres psql -v ON_ERROR_STOP=1 -U aibroker aibroker   < /var/www/aibroker/infra/sql/migrations/026_project_agent_settings.sql
```

`infra/sql/init.sql` mirrors the columns. With successful snapshot refreshes, access changes reach API
and workers within 5 s, without a restart. Legacy projects retain env allowlist union and policy fallback.
The current Settings form uses `accounts-v1` and is always enabled for everyone who manages projects in the Broker dashboard; conversion is a separate,
confirmed access change, not part of migration 026. Converted policies override both env gates.
See [agent-runs.md](agent-runs.md#legal--scope-note) and the account-only rollout precautions below.

Rollback is not "deploy old code and drop the columns": those columns may contain the authoritative
access policy, including explicit denials. Block agent requests and access writes, stop/drain workers,
and review an approved replacement policy before any incompatible code rollback. Keep the columns
and stored policies intact. Retiring them is a separate schema/data-removal decision after no reader
or writer depends on them and policy preservation has been verified.

### Account-only policy rollout precautions

This draft needs migration 026's columns but no additional schema migration. It versions the
existing JSON policy with `@accounts-v1`; explicit empty accounts use the reserved `@none` sentinel.
Do not convert projects or change live grants during deployment. Each conversion requires a separate
review and confirmed Settings save, including approval to remove that project's model restrictions.

1. Upgrade every API process and all agent workers, including stopped workers before any later start.
   Verify the deployed policy version and a successful access-snapshot load in each serving process.
   A new process refuses all agent access until its first successful load; subsequent failures retain
   its last good snapshot. The upgrade is not an automatic fleet-version check, so verify it yourself.
2. Review and confirm each project's account selection separately. Successful refreshes propagate the
   saved policy to other processes within `REFRESH_S` (5 s); the saving process refreshes immediately.
   Do not claim instantaneous fleet-wide revocation.

**Stale forms versus mixed versions.** The upgraded `dash_project_agent` takes
`SELECT FOR UPDATE` before reading the project marker in both save modes. Concurrent legacy saves
therefore either commit before conversion or see its marker and fail without overwriting it.
This does not protect against an old API binary: it ignores the new fields and marker check and can
erase `@accounts-v1`, reopening env fallback. Old workers can also act on an unloaded/stale snapshot;
they lack the new startup gate. A refreshed old process rejects the unknown marker only after loading
the converted row, with nonempty accounts (including `@none` for empty selection). Never rewrite
that sentinel to `[]`. Mixed versions are an access-control hazard, not only an availability issue;
do not permit old APIs to serve the form or write access, or old workers to serve converted projects.

**Rollback.** Turning the flag off locks account-only editing but leaves converted policy enforced.
Before any incompatible binary rollback, block agent requests and dashboard access writes,
stop/drain all agent workers, and obtain approval for a safe replacement policy. Do not serve
account-only projects with old code. Keep the marker, sentinel and migration 026 columns intact
until the replacement is approved and verified; clearing or dropping them can restore env access.

Documentation review under `CLAUDE.md`, the fresh-fetch docs gate, full quality gates and deployment
approval remain required. `tests/test_account_policy_concurrency.py` exercises the PostgreSQL row lock
and stale-form rejection for selected-account and empty-deny conversions. These cases skip SQLite;
a local skip or the unit assertion of `with_for_update=True` is not a PostgreSQL concurrency pass.
Run them in the isolated `*_test` PostgreSQL CI database before accepting the change. This draft's
local check skipped them, and browser visual acceptance remains unverified because the browser did
not load the UI. Offline tests establish neither live account availability nor production execution.

### Agent file bytes in a table: migration 025 (2026-10-22)

Measured 2026-10-22: `deep_jobs` TOAST 1.44 GB, of which `result_meta.files[].content_b64` is ~706 MB of base64 PNG
(278 files, avg ~2 MB, max 2.9 MB; every inline file is a PNG, the only other files are `.txt` without content);
pglz does not compress it (733 vs 723 MB). Migration 025 (`025_deep_job_files.sql`) creates `deep_job_files`
(`job_id` FK -> `deep_jobs` ON DELETE CASCADE, `idx`, `sha256`, `mime`, `size`, `expires_at`, `data BYTEA`,
`STORAGE EXTERNAL`): additive, one new table, nothing existing is touched, no data is moved or deleted. Locking: the foreign key makes
`CREATE TABLE` take `SHARE ROW EXCLUSIVE` on `deep_jobs` for the duration of the transaction (milliseconds), so writes
to `deep_jobs` (submit, claim, finish) briefly wait; reads do not. The file is one transaction (`BEGIN` ... `COMMIT`)
with `SET LOCAL lock_timeout = '5s'` and `statement_timeout = '60s'`: if a long `deep_jobs` transaction holds the
table it fails with `lock timeout` and applies nothing - run it again a minute later (it is idempotent,
`IF NOT EXISTS`); never raise the timeout to force it.
Retention is unchanged (7 days; the cascade removes the bytes with the job).

Honest expectation: the raw bytes are ~25% smaller than their base64 (3/4), and pglz is no longer run on PNG.
That is ~25% of the base64 payload of the NEW files only, not 25% of the database.

Since 2026-12-31 there is no setting for it (`AGENT_FILES_IN_TABLE` is gone): `store_files` writes images and any file
over 384 KB to the table, smaller text-like files stay inline. The migration is in `infra/sql/required-schema.txt`, so
a deploy stops when the table is missing. Inline rows of older jobs are still served.

Rollback: the code before this change reads both formats, so a plain revert is safe.

Notes. (a) Only PNG was measured (100% of inline content); jpeg/webp/gif are an assumption (codecs are already
compressed), pdf/zip/gz are deliberately left inline (a PDF can be uncompressed). (b) After a full code revert the old
reader would also pass the internal key `content_ref` through to clients for such jobs. (c) `deep_jobs` TOAST does not
shrink physically: freed space is reused after retention, and the files only shrink with `VACUUM FULL` (separate
decision, takes an exclusive lock). (d) `SET LOCAL` timeouts end with the
transaction, which is the same effect as `SET` + `RESET` in 020/022/023.

Verify (still to be measured live): `pg_total_relation_size('deep_job_files')` against the growth of
`pg_total_relation_size('deep_jobs')` over 24 h, and a `GET /v1/agent/runs/{id}` of a new job returning the PNG.

### Clearing expired agent file bytes (opt-in tool, Room #4040)

`aibroker.scripts.clear_expired_files` clears the CONTENT of already-expired inline files: for `agent:*` jobs in a
terminal status, each `result_meta.files[i]` with inline `content_b64` and `expires_at` strictly before the cutoff
becomes `content_b64: null, expired: true` - the same JSON the API already serves after expiry (`GET /v1/agent/runs/{id}`,
`GET /v1/jobs/{id}` do not change; only JSON key order inside the file object may differ). Jobs, `request`, `result_text`,
usage, traces and every other key are kept. `deep_job_files` rows are NOT touched (only counted in the report).
Nothing schedules it: it runs only when an operator starts it. No retention change, no `VACUUM`.

```
docker exec aibroker-api python -m aibroker.scripts.clear_expired_files                 # dry-run (default), writes nothing
docker exec aibroker-api python -m aibroker.scripts.clear_expired_files --cutoff 2026-10-23T10:00:00Z   # dry-run at a fixed cutoff
# execute: same cutoff as the dry-run you reviewed, and the exact confirmation string
docker exec aibroker-api python -m aibroker.scripts.clear_expired_files --execute     --cutoff 2026-10-23T10:00:00Z --confirm CLEAR-EXPIRED-2026-10-23T10:00:00Z
```

- Cutoff: UTC, whole seconds, never in the future. Default (dry-run only) is now minus `--margin-seconds` (300), so a
  file inside its live window is never touched. `--execute` refuses without an explicit `--cutoff` and the exact
  `--confirm`. Expiry is compared as the API does (ISO string compare, `COLLATE "C"`); a file without a well-formed
  `expires_at` is skipped and reported.
- Batches of `--batch-size` jobs (20), one transaction each with `SET LOCAL lock_timeout '2s'`, `statement_timeout '30s'`;
  rows are locked `FOR UPDATE SKIP LOCKED` (a job a writer holds is skipped and cleared by the next run), the rewrite is
  one SQL `UPDATE` with jsonb functions (no JSON passes through Python). A batch that hits a timeout rolls back alone, is
  counted as failed and the exit code is 1. Idempotent: a second run clears 0. The dry-run runs in a `READ ONLY` transaction.
- The report logs cutoff, jobs scanned, jobs/files/base64 bytes to clear and cleared, skipped (not expired, no
  `expires_at`, files already in `deep_job_files`), the breakdown by project and capability, and the `deep_job_files`
  count / `sum(size)` / expired.
- NOT reversible from the database: after clearing, the bytes exist only in the daily `aibroker` dumps (3 days on the
  server, 60 days on the NAS). The physical size of `deep_jobs` does not shrink (freed TOAST space is reused; only
  `VACUUM FULL` returns it, which is a separate decision with an exclusive lock).

### Migrations vs pgbouncer prepared statements (2026-10-13)

Incident 2026-10-13, 09:29-09:39 UTC: migration 019 (`ALTER TABLE api_keys ADD COLUMN`)
made the API fail repeatedly with `InvalidCachedStatementError`. Jobs were requeued (none
lost) until the idle pgbouncer server backends were terminated.

- **Why.** pgbouncer runs in transaction pooling mode (`max_prepared_statements=500`) and keeps
  server-side prepared statements keyed by query text. After `ADD COLUMN`, a `RETURNING *` or
  `SELECT *` statement changes its result type; Postgres cannot re-plan it, and re-preparing
  from the client reaches the same stale server statement.
- **Rule.** No star projections (`RETURNING *`, `SELECT *`) in raw SQL on application tables.
  Column lists are built from the ORM model (`Model.__table__.columns`); see
  [conventions.md](conventions.md#sqlalchemy). Guarded by `tests/test_stale_statement.py`
  (allowlist: CTE reads in `routes/dashboard_requests.py`).
- **Consequence.** A column present in the model but not yet migrated makes those queries
  fail, so migrations ALWAYS run before the code deploy.
- **Safety net.** `retry_stale_statement` (`db/resilience.py`, matcher `is_stale_statement_error`)
  retries once in a fresh transaction on `InvalidCachedStatementError` (key pick, job claim,
  job finish) and logs one WARNING. It is a safety net for direct connections only: behind
  pgbouncer the server statement is reused by query text, so the retry probably does not help.
  Under pgbouncer the explicit column lists are the fix, plus the operator step below after
  DDL. It does not replace the migration order.
- **`ALTER COLUMN ... TYPE`.** On a column that is in a listed query, the query text stays the
  same but the result type changes, so explicit column lists do not protect it. It needs the
  operator step below (terminate idle pgbouncer backends) right after the migration.
  `DROP COLUMN` follows expand/contract: first deploy code that no longer lists the column,
  then drop it.
- **Operator step after DDL on a hot table.** From the postgres container, terminate only idle
  pgbouncer server backends:

  ```sql
  SELECT pg_terminate_backend(pid) FROM pg_stat_activity
  WHERE datname='aibroker' AND usename='aibroker'
    AND client_addr='<pgbouncer container IP>' AND state='idle';
  ```

  No API restart is needed; a restart does not help, because the stale statements live in
  pgbouncer's server connections. Do not read the postgres admin password for pgbouncer's console.

## Agent runs: legacy env setup and effective access

Since 2026-12-30 the dashboard is the sole source of project admission and model/account grants.
The current account-only Settings form requires the "confirm account access" checkbox.
Existing dashboard policy is preserved until a confirmed save. Explicit disable or no accounts
selected refuses access. Before deploying this change, migrate any required env-only grants into
the project's approved dashboard settings; do not broaden another project's access.

`AGENT_ALLOWED_PROJECT_IDS` and `AGENT_PROJECT_POLICY` are no longer runtime grants. Historical
setup example: `AGENT_PROJECT_POLICY='{"11": {"models": ["claude-sonnet-5-5"], "accounts": ["owner"]}}'`.
Every mode fails closed until the first access snapshot; later refresh failures retain the last
good snapshot. See [agent access rules](agent-runs.md#legal--scope-note) for policy and error codes.

Subscription model admission uses the catalog, without a second verified/canary/attested list.
Provider switches, scopes, account policy, repository bindings, budgets, quotas and billing guards
remain effective. Check that the deployed `AGENT_TOOL_WAIT_S` is at least 300 seconds; the code
default is 300 seconds, but an existing environment override remains authoritative.

The approved internal RPC uses `agent_claude_rpc` and `agent_codex_rpc` named
volumes. The ordinary deploy recreates the API with both mounts, and the agent
workers (`agent-worker`, `agent-worker-claude2`, `agent-worker-codex`) are rebuilt by the same deploy and
recreated only if running (see "Agent workers in every deploy"). The volumes contain only `worker.sock`, owned by
uid 10001 with directory mode `0700` and socket mode `0600`. Do not mount CLI
auth volumes into API. No new Docker network, host port, capability, or sandbox
relaxation is required.

## Agent worker sizing (2026-10-13)

| service | cpus | mem_limit | pids_limit | workspaces tmpfs |
|---|---|---|---|---|
| `agent-worker` (Claude) | 1 | 1g | 256 | unchanged |
| `agent-worker-codex` | 3 | 3g | 768 | 1024m (was 512m) |
| `agent-opencode` | 2 | 1280m | 384 | 384m (`/scratch`, all tasks) |

`AGENT_CONCURRENCY_CODEX` (`.env`; code default and compose default `1`, production plan `7`)
sets parallel Codex runs per container. The Codex container has `cpu_shares: 256` (default 1024): on a busy host
the API, the databases and Office get the processor first, on an idle one Codex may still take 3 cores. The Codex limits above are sized for 7 (measured 2026-10-14 at 4 parallel: peak 174% CPU,
665 MiB, 184 pids, i.e. ~0.45 core and ~46 pids per run on average; CPU is the limit, so 3 of the
host's 4 cores go to Codex and ~1 stays for api/postgres/neighbours. Earlier, one run peaked at about
+140 MiB RSS over a 187 MiB idle worker, about 50 pids, about one core; the host has 4 vCPU and
~3.2 GB available). Raise it only
after reading the auth-refresh guard in `agent-runs.md`: when `last_refresh` in the Codex
`auth.json` is older than 4 days (or unreadable), Codex start-ups are serialized by a short
`__codex_auth__` lease, held until the first completed model event, so that two processes should not
rotate the refresh token at once (the exact refresh timing inside Codex is UNVERIFIED); otherwise
runs are fully parallel. A two-run live canary is still worth doing as a smoke test.

`AGENT_CONCURRENCY_OPENCODE` (`.env`, 1 to 3, default 3) sets how many OpenCode tasks run at a time, for all web workers together. The container takes at most three (`RUNS_MAX`). See [opencode-login.md](opencode-login.md#running-a-task).

## Subscription-first chat lanes (2026-11-26)

`SUBSCRIPTION_PRIMARY` (`config.py`, default `"{}"` = off) lists the projects whose chat lanes try a subscription first (`"model"`, or an ordered `"models"` list of codex-sub and/or claude-sub models; the first that can serve takes the job). Value: JSON `{"<project id>": {"model": "codex-sub/<verified model>", "capabilities": ["chat:smart"]}}`. Only the lanes listed in [routing.md](routing.md#subscription-first-chat-lanes-2026-11-26) are allowed, never `chat:deep`. Invalid JSON logs one error per raw value (parsed once and cached) and turns the feature off. Each entry may also set `max_concurrent` (the project's share of the codex lane, default 2) and `queue_timeout_s` (how long a handed-off run may wait for a codex slot before the API fallback, default 20). A handoff also needs all of these, otherwise the job goes straight to the API walk with a warning:

- `AGENT_SUBSCRIPTION_CODEX_ENABLED=true`;
- the model in the subscription catalog;
- the project enabled on the dashboard, with scope `llm:agent` and subscription account access granted to it;
- `AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF=true` (the billing gate; the `api` service reads it for the handoff too);
- the codex login is not reported logged out in `agent_login_status`, and the account has no active quota or account-down pause (both checked per job, see [routing.md](routing.md#subscription-first-chat-lanes-2026-11-26)).

Capacity: the codex lane is shared, with concurrency `AGENT_CONCURRENCY_CODEX` (10 on prod). A run takes about 13 to 29 s (p50).

Lane share: `max_concurrent` (default 2) caps how many of a project's subscription-first runs may be queued or running in the codex lane. At the cap the job goes straight to the API walk and the log says `lane share full`. vera (project 2) uses the default 2 of the 10 slots. The other projects' observed 7-day peak was 8 concurrent codex runs (project 21 up to 8, project 7 at 1), so vera takes the remaining 2 slots, which the others never used even at their peak. Two slots at about 4 runs/min each is about 8 jobs/min (about 480/h), against vera's roughly 50/h average; bursts of up to about 64/min overflow straight to Gemini.

Slot wait: `queue_timeout_s` (default 20) is how long a handed-off run may stay `pending` without a codex worker slot before `expire_overdue()` times it out and the job goes back to the API walk. `expire_overdue()` runs every 5 s in the LLM dispatcher loop (`_sweep_subscription_first`), works with no agent worker alive, runs even while `SUBSCRIPTION_PRIMARY` is empty, and acts only on pending subscription-first `agent:codex` rows of any project. A job whose project was removed from `SUBSCRIPTION_PRIMARY` uses the default 20 s. Worst case before the Gemini fallback starts: about `queue_timeout_s` + up to ~10 s (sweep every 5 s, dispatcher idle up to ~5 s), i.e. about 20-30 s with the default 20 s. A pending run of an inactive or missing project is not sent back: it ends with `project_disabled` instead.

Baseline before vera's Sol traffic (2026-11-19 to 2026-11-26 16:16 UTC): codex queue wait for project 21 p50 22.7 s, p95 133.3 s; project 7 p50 0.0 s, p95 0.1 s; projects 11, 12 and 13 had no codex runs.

What to watch: the info log `job N: codex-sub/gpt-6.1-sol lane share full (2) - straight to the API walk` (vera's share is saturated; expected in bursts, but sustained counts mean the share is too small, so check the other projects' codex queue waits before raising it), and the warning `subscription-first: N pending run(s) got no codex slot in time - back to the API walk` (a handed-off run waited longer than `queue_timeout_s`: the lane is saturated or its worker is down).

Activation for vera (project 2) on prod, all chat lanes (owner decision 2026-11-27: Sol first for every chat lane):

1. Confirm `codex-sub/gpt-6.1-sol` is in the subscription catalog and `AGENT_SUBSCRIPTION_CODEX_ENABLED=true`.
2. Enable project 2 on the dashboard and select its approved subscription account.
3. Grant scope `llm:agent` to project 2.
4. Set `AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF=true` in the server `.env` (the same value the codex worker uses). `docker-compose.yml` passes it to the `api` service as well as `agent-worker-codex`; the `api` container must be recreated on deploy so it reads the value.
5. Set `SUBSCRIPTION_PRIMARY={"2":{"model":"codex-sub/gpt-6.1-sol","capabilities":["chat:fast","chat:smart","chat:sales","chat:code","chat:edit","structured","prefilter","translate"],"max_concurrent":2,"queue_timeout_s":20}}` in the server `.env`, then recreate the services that read it, as for any `.env` change.

Rollback: set `SUBSCRIPTION_PRIMARY={}` and recreate the same services. A handed-off run that a codex worker has claimed finishes there, or falls back to the API walk if it fails. One still `pending` after the default 20 s goes back to the API walk, unless its project is inactive or missing: then it ends with `project_disabled`. The fallback is recorded on each job.

## Quota failover (AGENT_QUOTA_FAILOVER)

`AGENT_QUOTA_FAILOVER` (`config.py`; on by default since 2026-12-31: `{"*":{"codex-sub":"claude-sub/claude-sonnet-5-5"}}`,
so every project moves from Codex to Claude at a usage limit) lets a queued `/v1/jobs` subscription run
whose account is out of quota move to the other subscription provider (`codex-sub` <-> `claude-sub`)
when an account there has quota. Rules and guarantees: [agent-runs.md](agent-runs.md#quota-failover).
Keys are project ids, or `"*"` for all projects; a project's own entry replaces `"*"`. Malformed JSON
logs one error and turns it off.

Nothing has to be set for that. To choose other models or the opposite direction, set it in the server `.env` and recreate `api`
(compose passes `default` when it is unset):

```
AGENT_QUOTA_FAILOVER={"21":{"codex-sub":"claude-sub/claude-haiku-5-5"}}
```

Set it on `api`, not the agent workers: the LLM dispatcher runs the sweep (`_sweep_quota_failover`,
every 10 s), and the agent workers' DB role cannot rewrite a run's capability, account or model.

Prerequisites, all needed on the target route:
- the target model is in `AGENT_SUBSCRIPTION_VERIFIED_MODELS`, and its provider is enabled
  (`AGENT_SUBSCRIPTION_CODEX_ENABLED=true` for `codex-sub`);
- the project's agent policy allows the target provider's accounts (`llm:agent` and the account list);
- paid continuation is confirmed off for the target login (`AGENT_PAID_CONTINUATION_VERIFIED_OFF` for `owner`,
  `AGENT_CLAUDE2_PAID_CONTINUATION_VERIFIED_OFF` for `claude-2`, the Codex flag for `codex-sub`), as the `api` container sees it;
- client tools are accepted on the target model (the tools gate), and image input is verified there;
- at least one target-provider account has a login reported OK and no quota pause. With login probes
  off (`AGENT_LOGIN_ENABLED=false`), a run of that capability must have completed on the account within
  6 h (`POOL_PROOF_WINDOW`); otherwise the account is not a target.

Rollback: set `AGENT_QUOTA_FAILOVER={}` and recreate `api`. Runs already moved keep their new route;
they are not moved back.

## chat:batch settings and reroute (2026-12-18)

Settings (`config.py`, server `.env`; recreate the `api` and agent worker services after a change, as for any `.env` change):

- `CHAT_BATCH_SUBSCRIPTION_MODELS` (JSON list, default `"[]"` = API walk only): the subscription order for the chat:batch lane when a project's `SUBSCRIPTION_PRIMARY` entry does not list the lane, e.g. `["codex-sub/gpt-6.1-sol","claude-sub/claude-sonnet-5-5"]`. Each model still needs its route enabled, its verified-model entry and its account's billing gate (`AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF` or `AGENT_PAID_CONTINUATION_VERIFIED_OFF`). Invalid JSON logs one error and the lane goes straight to the API walk.
- `CHAT_BATCH_MAX_CONCURRENT` (default 2): the project's share of each subscription lane for chat:batch (`max_concurrent`).
- `CHAT_BATCH_SLOT_WAIT_S` (default 600): how long a job may be deferred (`subscription_lane_full`) while every usable subscription's share is full, before the API walk.

Reroute of jobs already queued (operator, inside the api container). `python -m aibroker.scripts.reroute_to_batch --project 21` is a dry run: it prints counts and job ids only, never prompt text. `--apply` writes, and `--max-tokens` (default 8192) sets the API `max_tokens` of the moved jobs, since a subscription route forced 1024. The script function `reroute()` moves a project's jobs that are still `pending`, are `agent:codex` or `agent:claude`, and have no client tools, no attachments and no subscription-first mark. Each job keeps its id and becomes `chat:batch` in place; its request is one user message built by `batch_request()` from the stored agent prompt and the original `response_format`, with `retry_count` 0, priority `batch`, `result_meta.lane_since` (the batch slot wait counts from the move) and `agent_runs.quota_waits` 0. The temperature is `client_job.temperature` (stored at submit since 2026-12-19; older jobs get the default). An explicit `key_tier` of the client (`client_job.key_tier`, stored at submit since 2026-12-19 when not `auto`) is kept in the moved request: `free` never reaches the paid key, and any explicit tier keeps the job off the subscription leg. Project, `idempotency_key`, `payload_hash`, `trace_id` and `labels` do not change; the project's `$` cap applies to the API walk as for any job. The move re-reads the job under a row lock (`SELECT ... FOR UPDATE`, same project, still `pending`, no cancel requested), builds the request from that current row, and the UPDATE repeats the same conditions, so a claim, a cancel or a changed request between the steps leaves the job where it is. Run the dry run, check the counts, then `--apply`. Submit rules for the lane (400 on tools, tool history, non-text parts or a `model` pin) are `text_only_problem` in `providers/job_contract.py`; see [api.md](api.md#capabilities-for-v1jobs).

## Subscription live-test evidence (2026-10-13)

`AGENT_SUBSCRIPTION_TESTED_MODELS` is read by the `api` service only (not the workers). It is a JSON
object from catalog id to evidence, e.g.
`AGENT_SUBSCRIPTION_TESTED_MODELS='{"codex-sub/gpt-6.1-sol":{"text":552530,"tools":552530,"vision":"attachment:552738"},"codex-sub/gpt-6-luna":{"text":551107},"claude-sub/claude-sonnet-5-5":{"text":548175}}'`.
Evidence strings are capped at 200 chars and an entry at 16 keys. It only
feeds `tested` and `evidence` on `GET /v1/models`; it never enables a model, which remains
`AGENT_SUBSCRIPTION_VERIFIED_MODELS`. Empty or unset means `{}`. Malformed JSON or a non-object logs
an ERROR and is treated as empty; the subscription catalog is unaffected. Unknown ids and invalid
entries are logged as warnings and skipped.

## Redis container (2026-07-16)

`docker-compose.yml` now includes `aibroker-redis` (`redis:7-alpine`) —
shared selector state (cache-affinity + saturation verdicts) across the two
uvicorn workers / future nodes. **No ops action needed**: the next
`docker compose up -d` creates it, and `REDIS_URL` is wired into `api` and
`monitor` by compose itself (nothing to add to `.env`).

Cache semantics on purpose: `--save ""` (no persistence, nothing to back
up), 64 MB `allkeys-lru` cap, no published ports (compose-network only).
If the container is down the app fails open to its old in-process behaviour
— worst case a slightly colder provider prompt-cache, never an outage.

## Deploy entrypoint (versioned since 2026-09-02)

`infra/aibroker-deploy.sh` is the restricted entrypoint pinned in root's
`authorized_keys` (`command="/usr/local/bin/aibroker-deploy"`), so a deploy key
can run that and nothing else. It used to exist ONLY on the server, unversioned
and unreviewed; it now lives in the repo and is installed with
`bash /var/www/aibroker/infra/install-deploy.sh` (which keeps a timestamped
backup and refuses to install a script that fails `bash -n`).

Installing is deliberately NOT part of the deploy: a deploy must not rewrite
the entrypoint currently executing it. CI does not install it either. The server
runs the INSTALLED copy, so a change to `infra/aibroker-deploy.sh` takes effect
only after an operator runs `infra/install-deploy.sh` on the server.

### Deployed commit and image digests

Protocol 2 accepts a 40-character lowercase commit followed by two exact `sha256:` digests.
The installed wrapper handles the literal `aibroker-deploy-image-protocol` probe without starting
a release. It never evaluates the command. A SHA-only command keeps the legacy build path during
the installer transition. The current workflow uses only protocol 2. The wrapper then:

- takes the lock `.git/aibroker-deploy.lock` (flock), waiting up to 300 s;
- refuses a commit that is not on `origin/master`;
- refuses a commit that does not contain the server checkout's HEAD (no moving backwards);
- requires Compose to use the local aliases for API, monitor and the supported agent services
  (its preflight invokes `python3` to check the Compose service map);
- pulls the exact GHCR digests, verifies their OCI revision label equals the requested SHA,
  and reserves the existing image IDs before switching the checkout;
- deploys those IDs without a Compose build or additional Compose pulls and verifies the running
  containers' IDs before printing `deployed-sha` and `deployed-images`.

GHCR references are `ghcr.io/zapleoceo/aibroker-api@<digest>` and
`ghcr.io/zapleoceo/aibroker-agent-worker@<digest>`. A SHA tag is for discovery; it does not
authorize a deployment. The image job alone requests `packages: write` for its GitHub token,
and does not receive the deployment key. Package visibility and deployment-host pull access
must be verified by the operator. The wrapper does not log in or install credentials.
Postgres, Redis and PgBouncer are not pulled. The separate opt-in OpenCode image procedure is
unchanged; an extra active Compose build fails image preflight.

Exit codes (existing 11 and 12 are unchanged):

| Exit | Meaning |
|---|---|
| 2 | malformed commit id or image digest command |
| 11 | health gate failed |
| 12 | drift gate failed |
| 13 | commit is not on `origin/master` |
| 14 | server HEAD is not contained in the requested commit (refuses to go backwards) |
| 15 | another deploy still holds the lock after 300 s |
| 16 | schema gate (only once `install-deploy.sh` installed it): a required column, index or function is missing or invalid, or the database did not answer |
| 17 | compose gate: the target's compose files do not work with the server's `.env` (a required variable or a file is missing), or `COMPOSE_FILE` names a file the gate cannot read; the message says which and why |
| 18 | the agent workers were not updated: no confirmed zero of executor runs. The other services are new. Re-run the job |
| 19 | image preflight failed (Compose aliases, three failed pulls, wrong OCI revision, or no consistent rollback image). The checkout and running containers did not change |

Codes 15, 16, 18, 19, a lost connection (255) and a job that never reached the server are not the fault of the
change. For them the job runs a step titled `Правка ни при чём: <reason>`, and auto-release repeats the deploy every
15 minutes and returns the card after 2 hours instead of reverting the merge. Every other code counts as a broken
change. The Telegram alert about such a stop goes out once.

Vera's deploy on the same host prunes images. Before each pull the script waits until `/var/lock/vera3-deploy.lock`
is free (up to 600 s, without holding it) and pulls up to three times: a prune can remove a layer that is being unpacked.

Out-of-order deploys, and manual re-runs of an old workflow run, cannot roll the
server back: they fail red and the `notify-failure` alert fires. Re-deploying the
same commit is allowed. A re-run of a run created before this change sends no commit
id and is refused (exit 2).

**One-time rollout.** The operator installs the reviewed `infra/aibroker-deploy.sh`
using the existing `infra/install-deploy.sh` from the same reviewed tree, confirms protocol
2, and sets repository variable `AIBROKER_DEPLOY_IMAGE_PROTOCOL=2`. The workflow stops before
SSH while that variable is absent and stops before deployment if the installed wrapper does not
answer the probe. The SSH key, forced-command path and server permissions stay as before.
After confirming host access to both GHCR packages, re-run the latest eligible release.

**Manual run on the server** (same checks, same lock):

```
SSH_ORIGINAL_COMMAND="<full 40-hex sha> <api sha256:digest> <worker sha256:digest>" /usr/local/bin/aibroker-deploy
```

**Intentional rollback.** The normal way is a revert commit on `master`, which moves
forward. Moving the server backwards is a deliberate manual action on the server only;
the automated deploy never does it. If someone runs `git pull` or commits by hand in
the server checkout, deploys of older or diverged commits are refused (exit 14) until
the deployed commit contains that HEAD. Do not leave hand-made commits in the checkout.

### Legacy build cache cleanup

Only a deliberate SHA-only legacy invocation builds on the server and runs
`/var/www/vera3/infra/deploy_cleanup.sh`, the shared cleanup of this machine. With less
than 15 GB free it deletes unused build cache older than 2 hours, with less than 9 GB also older than 20 minutes, and
keeps 4 GB. While Vera is being deployed it deletes nothing. A failed cleanup does not stop the deploy.

### Return of the previous version

If anything fails after the checkout moved (`up`, drift gate, health gate), the script puts the
previous version back before it ends: `git reset --hard` to the commit the server had, the previous
images (kept as `aibroker-api:previous` and `aibroker-agent-worker:previous`), `up -d --no-build --pull never`, and
the same health gate. Workers go back only if they were already replaced, after up to 5 minutes for executor
runs. The exit code stays that of the failure, so the run is red.

- `returned-sha: <sha>` in the log: production is healthy on the previous version.
- `RETURN to <sha> FAILED`: check the server.
- Protocol 2 preserves the previous aliases on success and refuses to switch if it cannot prepare a rollback.
  A legacy SHA-only invocation still reports when no previous version is available.
- Exit 18 (only the workers wait for a re-run) returns nothing.
- The database is never rolled back: migrations here are an operator step and only move forward.

The bad commit stays on `master`, and the next deploy would ship it again. The run's summary and the Telegram
alert name the command: `git revert -m 1 <sha>`, through a PR. Like every change of the script, the return works
only after `infra/install-deploy.sh` ran on the server.

### Schema gate

`infra/sql/required-schema.txt` lists the columns, indexes and functions the code of that commit cannot run
without, each with its migration. The script reads the file from the commit it is about to deploy and
asks the database BEFORE `git reset`, the build and any `up`. A missing entry, an INVALID index, an
unreadable line or a database error ends the deploy with exit 16: the checkout and all containers
stay as they were. It prints the command that applies the migration and never runs it. For an INVALID
index it first prints the `DROP INDEX CONCURRENTLY` for it, because `IF NOT EXISTS` in the migration
skips an index that exists. After the operator applied it, re-run the failed deploy job. A commit without the file is not checked; a git
error while looking for it ends the deploy with exit 16 too. Add a
line to the file with every migration that must land before its code. The list starts at migration 035
and is not a complete schema; its header says what is left out.

Limits:
- An index is checked by name, table, validity and (kind `unique_index`) uniqueness. Its columns and
  its `WHERE` are not compared: a wrong index made by hand under the right name passes.
- A column is checked by name only, not by type or default.
- A function is checked by exact signature, `SECURITY DEFINER`, `search_path = pg_catalog, pg_temp`, no EXECUTE for
  PUBLIC and, where the role `aibroker_agent` exists, EXECUTE for it. Its body is not compared.
- If a listed table does not exist at all, the script names the table and prints no command: migration
  036 needs `agent_runs` from 017, so the older migrations go first, in number order.
- New server: the gate needs a running database, and `up` comes after it. Start Postgres first with
  `docker compose up -d --wait postgres` in the checkout. An empty volume gets its schema from
  `infra/sql/init.sql` of that checkout; what a newer target needs on top, the gate then names.

Like every change of the script, the gate works only after `infra/install-deploy.sh` ran on the
server. Until then the old copy deploys without this check.

**Compose gate.** Before `git reset` the script also lets `docker compose config --quiet` read the TARGET's compose files, the
ones `COMPOSE_FILE` in the server's `.env` names, with that `.env`. A variable written as `${NAME:?...}` that is not set ends
the deploy with exit 17 while the checkout and all containers are still the old ones; without the gate the first
`docker compose` call would fail after the checkout moved. The output names the variable, never a value. The gate starts nothing and works
only after `infra/install-deploy.sh` installed it.

- Every file in `COMPOSE_FILE` must be in the target commit, at the top of the repository, and be named `docker-compose*.yml` or
  `docker-compose*.yaml`. A file in a subdirectory, with another name, or one that exists only on the server (untracked) ends
  the deploy with exit 17 and its own message: commit the file or take it out of `COMPOSE_FILE`.
- With `COMPOSE_FILE` unset or empty, compose also loads `docker-compose.override.yml` (or `.yaml`), so the gate reads it too: the
  target's own, or an untracked one on the server.

**Release order for the change that brings this gate (migration 036).** The merge deploys at once, and the
script installed on the server at that moment is the old one. So the migration goes first:

1. On the server, with `SHA` = the full commit id of the reviewed pull request head:

   ```
   git -C /var/www/aibroker fetch origin "$SHA"
   git -C /var/www/aibroker show "$SHA":infra/sql/migrations/036_agent_runs_executor_project.sql \
     | docker exec -i aibroker-postgres psql -v ON_ERROR_STOP=1 -U aibroker aibroker
   ```

   Only a `fetch`: do not check anything out. The running code ignores the new column.
2. Verify, on the same server:

   ```
   docker exec -i aibroker-postgres psql -v ON_ERROR_STOP=1 -U aibroker aibroker <<'SQL'
   SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = 'public'
     AND (table_name, column_name) IN (('deep_jobs', 'worker_deaths'),
       ('agent_runs', 'executor_project_key'), ('agent_login_status', 'model_discovery_at'),
       ('agent_login_status', 'model_discovery'), ('agent_login_status', 'quota_reading'));
   SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass('ux_agent_runs_executor_project');
   SQL
   ```

   Five column rows and `indisvalid = t`. **Do not merge otherwise.** For an invalid index: `DROP INDEX
   CONCURRENTLY IF EXISTS ux_agent_runs_executor_project;`, then step 1 again. A missing 035, 041 or 043
   column means that migration was never applied: apply it the same way.
3. Merge. The deploy (still by the old script) finds the schema in place.
4. Run `bash /var/www/aibroker/infra/install-deploy.sh` on the server. The gate protects every LATER release.
5. Leave `COMPOSE_FILE` out of `.env` until the owner steps in
   [agent-runs.md](agent-runs.md#profile-agent-executor) are done. The merge itself enables nothing: the profile's
   settings, volume and keys are only in `docker-compose.executor.yml`.
6. The Codex sandbox now also hides the worker's RPC socket directory from every run. Run one ordinary Codex run
   right after the deploy: `sandbox_unavailable` there means the sandbox cannot mask that path, and every Codex run
   fails the same way until the release is reverted.

**Release order of the workers' scope check (migration 044).** The merge deploys at once, so the first two steps
come before it. `SHA` is the full commit id of the reviewed pull request head.

1. Apply the migration. The running code ignores the function.

   ```
   git -C /var/www/aibroker fetch origin "$SHA"
   git -C /var/www/aibroker show "$SHA":infra/sql/migrations/044_agent_run_may_start.sql \
     | docker exec -i aibroker-postgres psql -v ON_ERROR_STOP=1 -U aibroker aibroker
   ```

   Verify; all five values must be `t` (without the role `aibroker_agent` the query fails):

   ```
   docker exec -i aibroker-postgres psql -v ON_ERROR_STOP=1 -U aibroker aibroker <<'SQL'
   SELECT to_regprocedure('public.agent_run_may_start(bigint,text)') IS NOT NULL AS signature,
          coalesce(bool_and(f.prosecdef), false) AS security_definer,
          coalesce(bool_and('search_path=pg_catalog, pg_temp' = ANY (f.proconfig)), false) AS fixed_search_path,
          coalesce(bool_and(NOT EXISTS (SELECT 1 FROM aclexplode(coalesce(f.proacl, acldefault('f', f.proowner))) a
            WHERE a.grantee = 0)), false) AS closed_to_public,
          coalesce(bool_and(has_function_privilege('aibroker_agent', f.oid, 'EXECUTE')), false) AS worker_may_run
     FROM pg_proc f WHERE f.oid = to_regprocedure('public.agent_run_may_start(bigint,text)');
   SQL
   ```
2. Install the deploy script of that commit. The installed one does not know the kind `function` and would end
   the deploy with exit 16 ("unreadable line"), with nothing changed.

   ```
   d=$(mktemp -d)
   for f in aibroker-deploy.sh install-deploy.sh; do git -C /var/www/aibroker show "$SHA":infra/$f > "$d/$f"; done
   bash "$d/install-deploy.sh"
   ```
3. Merge. The deploy checks the function, then recreates the running workers. If step 1 or 2 was missed, it stops
   with exit 16 before any change: do the step, then re-run the failed deploy job.

`role.sql` holds the same grant, for a later re-run of `apply.sh`; it need not run now. If workers of this code
start without the function, they refuse every nightly and video run with `scope check unavailable`. Other runs are
not affected.

Rollback: a revert commit on `master`. The function and the new deploy script can stay. Drop the function only
after the old code runs, because the new code refuses without it. With the old code nightly and video runs are
refused again for workers on the restricted role.

### Agent workers in every deploy (since 2026-10-13)

Services under the compose profile `agent` are invisible to a plain
`docker compose up -d`, so the script names `agent-worker`, `agent-worker-claude2`,
`agent-worker-codex` and `agent-git` (only with `docker-compose.executor-claude.yml`) explicitly. Before the fix, deploy never rebuilt them and the gates did not check
them: on 2026-10-13 `aibroker-agent-worker` kept running PR #56 code while master
was at #62.

- **Build:** `docker compose --profile agent build --quiet agent-worker` builds
  `aibroker-agent-worker` once after its API base. All these services use that
  image, which stays current even when their containers are stopped.
- **Recreate:** only the workers that were **running** before the deploy are
  recreated (`--profile agent up -d --no-deps`). A worker stopped by the owner (the
  rollback in [agent-runs.md](agent-runs.md#rollback)) stays stopped across deploys.
- **First start is manual:** `agent-worker-claude2` starts after the owner's
  login and `docker compose --profile agent up -d agent-worker-claude2` (see
  [agent-runs.md](agent-runs.md#multiple-claude-subscription-accounts)).
- **Executor checkpoint before replacement** (`executor_runs_ended`; only when compose plans to change a worker).
  The API and the other services are updated at once. Then the script writes the lease `__deploy__` /
  `executor-runs` in `agent_session_leases`. While it is live the workers claim no new executor run
  (a run with `executor_project_key`); chats and other runs go on (`agent/deploy_gate.py`: `deploy_waiting`,
  `executor_runs_among`). The script stops the initially active CLI workers with SIGTERM while agent-git
  remains available for checkpoint publication. Compose waits for their stop grace period. A successful
  stop confirms those CLI processes are gone: the script then brings up only the initially active services.
  It does not wait for all database rows to settle before replacement; the new worker recovers abandoned
  workspaces and confirms announced pushes under ownership fencing.
  - **Not confirmed (exit 18).** Jobs still running after checkpoint settlement, a database that does not answer,
    failure to stop workers, or no readable `--dry-run` plan: replacement is deferred. Stopped CLI workers may
    require operator restart; agent-git remains available. Do not treat this as a completed release.
    After diagnosis, restart only the previously active workers;
    the other services stay new, and the job ends red with the names of the workers and the reason. Re-run the
    failed `deploy` job (or deploy a newer commit): compose sees that the workers have an older image and the
    script finishes the job.
  - **Old workers next to a new API.** This can last until the re-run, so a change of what the API and the
    workers exchange (tables, run events, the worker socket) must also work with the previous workers.
  - **A dead run** (`running`, its worker is gone) is ended by the workers' own sweep, `fail_stale_agent_runs`,
    which goes on during the wait.
  - **End of the pause.** The script removes the lease at its end, also after a failure. If the script is
    killed, the lease expires within 5 minutes.
  - The `deploy` job may take up to 70 minutes. The next workflow run queues behind it (GitHub keeps only the
    newest one in the queue). A manual run on the server waits 300 s for the lock, then ends with exit 15.
  - **First rollout.** Workers older than this change do not know the lease. Their login hold
    (`agent/login_gate.py`) stops new claims instead. `agent:claude:claude-2` runs only executor runs, so no
    chat waits. Do it when no Codex executor run is on or queued, because the Codex worker also serves chats:

    1. Install the script of the reviewed commit, as in "Schema gate": `git show "$SHA":infra/...`, then
       `install-deploy.sh`. A running deploy must end first.
    2. When the gates of the merged commit are nearly done, hold the lane for one hour:

       ```
       docker exec -i aibroker-postgres psql -v ON_ERROR_STOP=1 -U aibroker aibroker <<'SQL'
       INSERT INTO agent_session_leases (account_id, session_id, run_id, lease_until, heartbeat_at, fence)
       VALUES ('__login__', 'agent:claude:claude-2', 0, (now() AT TIME ZONE 'utc') + interval '1 hour', now() AT TIME ZONE 'utc', 1)
       ON CONFLICT (account_id, session_id) DO UPDATE SET lease_until = excluded.lease_until, run_id = 0,
         heartbeat_at = excluded.heartbeat_at, fence = agent_session_leases.fence + 1
         WHERE agent_session_leases.lease_until < now() AT TIME ZONE 'utc'
       RETURNING lease_until;
       SQL
       ```

       No returned row means a sign-in is on: wait for it. The deploy itself waits for zero runs.
    3. After the deploy, green or red, lift the hold (otherwise it ends by itself after the hour):
       `UPDATE agent_session_leases SET lease_until = now() AT TIME ZONE 'utc' - interval '1 day' WHERE account_id = '__login__' AND session_id = 'agent:claude:claude-2' AND run_id = 0;`
- **Interruption:** a recreated worker gives its other runs `AGENT_DRAIN_S` (180 s) to finish. A run cut off
  after that is later marked `worker_lost` by the reaper.
- **Gates:** the drift gate and the health gate cover the active workers. The workers
  have no compose healthcheck, so an active worker must only be `running`. `agent-git` has one and must be `healthy`.
- **Fail closed:** the running-workers probe and the health-gate `ps` output are
  captured before use. A failing docker/compose query aborts the deploy instead of
  being read as "no workers".
- **One-offs:** the health gate skips leftover `docker compose run` containers
  (names containing `-run-`).
- **`AIBROKER_DEPLOY_DIR`** (default `/var/www/aibroker`) exists only so tests can
  run the script. The forced-command SSH cannot set it, so prod always uses the default.
- `tests/test_deploy_script_profiles.py` guards that every profiled service is listed
  in the script, that the services share one image and build definition, that
  the base builds before the worker image, and that the health gate uses `ps -a`.

### What it checks, and why

The old version waited for `aibroker-api` to answer `/healthz` and exited 0.
That was blind in two directions, and both bit us:

1. **A sibling service could fail entirely** and the deploy still reported
   success — nothing but `api` was ever checked.
2. **A container could keep running a STALE config.** After a manual
   `docker run` during a measurement, `docker compose up -d` left the
   container on its previous command; `docker ps` reported `healthy`
   throughout. **Container status says
   nothing about which config a container was started with.**

So it now runs two gates after `compose up -d`:

**Drift gate.** `docker compose up -d --dry-run` reports what a *second* `up`
would still have to do. On a fully-applied deploy every line ends in
`Running` / `Healthy` / `Waiting`; any other verb (`Recreate`, `Create`,
`Starting`, `Started`) means a container is not running the config we just
deployed. Verified both ways: silent on a clean state, and it catches a
container stopped out from under compose. The same check runs for the active
agent workers (`--profile agent up -d --dry-run --no-deps`), because the base
command does not see them. Exit 12.

**Health gate.** Waits up to 180s for every service listed by `docker compose ps -a`,
not just `api`, so an exited container fails it. An owner-stopped agent worker is
skipped. Only `monitor` has its healthcheck disabled, so it only has to be
`running`; postgres, pgbouncer, redis and api
must be `healthy`, and so must `agent-git` where it runs. An active agent worker has no healthcheck and must be
`running`. On failure it dumps `compose ps` plus
the last 30 log lines of each offending service. Exit 11.

## Quality gates, reconciled (2026-09-07)

- **ruff runs the SAME rules locally and in CI.** `pyproject.toml`'s
  `[tool.ruff.lint]` now equals the explicit `--select/--ignore` in
  `scripts/ci_gate_ruff.sh`, run by `deploy.yml` (`E,F,W,I,B,UP,SIM,C4,RET`, ignoring
  `E501,E402,B008`). They had drifted in both directions — the config selected
  `S`/`ASYNC`/`RUF` that CI never ran, CI ran `W`/`SIM`/`C4`/`RET` the config
  never selected — so an editor showed a different verdict than the deploy
  gate. CI stays the authority; the config is the local mirror, cross-referenced
  in both files.
- **Coverage floor 70% → 85%.** The 70 dated from a ~200-test suite; the suite
  is ~800 tests at 90%, so the gate had stopped applying pressure.
- **No more test doubles leaking into production.** `test_health_probes.py`
  faked `httpx.Response` with `AsyncMock()`, which turns every attribute into a
  coroutine; `dict(r.headers)` in `health_probes.py` choked on it, and a
  `try/except` lived in production purely to tolerate the fake (its own comment
  said so). The fake is a plain object now and the workaround is gone — along
  with 8 of the suite's 38 warnings.

## Ceilings, retention, and what the monitor watches (2026-09-07)

**Every aibroker container now has a memory ceiling.** api 1024m, postgres
1024m, monitor 256m, redis 128m, pgbouncer 128m — headroom over measured use,
not reservations. A plain `mem_limit` is durable under the systemd cgroup
driver, and these five deliberately keep swap: small, mostly-idle processes
are what swap is for. Before this, any of them was
an eligible victim of a host-wide OOM. `redis` and `pgbouncer` also gained
healthchecks (so only `monitor` is still checked as merely `running`).

**`usage_log` and `audit_log` have retention now** — `purge_old_logs` in
`services/job_queue.py`, run by the dispatcher next to `purge_finished_jobs`.
Windows (env-overridable): `USAGE_RETENTION_DAYS=120`,
`AUDIT_CAPBLOCK_RETENTION_DAYS=14` (99.98% of audit rows were `cap_block`
breadcrumbs, useful for weeks, weight for months), `AUDIT_RETENTION_DAYS=365`.
Batched like the jobs sweep, so the first pass over the 1.9M-row backlog cannot
hold a lock; it catches up over several ticks. Before this the only retention
in the codebase was the one written for `deep_jobs` after it reached 1.6GB.

**The monitor has one more check that key liveness never covered:**

| check | alert key | why |
|---|---|---|
| `check_backup_freshness` — **not active once this change is deployed**: the monitor service in `docker-compose.yml` no longer sets `MONITOR_BACKUP_DIR` (owner request of 2026-10-25), so it returns immediately. When `MONITOR_BACKUP_DIR` is set, it checks the newest `*.dump` under that directory against `MONITOR_BACKUP_MAX_AGE_H` (36h); the age decision is the pure `backup_is_fresh` | `backup:stale` (not raised once deployed) | see below |

Each is an alert/recover pair, so a fix clears itself; a failing check never
stops the others.

The queue-age alarm (`queue:backlog`, "N job(s) stuck pending/running for over 30 min") was
removed on 2026-12-30 by the owner's decision: developer runs of the Office executors
legitimately last for hours, so the alarm fired on live work and hid real problems. The
`MONITOR_QUEUE_STUCK_MIN` setting no longer exists. The management dashboard still marks
long-waiting jobs.

### Backups are made by vera3, not by this stack

The nightly `pg_dump -Fc` of `aibroker-postgres` is produced by
**`/usr/local/bin/vera-backup.sh`** — vera3's script, root crontab 03:30 — and
pulled nightly by a Synology NAS over a read-only `rrsync` user. Since
2026-10-23 the aibroker dump goes straight to the NAS stream (vera3's
`SKIP_DB_PROJECTS`); it is no longer written to
`/var/backups/vera/aibroker/daily/<date>/`, so that local tree has no fresh
`aibroker.dump`. aibroker does not own or verify the backup chain; the
"Disaster recovery" runbook below describes the NAS copy.

The monitor's local age check is switched off by the compose change: the
monitor service in `docker-compose.yml` no longer sets `MONITOR_BACKUP_DIR`
(owner request of 2026-10-25), so once this configuration is deployed
`check_backup_freshness` returns immediately and `backup:stale` is not raised.
Only `MONITOR_BACKUP_DIR` is dropped in that change. The `/backups` read-only
mount (`AIBROKER_BACKUP_DIR`) and the `verabackup` group (`group_add`,
`VERABACKUP_GID`) stay in compose but are unused once the check is off; they
are kept on purpose so this change makes no access change. The code of
`check_backup_freshness` is kept in `src/aibroker/monitor.py`. Re-enabling it
would require setting `MONITOR_BACKUP_DIR` and mounting a directory that actually
receives aibroker dumps. Verifying that the NAS received the dump is a separate
open question and is not implemented.

The dump tree is `root:verabackup 750` and the monitor runs as uid 10001, so
when the check is enabled the monitor needs the host's `verabackup` group to read
it (`group_add`, gid via `VERABACKUP_GID`, default 1001).
The check also falls back to the newest date-directory's mtime when the files
inside are unreadable, so a permissions regression degrades to a coarser signal
rather than a false alarm.

Historical: the first live tick without that group paged a false `backup:stale`
("none found", 2026-09-07).

## Local vision removed (2026-12-23)

The self-hosted vision model is gone: compose service `vision-local`, container
`aibroker-vision-local`, model Qwen3-VL-4B (provider `local`), `providers/local_vision.py`,
the `VISION_LOCAL_*` settings, `infra/aibroker-vision.slice`, `infra/install-host-units.sh`,
and its monitor check (alert key `local:vision`). Vision now
runs `gemini -> sambanova -> openrouter -> deepseek -> openai`; see `docs/routing.md`.

**Where pictures go now.** Every picture goes to a cloud provider: Google (Gemini) first,
then SambaNova, then OpenRouter (which passes it to the host of the free Gemma model); on
the final retry also DeepSeek or OpenAI, if they have a key. Before, the local model went
first and the cloud providers got a picture only when it failed. Video and PDF go only to
Gemini.

**Why.** It held 4.1-4.4 GB on an 8 GB host. On 2026-12-23 swap was 4095/4095 MB, the
model ran at about 1 token per second, and one picture took over 4 minutes. In 24 h,
9 of 22 attempts failed and Gemini served the rest.

**What the deploy does.** `docker compose up -d --remove-orphans` stops and deletes the
old `aibroker-vision-local` container. A picture it was working on gets a connection
error and moves on to Gemini in the same walk. If the api is restarted meanwhile, the
job returns to the queue. The deploy script no longer prints the args of `vision-local`.

**Optional cleanup on the server.** Left there on purpose; cleanup is optional:

- model files in `/var/lib/aibroker-vision/model` (kept for a rollback)
- image `ghcr.io/ggml-org/llama.cpp:server`
- systemd unit `aibroker-vision.slice`
- the `api_keys` row with provider `local` (unused; can be set inactive)
- any `VISION_*` lines in `.env` (ignored)

**Rollback.** Revert the PR and deploy. Do not delete the model files in
`/var/lib/aibroker-vision/model`, the slice unit or the `local` key row before you are sure,
because the rollback needs them. Nothing in the deploy deletes them.

**Lesson.** A swap limit that Docker writes into a container's cgroup is reset by
`systemctl daemon-reload`. Only a systemd unit keeps it.

## Local ASR retired (2026-10-04)

The self-hosted faster-whisper service (its own compose service, container
`aibroker-asr-local`) is gone, along with its `local` transcription provider
and the chat:fast proofreading pass that only served it. After a 15-clip
bake-off on real voice notes it was the slowest (16-84 s, one 180 s timeout)
and the worst in quality, while `gemini-3.5-transcribe` (1-3.4 s, most
faithful) now leads the transcription chain with groq as the fallback — see
`docs/routing.md`. Nothing is self-hosted now: `vision-local` was removed on 2026-12-23 (see above).

**One-time server cleanup after the deploy** (compose does not remove the
orphan container or image by itself):

```
cd /opt/aibroker   # the compose project directory
docker compose rm -sf asr-local || docker rm -f aibroker-asr-local
docker image rm $(docker images --filter 'reference=*asr-local*' -q | sort -u)
docker image prune -f
docker volume ls | grep -i -E 'whisper|asr'   # model cache, if any; docker volume rm <name>
docker stats --no-stream; free -h             # confirm the ~1.5GB cap / ~200MB resident is back
```

The `local` / `llm:audio` row in `api_keys` is now unused and can be
deactivated at leisure (`UPDATE api_keys SET is_active=false WHERE
provider='local' AND scope='llm:audio'`); nothing reads it.

## Connection scaling

> **Status 2026-07-16: PgBouncer is INSTALLED** (`aibroker-pgbouncer`,
> edoburu/pgbouncer, transaction pooling, DEFAULT_POOL_SIZE=15,
> MAX_CLIENT_CONN=200, MAX_PREPARED_STATEMENTS=500 so asyncpg's prepared
> statements survive pooling). `DATABASE_URL` on api/monitor points at
> `pgbouncer:6432`; `DIRECT_DATABASE_URL` keeps the deep-jobs LISTEN
> connection on `postgres:5432` — NOTIFY subscriptions need a pinned backend
> and silently die under transaction pooling. Rollback = point DATABASE_URL
> back at `postgres:5432` and redeploy; the app has no other coupling to the
> pooler. AUTH_TYPE=plain is confined to the compose-internal network (no
> published ports). (2026-07-16)

**How it runs today.** The `pgbouncer` service in `docker-compose.yml` sits
between the app containers and `postgres`:

- `POOL_MODE=transaction` — a server backend is held only for the duration
  of a transaction, so `DEFAULT_POOL_SIZE=15` real Postgres connections
  serve up to `MAX_CLIENT_CONN=200` client ones, `LISTEN_PORT=6432`.
- `MAX_PREPARED_STATEMENTS=500` (pgbouncer ≥ 1.21) lets asyncpg's
  protocol-level prepared statements survive transaction pooling — without
  it every SQLAlchemy statement re-prepares or errors under the pooler.
- `api` and `monitor` both get
  `DATABASE_URL=…@pgbouncer:6432/aibroker` (all pooled traffic) and
  `DIRECT_DATABASE_URL=…@postgres:5432/aibroker` — the one bypass, used
  only by the deep-jobs dispatcher's asyncpg LISTEN connection
  (`services/job_queue.py`): NOTIFY subscriptions need a pinned backend
  and would silently die under transaction pooling.
- **Rollback**: flip `DATABASE_URL` back to `postgres:5432` and redeploy.
  Nothing else in the app knows the pooler exists.

**Second pool for the agent workers.** The CLI agent workers connect through the same pgbouncer with their own URL, `AGENT_DATABASE_URL` (role `aibroker_agent`). pgbouncer keeps a pool per database and user, so the role gets its own pool of `DEFAULT_POOL_SIZE` server connections and the pooler can open more server connections in total. Unset, the workers use the owner URL as before. Setup and the recreate steps: [runbooks/db-roles.md](runbooks/db-roles.md#agent-worker-role-aibroker_agent).

**Why (threshold history, kept as background).** `db/engine.py` runs
`pool_size=10 + max_overflow=20` = 30 connections max per process; 2
uvicorn workers in `api` → 60 max from the API alone, plus the `monitor`
container's engine (another 30 worst case) — uncomfortably close to
Postgres's default `max_connections = 100` when those were direct backend
connections. The documented threshold was "add PgBouncer when a second
broker node appears or the worker count doubles"; the 2026-07-16 scale
work (Redis shared state, NOTIFY dispatcher — the prep for a second node)
crossed that line, so the pooler went in with it. The app-side SQLAlchemy
pool is unchanged for the api (`DB_POOL_SIZE`/`DB_MAX_OVERFLOW`, 10/20) — its 30 per-process connections now terminate at
pgbouncer, which multiplexes them onto ~15 real backends. Session-level
caveats that shaped the layout: no advisory locks or LISTEN on pooled
connections (hence `DIRECT_DATABASE_URL`), `pool_pre_ping` stays on.

## Manual deploy fallback

Prefer the entrypoint, which runs the same checks and the same lock as CI:

```
ssh hetzner-root
SSH_ORIGINAL_COMMAND=<full 40-hex sha of the gated commit> /usr/local/bin/aibroker-deploy
```

Only if the entrypoint itself is broken, and only for a commit already on `origin/master`:
`cd /var/www/aibroker && git fetch origin master && git reset --hard <sha>`, then
`docker compose build` and `docker compose up -d`. Do not use a bare `git pull`: it moves
the checkout to the tip of `master` without the gates for that commit.

## Secrets

### Server `.env` (at `/var/www/aibroker/.env`, mode 600)

Obsolete `SIGNUP_*` variables (settings of the removed public registration) may still be in this file. Settings ignores them, so start-up is not affected, and they can be deleted.
Also obsolete since 2026-12-31 and safe to delete: `AGENT_EXECUTOR_SLOTS`, `AGENT_PENDING_MAX_S`, `AGENT_FILES_IN_TABLE`, `AGENT_QUICK_CHECKS_ENABLED`, `AGENT_CHECKS_BASE_IMAGE`. A value kept in `.env` still overrides a new default: remove `AGENT_EXECUTOR_GIT_TIMEOUT_S`, `AGENT_EXECUTOR_MAX_WORKSPACE_MB`, `AGENT_IMAGE_MAX_BYTES`, `ROUTE_QUEUES_ENABLED`, `AGENT_CODEX_DISCOVERY_ENABLED`, `AGENT_CLAUDE_DISCOVERY_ENABLED` and `AGENT_CLAUDE2_DISCOVERY_ENABLED` there to get them. `COMPOSE_FILE` must not name `docker-compose.executor-checks.yml`: the file is gone and a deploy stops on it.

| Var | Purpose |
|---|---|
| `POSTGRES_PASSWORD` | broker postgres root |
| `TOKEN_SECRET` | Fernet key for `api_keys.token_encrypted` |
| `ADMIN_KEY` | X-Admin-Key for `/admin/*` and dashboard fallback |
| `INTERNAL_SECRET` | HMAC for monitor↔api auth, and it signs the one-hour `/media/jobs/{id}` links of management job runs (changing it invalidates links not yet expired) |
| `SESSION_SECRET` | HMAC for browser session cookies |
| `TELEGRAM_BOT_TOKEN` | `@aibzapleo_bot` — sends alerts + signs login widget |
| `TELEGRAM_BOT_USERNAME` | for embedding the widget on `/login` |
| `OWNER_TELEGRAM_ID` | only this Telegram user can log into dashboard |
| `GLOBAL_DAILY_CAP_USD` | global daily spend cap |
| `REFUSE_UNPRICED_PAID_CALLS` | api (set by `docker-compose.yml`; default `true`): a call on a `paid` key whose model has no known price is refused before the provider request (`UnpricedModelError`) instead of booking $0 past every cap; `false` restores the old behaviour. See [pricing](pricing.md) |
| `PUBLIC_HOST` | for absolute URLs on login page and the host of the `result_url` links of management job runs; must be the dashboard's host, matched as the exact origin `https://PUBLIC_HOST` (http and `null` refused), otherwise every dashboard POST answers 403 (`require_same_origin`) |
| `LOG_LEVEL` | INFO / DEBUG; applied by `aibroker.logging_setup.configure_logging` in the api AND in every agent worker (`run_worker`) - before 2026-10-14 the workers never configured logging and dropped all INFO |
| `CONSERVATIVE_RESERVATIONS` | `true` (default; api env in `docker-compose.yml`, `.env.example`): larger pre-call money holds for audio transcription, chat and Live prompts; `false` restores the earlier estimates. Affects only the hold, not booked cost or caps. See [budget-reservations.md](budget-reservations.md#conservative-pre-call-holds) |
| `AGENT_SUBSCRIPTION_IMAGE_OUTPUT_VERIFIED_MODELS` | JSON `{"codex-sub":[...]}` (api; default empty): verified Codex models whose live image generation was confirmed - the catalog lists them with `output_modalities` `["text", "image"]`; prod 2026-10-14: `gpt-6.1-sol` (PNG jobs 551063, 551214) |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` | per-process SQLAlchemy pool (defaults 10 / 20, the api). `docker-compose.yml` sets 2 / 3 for `monitor` and the two Claude agent workers, which use the DB lightly, and 4 / 6 for `agent-worker-codex`, which runs `AGENT_CONCURRENCY_CODEX` (6-7) runs at once (each run: event writes, 1 s cancel poll, lease/auth-gate heartbeats, client-tool poll); read in `aibroker.db.engine.init_engine` |
| `AGENT_CODEX_CLOUD_ENV_ID` | codex worker (default empty = cloud launches off): the Codex Cloud environment for Office cards. Set it in the server `.env` only, on the owner's decision, then recreate `agent-worker-codex`; emptying it switches the launches off. See [agent-runs](agent-runs.md#codex-cloud-launches) |
| `AGENT_CODEX_REFRESH_PROOF_S` | codex worker (default 1800, range 0..3600): after a gated run proves the login at the current `last_refresh`, new Codex runs skip the `__codex_auth__` start-up gate this long; 0 = gate every due start-up. See [agent-runs](agent-runs.md) |
| `AGENT_CODEX_REFRESH_PROOF_MAX_AGE_S` | codex worker (default 561600 = 6.5 days, max 7 days): a proof never covers a `last_refresh` this old, so start-ups near Codex's own ~8-day refresh (UNVERIFIED) are gated again. Keep it + `AGENT_CODEX_REFRESH_PROOF_S` below that interval |
| `AGENT_IMAGES_TOTAL_BYTES` | bytes of all images of one run together, generated plus written to `out/` (agent workers, default 25165824 = 24 MiB; compose passes it to `agent-worker`, `agent-worker-claude2` and `agent-worker-codex`): an image that would pass it is listed in `files` with `skipped: "total_budget"` and no content |
| `AGENT_INTERACTIVE_RESERVE` | agent workers (default `1`, range 0-8; passed to the codex worker and both Claude workers in `docker-compose.yml`): slots kept for `priority: interactive` runs. When free slots <= this, the worker claims only interactive runs; the effective value is `min(this, concurrency - 1)`, so a one-slot lane reserves nothing and still runs batch work (`effective_interactive_reserve`). `0` turns the reservation off |
| `AGENT_DRAIN_S` | agent workers (default `180`, compose passes it to the three worker services; the stop grace is `stop_grace_period: 200s`): seconds a worker waits on SIGTERM for runs in flight before cancelling them. Nothing terminal is written then: their ownership leases expire and `fail_abandoned_runs` fails them later (about 2-3 minutes after the deploy). Keep it below `stop_grace_period`. See [agent-runs](agent-runs.md) |
| `AGENT_TOOL_ARG_RETRIES` | schema-breaking client tool calls per Codex subscription run that are answered to the model as a rejected tool result instead of failing the run (default 2, range 0..5); see [subscription tool loop](subscription-tool-loop.md) |
| `AGENT_SUBSCRIPTION_CLAUDE_TOOLS_ENABLED` | api + Claude workers (default false): Claude subscription client tools over the stream-json control channel; see [subscription tool loop](subscription-tool-loop.md#claude-transport) |
| `AGENT_SUBSCRIPTION_CLAUDE_TOOLS_VERIFIED_MODELS` | JSON list of exact `claude-sub/<id>` routes advertised with `supports_tools: true` after a live round-trip (default `[]`) |
| `AGENT_SUBSCRIPTION_CLAUDE_TOOLS_CANARY_MODELS` | JSON list of exact `claude-sub/<id>` routes allowed for the canary projects only (`AGENT_SUBSCRIPTION_CODEX_TOOLS_CANARY_PROJECT_IDS`, default `[]`) |
| `AGENT_ACCOUNT_DISABLED_PAUSE_S` | api (default 3600, `0` = off; compose passes it since 2026-10-28): after a Claude run fails with `subscription_disabled` or `auth_refresh_failed`, new-run account selection skips that account for this many seconds (`agent/accounts.py`, [account selection](agent-runs.md)) |
| `AGENT_CLI_TZ` | agent workers (default empty = unknown; prod containers run UTC): IANA zone the subscription CLIs print local times in. Only then a zone-less dated/clock reset (Codex "try again at Dec 23rd, 2026 10:40 AM") is a confirmed pause; an invalid value logs an error and counts as unknown. See [agent-runs](agent-runs.md) (`parsers.cli_tz`) |
| `AGENT_CLAUDE_EXCLUDED_ACCOUNTS` | api (comma-separated account ids, default empty): Claude accounts never picked for new `/v1/jobs` runs; when it leaves a project no candidate the submit gets 503. Owner decision, empty in prod (`excluded_accounts`, [account selection](agent-runs.md)) |
| `AGENT_SUBSCRIPTION_TOOLS_ATTESTED_MODELS` | api (JSON list, default `["claude-sub/claude-sonnet-5-5"]`): canary routes with a recorded live client-tool round-trip; the catalog shows `supports_tools: true` for them to the canary projects. Add an id only with the job id of its live round-trip |
| `AGENT_TOOL_REQUIRED_REMINDERS` | follow-up turns per run that tell the model to call the required client tool after it finished with plain text (default 1, range 0..3) |
| `AGENT_EXECUTOR_REPOS` | api and agent workers (JSON `{"<project_key>": {"url", "credential", "branch", "project_ids"}}`, default empty = profile off; compose must not use a `{}` default, its brace corrupts a set value): one repo per project key; `url` is `git@github.com:owner/repo.git` (SSH; an SSH url needs a `credential`); `project_ids` (required list of broker project ids, may be `[]` = nobody; remove an id to revoke that binding) binds the repo to the projects that may submit it; an entry without it, or any other malformed value, turns the whole profile off |
| `AGENT_EXECUTOR_WORKSPACE_ROOT` | agent workers (default `/var/lib/aibroker/executor-workspaces`): parent of the persistent directories of each project key (`<key>`, and `<key>.2` ... for Codex runs side by side) and of `.git-store/` (the git directories, never visible to the agent); one volume per worker container, owned by uid 10001 |
| `AGENT_EXECUTOR_CREDENTIALS_DIR` | agent workers (default `/run/secrets/aibroker-executor`): directory of named 0400/0600 deploy-key files `<credential>` (one write key per repo) plus a pinned `known_hosts`; never a token, never an env value |
| `AGENT_EXECUTOR_ALLOWED_TOOLS` | api, read at submit and stored in the run (default `Read(**),Glob(**),Grep(**),Edit(**),Write(**)`): the fixed tool list of every claude run in the profile (`agent:claude` is off there today); one refused entry empties it |
| `AGENT_CONCURRENCY_CODEX` / `AGENT_CONCURRENCY_CLAUDE` | agent workers and api (compose defaults 1 / 5 in the executor overlay): the only limit of parallel runs of a lane, executor runs included; `api` reports it as `slots` of the capacity answer. A run above it waits in the queue |
| `AGENT_EXECUTOR_GIT_TIMEOUT_S` | agent workers (default 1800, range 10-1800): timeout of each git call in the workspace sync and in the publish push (`workspace.published`) |
| `AGENT_EXECUTOR_MIN_FREE_MB` | executor worker (default 4096, `0` = no check): free disk an agent-executor run or workspace check needs before it fetches; half of it must stay free while the run works, otherwise `workspace_disk_full` |
| `AGENT_EXECUTOR_MAX_WORKSPACE_MB` | executor worker (default 20480 MiB in the code and in the executor compose overlays): workspace size limit; over it the CLI stops with `workspace_too_large` and attempts publication. Nothing is reserved in advance: a run needs only the free space of `AGENT_EXECUTOR_MIN_FREE_MB` |
| `COMPOSE_FILE` | server `.env`, read by docker compose itself: unset = `docker-compose.yml` plus `docker-compose.override.yml` if there is one; `docker-compose.yml:docker-compose.executor.yml` adds the agent-executor profile for Codex (settings, volume, deploy-key mount); adding `:docker-compose.executor-claude.yml` turns the Claude executor on (see [agent-runs.md](agent-runs.md#profile-agent-executor)) |
| `HUB_MCP_URL` / `AGENT_HUB_NAME` / `AGENT_HUB_TOKEN_DIR` | executor workers, set by `docker-compose.hub.yml` (defaults empty / empty / `/run/secrets/vera-hub`): the address of the Vera hub, the name of the executor there and the folder of its token file `<name>.token`; without them runs go on without the hub (see [agent-runs.md](agent-runs.md#vera-hub)) |
| `AGENT_EXECUTOR_CLAUDE_PROJECT` | api, agent workers, agent-git (default empty = off): `*` = the Claude executor serves every repo bound in `AGENT_EXECUTOR_REPOS`, a project key = that one project. Set = login `claude-2` serves only agent-executor runs and ordinary Claude runs use `owner`. Reaches containers only through `docker-compose.executor-claude.yml`, whose default is `*` (an empty value there selects `*` too) |
| `AGENT_EXECUTOR_GIT` | Codex worker (`local` default, or `agent-git`): where the git of its executor runs happens; compose does not set it yet |
| `AGENT_GIT_CREDENTIALS_HOST_DIR` | compose host path (default `/var/www/aibroker-secrets/agent-git`), mounted read-only in `agent-git` only: write deploy keys of every repo the Claude executor serves and `known_hosts`. Keep it apart from `AGENT_EXECUTOR_CREDENTIALS_HOST_DIR` |
| `AGENT_GIT_MEM_LIMIT` | compose (default `384m`): memory limit of `agent-git` |
| `AGENT_EXECUTOR_ALLOW_FILE_REMOTES` | api and agent workers (bool, default `false`): accepts `file://` remotes in `AGENT_EXECUTOR_REPOS`; `true` only in tests, production keeps `false` |
| `AGENT_EXECUTOR_CREDENTIALS_HOST_DIR` | compose host path (default `/var/www/aibroker-secrets/agent-executor`), bind-mounted read-only by `docker-compose.executor.yml` at `/run/secrets/aibroker-executor` in `agent-worker-codex` (the agent-executor credentials dir): holds the per-repo deploy-key files `<credential>` (0400, owned by uid 10001, one write key per repo; used by the sync and by the publish push) plus a pinned `known_hosts`. Never committed, never an env value. Set on the server only; the repo keeps no keys |

### GitHub Actions secrets (`zapleoceo/AIbroker`)

| Secret | Notes |
|---|---|
| `HETZNER_HOST` | origin server IP — value lives ONLY in the GitHub secret, never in this repo (see note below) |
| `HETZNER_PORT` | non-standard SSH port — same, secret-only |
| `HETZNER_SSH_KEY` | the restricted private key (`aibroker_gh_deploy`) |

| `TELEGRAM_BOT_TOKEN_VERA` | optional — the bot behind it sends the deploy-failure alerts |
| `OWNER_TELEGRAM_ID` | optional, chat the failure alert goes to |

> **Why the host/port are not written here (2026-07-24):** this repository is
> PUBLIC. The origin sits behind Cloudflare, so publishing the origin IP undoes
> that protection entirely — anyone can then reach nginx directly
> (`curl -H 'Host: aib.zapleo.com' http://<origin-ip>/…`) and bypass
> Cloudflare's WAF, DDoS protection and rate limiting, plus probe SSH on the
> non-standard port. The values were committed here previously, so they must be
> treated as permanently public (git history keeps them) — the durable fix is
> the firewall: allow :80 only from Cloudflare's published ranges, so a direct
> origin request is dropped even by someone who knows the IP.

## nginx: `/v1/images/jobs` location (2026-11-21)

`infra/nginx-aib.conf` gets `location = /v1/images/jobs` with `client_max_body_size 28m`, the same limit as `/v1/jobs`, which now also carries inline video and PDF. **The deploy script does not apply nginx config.** Since 2026-11-22 the server file is reconciled with the repo (it had drifted: it lacked the per-IP `aib_ip` rate limit and had a `/v1/live` WebSocket block the repo lacked; both are now in `infra/nginx-aib.conf`), so `infra/nginx-aib.conf` IS the server file. Apply nginx changes by copying the whole repo file: back up the server file to `/root/aib.nginx.bak.<unix ts>`, copy `infra/nginx-aib.conf` over `/etc/nginx/sites-enabled/aib`, run `nginx -t`, then `systemctl reload nginx`. Never hand-edit the server file.

## Rotating keys

- `ADMIN_KEY`: edit `.env`, `docker compose up -d --force-recreate api`.
- `TOKEN_SECRET`: don't rotate without a re-encryption migration — every
  row in `api_keys.token_encrypted` will become unreadable. Rotation also changes every `account_fingerprint` in the capacity answer.
- `SESSION_SECRET`: rotate freely; users will be logged out once.
- `TELEGRAM_BOT_TOKEN`: rotate in BotFather, paste new token in `.env`,
  `up -d --force-recreate api monitor`.

## Health snapshot

- `https://aib.zapleo.com/healthz` — liveness
- `https://aib.zapleo.com/v1/health` — alive/cooldown/dead: one aggregate row for anonymous callers, per-provider rows with `X-Admin-Key` or the owner session
- Logs: `docker compose logs -f api` on the server.

### Linux CPU and memory baseline

From a Linux checkout with Python 3.12+, sample an existing workload without starting
services or jobs. Run in the same host and cgroup namespace each time. The optional
`--group` path selects one existing cgroup v2 directory relative to `/sys/fs/cgroup`.
Omitting it measures the visible mount root, which on a host can cover **all**
workloads and in a container can cover just that container. Use the same worker
scope across windows and recheck the path after restarts. Do not add a group's
usage to host totals or sum overlapping groups.

```sh
PYTHONPATH=src python3 -B -S -m aibroker.scripts.resource_baseline \
  --group "$GROUP_PATH" --interval 5 --samples 120 > before-idle.jsonl
tail -n 1 before-idle.jsonl
```

1. Set `GROUP_PATH` to the existing relative directory (or `.` for the mount root).
   Capture ten minutes during a known idle period and repeat as `before-busy.jsonl`
   during representative traffic. Note the workload mix and concurrency separately.
2. After the change repeat both windows as `after-idle.jsonl` and `after-busy.jsonl`
   with the same interval, sample count, hardware, CPU/memory limits and similar
   traffic. Compare idle to idle and busy to busy. Discard interrupted windows,
   windows spanning restarts and those without a final summary. Check that each
   metric's `valid` matches `samples` before comparing.
3. For each metric compare the idle mean and the busy p95 and max. Report
   after minus before in the original units. Compare the UTC samples around
   spikes. A busy window can include unrelated host activity.

Only aggregate counters are read from `/proc/stat`, `/proc/meminfo`,
`cpu.stat` and `memory.current`. JSON lines contain UTC sample times, elapsed
seconds and measurements, without host, process, account or group identifiers.
`host_busy_pct` is a percentage across all CPUs excluding idle and iowait.
`group_cpu_cores` is the change in usage_usec divided by elapsed microseconds
(1.5 means one and a half cores). Both are interval averages.
`host_used_bytes` is MemTotal minus MemAvailable and `group_memory_bytes`
is memory.current including charged cache, both at the end of each interval.
Missing cgroup counters and invalid deltas give null and are excluded from
summaries. A missing host reading ends collection. The summary gives the
sample mean, nearest-rank p95, minimum and maximum. These observed peaks can
miss short bursts. They do not measure configured limits or safe concurrency.

## Disaster recovery

The Postgres volume (`aibroker_pgdata`) is the only persistent state. Backups
are made by vera3, not by this stack (see "Backups are made by vera3" above):
the nightly `pg_dump -Fc` is produced by vera3's `vera-backup.sh` and goes to
the NAS stream (not to `/var/backups/vera/aibroker/daily/`, since 2026-10-23).
Restore from the newest verified NAS copy; the backup owner (vera3) holds the
access path.

A manual dump is only an optional pre-migration snapshot:
```
ssh hetzner-root "docker exec aibroker-postgres pg_dump -U aibroker aibroker | gzip > /var/backups/aibroker-$(date +%F).sql.gz"
```


### Collecting snapshot readiness evidence

Before enabling account-only editing, inventory every currently serving API process and agent
worker, including their container identity, current PID and immutable image ID/digest tied to
the reviewed commit. Do not start owner-stopped workers; verify them before any future start.
The code-defined `policy_revision=accounts-v1` proves supported semantics, not an exact Git SHA.
An environment variable claiming a revision is not image provenance.

Collect the existing container logs for that inventory and parse `agent_access_snapshot` JSON
from the `aibroker.agent.project_access` logger. A typical read-only collection for the known
compose deployment is `docker compose --profile agent logs --since 30s --timestamps api
agent-worker agent-worker-claude2 agent-worker-codex`; match container and process identity
against the live inventory rather than assuming those service names cover every process.
Keep INFO logging available for success evidence. Do not expose logs through a new public route.

For each serving process require the latest event to have `schema=1`,
`policy_revision=accounts-v1`, matching `pid` and `process_id`, `snapshot_loaded=true`,
`last_refresh_ok=true`, positive `generation`, and a `last_success_at` no more
than 15 seconds (three `REFRESH_S` intervals) old at the actual check, not in the future. Check
`observed_at` likewise, account for clock disagreement, and reject a newer failure event.
Fresh failed refreshes are not current readiness even if an older snapshot remains usable.
Repeated success events use one process identity and increasing successful generations; a new
PID creates a new identity with generation reset. A successful empty snapshot is valid loading.

Truncated, missing, suppressed or older logs, clock disagreement, or incomplete process/image
inventory leave readiness unverified. No event from a stopped/restarted PID is evidence for its
replacement. A standalone Python import or `docker exec` check creates another process and
cannot prove the serving process loaded its snapshot. Neither `/healthz`, generic startup
messages nor worker RPC `ready_for_queue` is a snapshot readiness assertion. Existing RPC and
authorization behavior are unchanged. Logging occurs after each completed refresh attempt,
including startup and the normal five-second loop; a hung attempt produces no fresh evidence.

This evidence does not guarantee instantaneous revocation. Verify the whole serving fleet
(every API and worker process) before relying on account-only policy changes.

## Optional console management

Disabled by default. Only the API container receives `CONSOLE_MANAGEMENT_KEY_SHA256`
and `CONSOLE_MANAGEMENT_SCOPES`. After a separate access grant, provision a dedicated
32-byte random value encoded as 64 lowercase hex characters to the console server.
Set the API digest to the lowercase SHA-256 hex of that ASCII string without a newline.
The console sends the original string in `X-Console-Key` over HTTPS. Never use the
project key or admin key, log this header or expose the credential to a browser.

Set only the approved scopes as a comma-separated list. `projects:read` lists
projects. `limits:write` allows edits. `usage:read` serves `GET /management/usage`, the owner usage
report. Deploy the code before adding `usage:read` to prod: an older build treats it as
unknown and answers 503 for the whole management API. Empty or unrecognized scopes disable access.
Verify an uncredentialed GET is rejected and check the list through the authorized
console. Test changes on fixtures only. To disable, unset the digest and scopes,
recreate the API container and verify GET returns 503. While the hub key below is still
configured, the old console key gets 401 instead (the API is not off, that key is just unknown).
No schema migration or
dashboard change is required. Never restore counters or limits from a deployment backup.

**Queue scopes (B2).** `queues:read` serves `GET /management/queues`, `GET /management/queues/{name}`,
`.../stats`, `GET /management/health` and the static `POST .../check` (rules only). `queues:write` serves only the
draft, activate and rollback `POST` routes (see [api.md](api.md#owner-console-route-queues)). Each change writes an
`audit_log` row. Deploy the code before adding either scope to prod: an older build treats it as
unknown and answers 503 for the whole management API. `check` is static: no provider call, no cost. Live provider tests are not shipped. To take a queue back to its
built-in chain, use `rollback` with no body on a system queue with no earlier version.

The MCP hub of Vera gets its own key, never the console key: `HUB_MANAGEMENT_KEY_SHA256`
(SHA-256 of a separate 64-hex value) and `HUB_MANAGEMENT_SCOPES`, also API-container only.
The hub may hold the same scopes as the console, for all projects. Set only the scopes the
connector needs. The full list of scopes the code knows is:
`projects:read,projects:manage,limits:write,usage:read,queues:read,queues:write,observability:read,providers:manage,subscriptions:manage,jobs:read,jobs:run`.
Deploy the code before setting either variable. An unknown scope closes the hub key: it answers
503 until the list is fixed. The console key is not affected.
Keep the digests distinct. A shared credential is refused for both roles.
This code deployment does not provision credentials, register an upstream or enable the connector.
The raw value is stored only encrypted, as the secret of the hub upstream `aib/broker`, never in a
file or a message. The commands to issue it are in Vera's `docs/mcp-hub.md`.
To disable the hub, unset both variables and recreate the API container. The console key stays active.

The separate OpenCode Office developer uses the optional
`docker-compose.executor-opencode.yml` overlay (after the existing OpenCode
and Claude executor overlays) and `AGENT_EXECUTOR_OPENCODE_ENABLED=false` by
default. It creates a private persistent checkout volume for the API and
agent-git, not for the OpenCode box. Existing repository grants and deploy
keys are reused, never copied into the model container. Rebuild the box
explicitly with the matching revision as it is not part of the ordinary
deployment profile. Set `AGENT_OPENCODE_BALANCE_OFF_CONFIRMED` (date and source of the
owner's word that "Use balance" is off) in `.env`; empty keeps the developer closed.
Enable Office only after the documented readiness check
and real scoped model/branch verification. Rollback: remove the flag or set it
false and recreate the relevant containers; preserve the checkout volume.
