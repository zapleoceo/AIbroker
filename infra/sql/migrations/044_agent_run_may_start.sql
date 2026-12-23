-- The scope check of the subscription workers, right before a nightly or video run starts.
-- Their database role sees projects.allowed_scopes as NULL (infra/agent-db-role/role.sql). This function
-- answers yes or no for ONE run that is being executed. The caller names only the run: the queue comes from
-- the run's own handoff and the scopes each queue needs are fixed here, equal to QUEUE_SCOPES in
-- src/aibroker/providers/subscriptions.py (tests/test_init_sql_mirrors_migrations.py compares them).
--
-- False: any other or missing queue; unknown, waiting or finished run; inactive or missing project; no list
-- or an incomplete one. The project comes from agent_runs.project_id, which the worker role cannot write.
--
-- Order: BEFORE the code. Without it the new workers refuse nightly and video runs ("scope check
-- unavailable"); older code ignores it. Run as the superuser owner:
--   docker exec -i aibroker-postgres psql -v ON_ERROR_STOP=1 -U aibroker aibroker \
--     < /var/www/aibroker/infra/sql/migrations/044_agent_run_may_start.sql
--
-- Idempotent. Rollback: deploy the previous code; the function can stay.
-- To remove it: DROP FUNCTION public.agent_run_may_start(bigint);
BEGIN;
SET LOCAL lock_timeout = '5s';
CREATE OR REPLACE FUNCTION public.agent_run_may_start(p_run_id bigint) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
  SELECT coalesce((
    SELECT p.is_active
       AND jsonb_typeof(p.allowed_scopes) = 'array'
       AND p.allowed_scopes ?& CASE j.request #>> '{client_job,route,queue}'
             WHEN 'agent.office.nightly' THEN ARRAY['llm:agent', 'llm:chat']
             WHEN 'video.recognize' THEN ARRAY['llm:agent', 'llm:vision']
           END
      FROM public.agent_runs r
      JOIN public.deep_jobs j ON j.id = r.run_id AND j.project_id = r.project_id
      JOIN public.projects p ON p.id = r.project_id
     WHERE r.run_id = p_run_id AND r.outcome IS NULL AND j.status = 'running'), false)
$fn$;
REVOKE ALL ON FUNCTION public.agent_run_may_start(bigint) FROM PUBLIC;
DO $grants$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aibroker_agent') THEN
    GRANT EXECUTE ON FUNCTION public.agent_run_may_start(bigint) TO aibroker_agent;
  END IF;
END
$grants$;
COMMIT;
