-- The scope check of the subscription workers, right before a nightly or video run starts.
-- Their database role sees projects.allowed_scopes as NULL (infra/agent-db-role/role.sql). This function
-- answers yes or no for ONE run that is being executed. It never shows the list and cannot change it.
--
-- False: unknown, waiting or finished run; inactive or missing project; no list, an incomplete list; no
-- scope asked for. The project comes from agent_runs.project_id, which the worker role cannot write.
--
-- Order: BEFORE the code. Without it the new workers refuse nightly and video runs ("scope check
-- unavailable"); older code ignores it. Run as the superuser owner:
--   docker exec -i aibroker-postgres psql -v ON_ERROR_STOP=1 -U aibroker aibroker \
--     < /var/www/aibroker/infra/sql/migrations/044_agent_run_has_scopes.sql
--
-- Idempotent. Rollback: deploy the previous code; the function can stay.
-- To remove it: DROP FUNCTION public.agent_run_has_scopes(bigint, text[]);
BEGIN;
SET LOCAL lock_timeout = '5s';
CREATE OR REPLACE FUNCTION public.agent_run_has_scopes(p_run_id bigint, p_needed text[]) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
  SELECT coalesce((
    SELECT p.is_active
       AND cardinality(p_needed) > 0
       AND array_position(p_needed, NULL) IS NULL
       AND jsonb_typeof(p.allowed_scopes) = 'array'
       AND p.allowed_scopes ?& p_needed
      FROM public.agent_runs r
      JOIN public.deep_jobs j ON j.id = r.run_id AND j.project_id = r.project_id
      JOIN public.projects p ON p.id = r.project_id
     WHERE r.run_id = p_run_id AND r.outcome IS NULL AND j.status = 'running'), false)
$fn$;
REVOKE ALL ON FUNCTION public.agent_run_has_scopes(bigint, text[]) FROM PUBLIC;
DO $grants$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aibroker_agent') THEN
    GRANT EXECUTE ON FUNCTION public.agent_run_has_scopes(bigint, text[]) TO aibroker_agent;
  END IF;
END
$grants$;
COMMIT;
