-- Store the worker's own discovery and proof alongside its existing login status.
-- Apply after 027 and before code that reads these columns. No new table grants.
SET lock_timeout = '5s';
ALTER TABLE agent_login_status
    ADD COLUMN IF NOT EXISTS model_discovery_at TIMESTAMP,
    ADD COLUMN IF NOT EXISTS model_discovery JSONB;
RESET lock_timeout;
