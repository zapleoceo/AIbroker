-- Several unfinished Codex runs of one project (docs/agent-runs.md#profile-agent-executor). The database keeps
-- "one unfinished run per project" for Claude only. Apply BEFORE the merge:
--   docker exec -i aibroker-postgres psql -v ON_ERROR_STOP=1 -U aibroker aibroker < this file
-- Not in a transaction (CONCURRENTLY). The old index of 036 stays until 047: the running code expects it, and
-- until it is gone a second Codex run of a project is still refused with 409.
-- Post-check: indisvalid = t for ux_agent_runs_claude_executor_project. An INVALID one is dropped first
-- (DROP INDEX CONCURRENTLY IF EXISTS ux_agent_runs_claude_executor_project;), then this runs again.
CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS ux_agent_runs_claude_executor_project
  ON agent_runs (executor_project_key)
  WHERE executor_project_key IS NOT NULL AND outcome IS NULL AND capability = 'agent:claude';
