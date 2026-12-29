-- Apply only after 046 AND 048, and after every API and worker runs the path/slot admission code.
-- The release accompanying 046 alone must still keep the old index.
-- Same command as 046, not in a transaction. Only an index goes, no data.
-- Back to one run per project: let the runs end, apply 036 again, then deploy the older commit (its schema
-- gate asks for this index).
DROP INDEX CONCURRENTLY IF EXISTS ux_agent_runs_executor_project;
