-- Drain executor runs, deploy the slot-aware workers and agent-git together, then apply outside a
-- transaction. Only an index is removed. Until this runs, a second Claude run per project returns 409.
DROP INDEX CONCURRENTLY IF EXISTS ux_agent_runs_claude_executor_project;
-- Rollback: drain all runs, reapply 046, then deploy the older workers and agent-git together.
