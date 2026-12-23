-- Restricted Postgres role of the CLI agent-worker containers (docs/runbooks/db-roles.md).
--
-- Run as the superuser owner (`aibroker`); apply.sh next to this file does that. Idempotent,
-- contains NO password: apply.sh sets it. Running it changes nothing for the api, the monitor
-- or a worker still connecting as `aibroker` (a superuser bypasses grants and row security).
--
-- Re-running converges: table grants are revoked first, then granted again. The test
-- tests/test_agent_db_role_postgres.py runs every worker database operation under this role;
-- a worker that starts touching a new table or column needs a line here.
BEGIN;
-- ENABLE ROW LEVEL SECURITY / CREATE POLICY lock deep_jobs exclusively for an instant: fail fast
-- behind a long transaction instead of queueing every job query behind this script.
SET LOCAL lock_timeout = '5s';

DO $role$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aibroker_agent') THEN
    CREATE ROLE aibroker_agent LOGIN;
  END IF;
  EXECUTE format('GRANT CONNECT ON DATABASE %I TO aibroker_agent', current_database());
END
$role$;
ALTER ROLE aibroker_agent LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT;

-- A schema of its own, searched BEFORE public: it holds the masked view of `projects`.
CREATE SCHEMA IF NOT EXISTS aibroker_agent;
GRANT USAGE ON SCHEMA public TO aibroker_agent;
GRANT USAGE ON SCHEMA aibroker_agent TO aibroker_agent;
ALTER ROLE aibroker_agent SET search_path = aibroker_agent, public;

REVOKE ALL ON ALL TABLES IN SCHEMA public FROM aibroker_agent;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM aibroker_agent;

-- The queue row: claim, requeue, quota parking, client-tool handoff, terminal state and the
-- subscription-first hand-back to the API walk. No INSERT or DELETE.
GRANT SELECT ON public.deep_jobs TO aibroker_agent;
GRANT UPDATE (capability, status, request, result_text, result_meta, error_message, retry_count,
              run_after, started_at, completed_at) ON public.deep_jobs TO aibroker_agent;
-- The run side row. run_id, project_id, account_id and capability are not writable.
GRANT SELECT ON public.agent_runs TO aibroker_agent;
GRANT UPDATE (workspace, session_id, resume_session_id, last_seq, last_event_at, outcome,
              billing_mode, usage_source, usage_input_tokens, usage_output_tokens,
              usage_cache_read_tokens, usage_turns, quota_waits) ON public.agent_runs TO aibroker_agent;
-- Events are append-only.
GRANT SELECT, INSERT ON public.agent_run_events TO aibroker_agent;
-- Ownership, resume-session and Codex auth-refresh leases.
GRANT SELECT, INSERT, UPDATE, DELETE ON public.agent_session_leases TO aibroker_agent;
-- Produced files: written (rows of the job replaced), never read back.
GRANT INSERT, DELETE ON public.deep_job_files TO aibroker_agent;
GRANT SELECT (job_id) ON public.deep_job_files TO aibroker_agent;
-- Login health and dashboard re-login (the dashboard, not the worker, inserts sessions).
GRANT SELECT, INSERT, UPDATE ON public.agent_login_status TO aibroker_agent;
GRANT SELECT, UPDATE ON public.agent_login_sessions TO aibroker_agent;
-- Model list (migration 042): read it, and write the result of a probe this worker ran.
DO $models$
BEGIN
  IF to_regclass('public.broker_models') IS NOT NULL THEN
    GRANT SELECT ON public.broker_models, public.broker_providers TO aibroker_agent;
    GRANT UPDATE (enabled, verified, probe_status, probe_error, probed_at, updated_at)
      ON public.broker_models TO aibroker_agent;
  END IF;
END
$models$;
-- Yes/no scope check of the run being executed (migration 044 creates it and grants the same).
DO $scopes$
BEGIN
  IF to_regprocedure('public.agent_run_has_scopes(bigint,text[])') IS NOT NULL THEN
    REVOKE ALL ON FUNCTION public.agent_run_has_scopes(bigint, text[]) FROM PUBLIC;
    GRANT EXECUTE ON FUNCTION public.agent_run_has_scopes(bigint, text[]) TO aibroker_agent;
  END IF;
END
$scopes$;
-- No sequence: the worker never inserts into a table with a generated id.

-- deep_jobs also holds every LLM job of every project (prompts and answers). The agent role
-- sees only rows that have an agent_runs side row; every other role keeps seeing all rows.
ALTER TABLE public.deep_jobs ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS deep_jobs_not_aibroker_agent ON public.deep_jobs;
CREATE POLICY deep_jobs_not_aibroker_agent ON public.deep_jobs
  USING (current_user <> 'aibroker_agent');
DROP POLICY IF EXISTS deep_jobs_aibroker_agent ON public.deep_jobs;
CREATE POLICY deep_jobs_aibroker_agent ON public.deep_jobs TO aibroker_agent
  USING (EXISTS (SELECT 1 FROM public.agent_runs r WHERE r.run_id = deep_jobs.id));

-- `projects`: the worker's ORM selects whole rows, so it needs every column name, but only
-- these five values. Every other column (key hash and prefix, owner e-mail, sign-up data,
-- notes, and any column added later) reads as NULL; public.projects itself is not granted.
CREATE OR REPLACE FUNCTION aibroker_agent.refresh_projects_view() RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog AS $fn$
DECLARE
  visible constant text[] := ARRAY['id', 'daily_cost_cap_usd', 'agent_enabled', 'agent_models',
                                   'agent_accounts'];
  cols text;
BEGIN
  SELECT string_agg(CASE WHEN a.attname::text = ANY (visible) THEN quote_ident(a.attname)
                         ELSE format('NULL::%s AS %I', format_type(a.atttypid, a.atttypmod), a.attname)
                    END, ', ' ORDER BY a.attnum)
    INTO cols
    FROM pg_attribute a
   WHERE a.attrelid = 'public.projects'::regclass AND a.attnum > 0 AND NOT a.attisdropped;
  DROP VIEW IF EXISTS aibroker_agent.projects;
  EXECUTE format('CREATE VIEW aibroker_agent.projects AS SELECT %s FROM public.projects', cols);
  GRANT SELECT ON aibroker_agent.projects TO aibroker_agent;
END
$fn$;
SELECT aibroker_agent.refresh_projects_view();

-- A later migration that alters `projects` rebuilds the view by itself: without this, a new
-- column would break every run until this file was re-run by hand.
CREATE OR REPLACE FUNCTION aibroker_agent.on_projects_altered() RETURNS event_trigger
LANGUAGE plpgsql AS $fn$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_event_trigger_ddl_commands() c
              WHERE c.objid = to_regclass('public.projects')) THEN
    PERFORM aibroker_agent.refresh_projects_view();
  END IF;
END
$fn$;
DROP EVENT TRIGGER IF EXISTS aibroker_agent_projects_view;
CREATE EVENT TRIGGER aibroker_agent_projects_view ON ddl_command_end
  WHEN TAG IN ('ALTER TABLE') EXECUTE FUNCTION aibroker_agent.on_projects_altered();

COMMIT;
