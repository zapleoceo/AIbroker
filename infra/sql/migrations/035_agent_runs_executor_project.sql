-- Order (docs/deploy-ops.md#schema-migrations): apply BEFORE deploying the code that reads it. The ORM
-- selects every agent_runs column, so code without this column applied fails every agent-run read:
--   docker exec -i aibroker-postgres psql -v ON_ERROR_STOP=1 -U aibroker aibroker \
--     < /var/www/aibroker/infra/sql/migrations/035_agent_runs_executor_project.sql
-- Run it with `psql -v ON_ERROR_STOP=1 -f` (autocommit per statement), NOT `psql -1` / a wrapping
-- transaction: CREATE INDEX CONCURRENTLY cannot run inside one.
--
-- Profile agent-executor (docs/agent-runs.md#profile-agent-executor): at most ONE unfinished run per
-- project key, enforced by the database so two concurrent submits cannot both pass the submit check.
--   executor_project_key  the run's project key; NULL for every ephemeral run (all existing rows)
--   ux_agent_runs_executor_project  unique while the run is unfinished (outcome IS NULL); a finished run
--                                   leaves the index by itself when its terminal event sets outcome
--
-- Cost: a nullable ADD COLUMN is metadata-only; lock_timeout makes it fail fast instead of queueing
-- behind a long transaction. The partial index covers no existing row, so the build is tiny.
SET lock_timeout = '5s';
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS executor_project_key VARCHAR(63);
-- lock_timeout must NOT cover the index build: a CONCURRENTLY build that times out leaves an INVALID
-- index that `IF NOT EXISTS` then silently skips. If that happens:
--   DROP INDEX CONCURRENTLY IF EXISTS ux_agent_runs_executor_project;  and re-run.
-- Post-check (must say indisvalid = t):
--   SELECT indexrelid::regclass, indisvalid FROM pg_index
--   WHERE indexrelid = 'ux_agent_runs_executor_project'::regclass;
RESET lock_timeout;
CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS ux_agent_runs_executor_project
  ON agent_runs (executor_project_key) WHERE executor_project_key IS NOT NULL AND outcome IS NULL;
