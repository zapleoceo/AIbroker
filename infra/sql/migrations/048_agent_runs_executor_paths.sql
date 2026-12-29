-- API-owned reservation. The worker can read it, but its UPDATE grants remain column-specific.
-- Apply before deploying code that reads the reservation and before dropping the old index in 047.
-- Existing runs have no declared scope and continue to reserve their entire repository.
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS executor_paths JSONB NOT NULL DEFAULT '[]'::jsonb;
