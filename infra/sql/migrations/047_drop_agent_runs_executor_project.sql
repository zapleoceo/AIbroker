-- Apply AFTER the deploy of the code that comes with 046: from then on several Codex runs share a project.
-- Same command as 046, not in a transaction. Only an index goes, no data.
-- Back to one run per project: let the runs end, apply 036 again, then deploy the older commit (its schema
-- gate asks for this index).
DROP INDEX CONCURRENTLY IF EXISTS ux_agent_runs_executor_project;
