-- Removes everything role.sql created. Run as the superuser owner, AFTER the agent workers
-- stopped using the role (apply.sh drop does the checks; docs/runbooks/db-roles.md).
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL aibroker.allow_destructive_ddl = 'on';   -- DROP SCHEMA guard (migration 012)

DROP EVENT TRIGGER IF EXISTS aibroker_agent_projects_view;
DROP POLICY IF EXISTS deep_jobs_aibroker_agent ON public.deep_jobs;
DROP POLICY IF EXISTS deep_jobs_not_aibroker_agent ON public.deep_jobs;
ALTER TABLE public.deep_jobs DISABLE ROW LEVEL SECURITY;
DROP SCHEMA IF EXISTS aibroker_agent CASCADE;
DO $role$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aibroker_agent') THEN
    DROP OWNED BY aibroker_agent;
    DROP ROLE aibroker_agent;
  END IF;
END
$role$;

COMMIT;
