-- The last quota measurement of a subscription login, next to its login status:
-- {"measured_at": naive UTC, "windows": [{"window", "percent_used", "resets_at"}]}.
-- Apply after 027 and before code that reads this column. No new table grants. Idempotent.
SET lock_timeout = '5s';
ALTER TABLE agent_login_status ADD COLUMN IF NOT EXISTS quota_reading JSONB;
RESET lock_timeout;
