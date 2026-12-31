# Runbook: run the app as a non-superuser, non-owner DB role

Goal: the app connects as `aibroker_app` (DML only). `aibroker` (superuser,
owns the schema) is used only for migrations and the event trigger. A process
holding the app credentials can no longer DROP/ALTER/TRUNCATE anything.
Incident this prevents: 2026-10-03 prod wipe (pytest + owner credentials).

Nothing here is applied by deploys. Do it by hand, on the server, in order.
Migration `013_app_role_grants.sql` is idempotent and does nothing until the
role exists. `<PG>` below means
`docker exec -i aibroker-postgres psql -U aibroker -d aibroker -v ON_ERROR_STOP=1`.

The `aibroker_agent` role of the CLI agent workers is independent of this section: it is set up by `infra/agent-db-role/apply.sh`, and neither role depends on the other. See [Agent-worker role (aibroker_agent)](#agent-worker-role-aibroker_agent) at the end of this file.

## 0. Preconditions
- A fresh backup exists on the NAS stream (confirm with the backup owner, vera3; the local age check is off once the compose change that drops `MONITOR_BACKUP_DIR` is deployed) and a restore was tested.
- `<PG> -c "SELECT rolname, rolsuper FROM pg_roles WHERE rolname='aibroker'"` shows `t`.

## 1. Create the role (password from a secret, never in git)
```sh
APP_PW=$(openssl rand -hex 24)   # store as AIBROKER_APP_PASSWORD in the server .env
<PG> -c "CREATE ROLE aibroker_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD '$APP_PW';"
<PG> -c "GRANT CONNECT ON DATABASE aibroker TO aibroker_app;"
```

## 2. Grant DML
```sh
<PG> < infra/sql/migrations/013_app_role_grants.sql
```
Verify (the last statement must fail):
```sh
<PG> -c "SET ROLE aibroker_app; SELECT count(*) FROM projects; DROP TABLE projects;"
```

## 3. Point the app at it
In `docker-compose.yml`, for the api and worker services, change both URLs to
use `aibroker_app:${AIBROKER_APP_PASSWORD}`:
- `DATABASE_URL` (through pgbouncer) and `DIRECT_DATABASE_URL` (the LISTEN
  connection, straight to postgres).

PgBouncer runs `AUTH_TYPE: plain` with ONE backend credential in its own
`DATABASE_URL` env (`postgres://aibroker:...`), so every pooled connection is
currently the owner. Change that to `aibroker_app` with the same password and
use `-U aibroker_app` in its healthcheck. Then:
```sh
docker compose up -d pgbouncer api worker
```
Migrations keep being applied by hand as `-U aibroker`. Tables created by the
owner afterwards get app grants automatically (default privileges).

## 4. Verify
- `/health` is OK, a chat call succeeds, a deep job completes (exercises LISTEN and sequences).
- `<PG> -c "SELECT usename, count(*) FROM pg_stat_activity GROUP BY 1"` shows `aibroker_app` for the app.

## Rollback
Revert the compose URLs and the pgbouncer env to `aibroker`, then
`docker compose up -d pgbouncer api worker`. The role and grants are harmless
to leave. To remove them fully:
```sh
<PG> -c "ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM aibroker_app"
<PG> -c "ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM aibroker_app"
<PG> -c "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM aibroker_app"
<PG> -c "REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM aibroker_app"
<PG> -c "REVOKE ALL ON SCHEMA public FROM aibroker_app"
<PG> -c "REVOKE CONNECT ON DATABASE aibroker FROM aibroker_app"
<PG> -c "DROP ROLE aibroker_app"
```

## Agent-worker role (aibroker_agent)

The three CLI agent-worker containers (`aibroker-agent-worker`, `aibroker-agent-worker-claude2`,
`aibroker-agent-worker-codex`; see [agent-runs.md](../agent-runs.md)) connect as `aibroker_agent`. So does
`aibroker-agent-git`, which only reads, where the Claude executor is on.
This role is independent of `aibroker_app` above: either can be set up, used or removed without the
other. The definition is `infra/agent-db-role/role.sql`; the setup script is `infra/agent-db-role/apply.sh`.

Compose gives the workers `DATABASE_URL: ${AGENT_DATABASE_URL:-<owner URL>}`. Until the server step
writes `AGENT_DATABASE_URL` into the server `.env`, the workers keep the owner URL, so a deploy before
that step changes nothing. `docker-compose.executor-claude.yml` has no such fallback: `agent-git` and
`agent-worker-claude2` need the variable there and check that they are connected as this role.

### Order

1. Merge and deploy. The deploy ships code and compose only.
2. On the server, in the deployed checkout:
   ```sh
   cd /var/www/aibroker && bash infra/agent-db-role/apply.sh
   ```
   It needs Docker access and the host's existing `vera-nas-backup-ready` and
   `vera-direct-nas-backup` commands. The guarded encrypted NAS mount must be available; the
   script refuses the role change if a fresh direct backup cannot be verified.
3. Run the command the script prints for the running workers:
   `docker compose --profile agent up -d --no-deps <running workers>`. A worker takes the new URL only
   when it is recreated; it drains its runs first.

### What apply.sh does

In this order. It stops at the first failure and leaves the workers untouched.

1. **Preflight.** `.env` exists; `aibroker-postgres`, `aibroker-pgbouncer` and `aibroker-api` are running;
   `docker-compose.yml` reads `AGENT_DATABASE_URL`; pgbouncer `auth_type` is `plain`; the owner role is a superuser.
2. **Backup.** `vera-direct-nas-backup aibroker` makes a fresh PostgreSQL backup directly
   on the NAS, verifies the source/readback SHA256 and `pg_restore --list`, then publishes
   `COMPLETE`. The exact published path is printed for recovery. An unavailable NAS or failed
   verification stops before role/grant changes; there is no local fallback or daily-copy skip.
3. **Role and grants.** `role.sql` runs as the owner. It is idempotent.
4. **Password.** Generated on the server (`openssl rand -hex 32`), or kept from `.env` on a re-run. Postgres
   receives only a SCRAM-SHA-256 verifier (`scram_verifier.py`, computed in the api container) through
   `ALTER ROLE`. The password is never in argv, output or SQL.
5. **pgbouncer.** The role's line is written to the `auth_file` inside the container, then pgbouncer gets
   SIGHUP. No restart, so its network attachment stays.
6. **Verify.** Logs in as `aibroker_agent` through pgbouncer; `projects` shows no key hash; `api_keys` and
   `public.projects` are refused.
7. **.env.** `AGENT_DATABASE_URL` is written, and only after the login works. The file keeps its mode and
   owner. The script prints the variable name, never the value.
8. **Network check and next step.** Warns if `aibroker-pgbouncer` is not on `aibroker_agent_db`, then prints
   the recreate command for the running workers.

### Grants

Taken from `role.sql`. Nothing else in `public` is granted.

| Object | Agent role may | Notes |
|---|---|---|
| `public.deep_jobs` | SELECT; UPDATE of `capability`, `status`, `request`, `result_text`, `result_meta`, `error_message`, `retry_count`, `run_after`, `started_at`, `completed_at` | Row level security: sees only rows that have an `agent_runs` row. No INSERT, no DELETE. |
| `public.agent_runs` | SELECT; UPDATE of `workspace`, `session_id`, `resume_session_id`, `last_seq`, `last_event_at`, `outcome`, `billing_mode`, `usage_source`, `usage_input_tokens`, `usage_output_tokens`, `usage_cache_read_tokens`, `usage_turns`, `quota_waits` | `run_id`, `project_id`, `account_id` and `capability` are not writable. |
| `public.agent_run_events` | SELECT, INSERT | Append-only. |
| `public.agent_session_leases` | SELECT, INSERT, UPDATE, DELETE | Ownership, resume-session and Codex auth-refresh leases. The only lease table it can touch. |
| `public.deep_job_files` | INSERT, DELETE; SELECT of `job_id` only | Produced files are written, never read back. |
| `public.agent_login_status` | SELECT, INSERT, UPDATE | Login health. |
| `public.agent_login_sessions` | SELECT, UPDATE | Dashboard re-login. The dashboard, not the worker, inserts sessions. |
| `aibroker_agent.projects` (view) | SELECT | The only route to `projects`. Visible: `id`, `daily_cost_cap_usd`, `agent_enabled`, `agent_models`, `agent_accounts`. Every other column reads as NULL. Rebuilt by an event trigger on `ALTER TABLE`. |
| `public.agent_run_may_start(bigint, text)` | EXECUTE | Migration 044, `SECURITY DEFINER`, fixed `search_path`, not for PUBLIC. True only for a running nightly or video run whose stored queue equals the one asked for and whose project is active and holds the fixed scopes of that queue. Never returns the list, changes nothing. |
| Everything else, sequences included | nothing | Including `api_keys`, `usage_log`, `audit_log`, `public.projects`. |

The workers need no API key material and no project key hashes.

`is_active` reads as NULL through this view, so a restricted-role worker never refuses a disabled project
itself (NULL is "unknown", see [agent-runs.md](../agent-runs.md)). The LLM dispatcher ends pending runs of
disabled projects every few seconds (`fail_disabled_project_runs`). A run can still be claimed in the
roughly 5 s between a switch-off and that sweep. The grants are unchanged by this.

`allowed_scopes` reads as NULL too, and a worker never takes that for a permission. It asks
`public.agent_run_may_start` (see [agent-runs.md](../agent-runs.md)).

### Residual exposure

One role serves all three workers, so it does not separate them. The role still:

- reads the prompts, results and events of all agent runs of all projects and accounts;
- reads and writes the login session and login status rows of all accounts;
- writes the run and queue rows, including `capability` and `request`, so it can re-queue an agent-run
  job into the API walk or change the prompt of another project's run;
- learns by yes or no whether the project of an agent run holds the nightly or the video scope set. It cannot ask
  about any other scope. The function answers only for a running run, but this role can set the status and the queue;
- appends events to any agent run. So agent-git checks the commit ids and the branch of an event against its own
  store before it pushes, and the worker takes profile and project of an executor run from
  `agent_runs.executor_project_key`, which this role cannot write.

### A role per worker (not built)

It would limit an escape from one worker's CLI to the runs of that worker's login. It needs a migration; this
is only the design.

- One login role per worker, for example `aibroker_agent_claude2`, with the grants above and its own password
  and URL variable, so that no container can read another one's URL.
- Row level security on `agent_runs`: `USING` and `WITH CHECK (account_id = '<login>' AND capability = '<capability>')`.
  Both parts are needed: the Codex login is also called `owner`.
- `deep_jobs`, `agent_run_events` and `deep_job_files`: the row's run must be visible by that rule
  (`EXISTS (SELECT 1 FROM agent_runs ...)`), for reads and for writes.
- `agent_login_status`, `agent_login_sessions` and `agent_session_leases`: only rows of that provider and login. The lease
  key formats must be read first; they were not checked for this text.
- `agent-git`: a role with SELECT on `agent_runs`, `deep_jobs` and `agent_run_events` of executor runs, and no writes.
- Before building it, check every query a worker makes for rows of other logins (the sweep of lost runs, the login status
  loop, duplicate and session lookups) and measure the claim query with the policies on.

### pgbouncer recreate

The role's userlist entry lives inside the `aibroker-pgbouncer` container, so a recreate removes it.
After a recreate:

1. Reattach pgbouncer to the worker network (see [agent-runs.md](../agent-runs.md#owner-checklist-all-on-the-server-in-the-compose-project-directory), step 6).
2. Run `bash infra/agent-db-role/apply.sh sync` in the deployed checkout. It rewrites the entry from
   `AGENT_DATABASE_URL` in `.env` and verifies the login. The database is not changed.

### Rollback and removal

- **Rollback:** `bash infra/agent-db-role/apply.sh rollback` removes `AGENT_DATABASE_URL` from `.env`.
  Recreate the workers with the printed command; they connect as the owner again. The role stays. While
  `COMPOSE_FILE` names `docker-compose.executor-claude.yml` the script refuses: turn the Claude executor off first.
- **Removal:** after the rollback and the worker recreate, run `bash infra/agent-db-role/apply.sh drop`.
  It refuses while `AGENT_DATABASE_URL` is in `.env` or a worker container was created with the role's URL.
  It then runs `drop.sql`: removes the event trigger, the `deep_jobs` policies (row security off), the
  `aibroker_agent` schema with its view, the role, and its pgbouncer entry.

### Maintenance

- A worker change that touches a new table or column needs a line in `role.sql`. Otherwise
  `tests/test_agent_db_role.py` fails for the covered operations. Then re-run
  `bash infra/agent-db-role/apply.sh` on the server; it keeps the password.
- A migration that changes the type of, or drops, one of the five visible `projects` columns is blocked
  by the view dependency. Drop the view in the same session first (`DROP VIEW aibroker_agent.projects;`);
  the event trigger rebuilds it after the `ALTER TABLE`.

### Backups

`pg_dump` must run as a superuser, because a superuser bypasses row security. Otherwise the dump fails on
`deep_jobs`.

### Not verifiable before the real server

These are not checked by the repository: the deployed pgbouncer image's `auth_file` behaviour, the network
attachment of `aibroker-pgbouncer` to `aibroker_agent_db`, and the backup user. The first `apply.sh` run
on the server is the test of those.
