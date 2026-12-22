-- Model table (042): which models the broker serves, managed from the owner console
-- (/management/models). Additive: two new tables.
--
-- broker_models is filled by the api at its next start (or within 10 s when it already runs the new
-- code) from the list in the code, so nothing changes at release. While it is empty or missing the
-- broker uses the list in the code. No row holds a credential: broker_providers.key_id only points
-- at an existing api_keys row.
--
-- Order: before or after the code, both work. Run with
--   docker exec -i aibroker-postgres psql -v ON_ERROR_STOP=1 -U aibroker aibroker \
--     < /var/www/aibroker/infra/sql/migrations/042_broker_models.sql
--
-- Idempotent. Rollback: deploy the previous code; the tables can stay.
SET lock_timeout = '5s';
CREATE TABLE IF NOT EXISTS broker_providers (
  name VARCHAR(40) PRIMARY KEY,
  base_url VARCHAR(300) NOT NULL,
  key_id BIGINT REFERENCES api_keys(id) ON DELETE SET NULL,
  created_at TIMESTAMP NOT NULL DEFAULT now(),
  updated_at TIMESTAMP NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS broker_models (
  id VARCHAR(160) PRIMARY KEY,
  provider VARCHAR(50) NOT NULL,
  source VARCHAR(8) NOT NULL DEFAULT 'owner',
  pricing VARCHAR(16) NOT NULL DEFAULT 'unknown',
  input_usd_per_mtok DOUBLE PRECISION,
  output_usd_per_mtok DOUBLE PRECISION,
  cache_read_usd_per_mtok DOUBLE PRECISION,
  usd_per_minute DOUBLE PRECISION,
  usd_per_kchar DOUBLE PRECISION,
  capabilities JSONB NOT NULL DEFAULT '[]',
  tools BOOLEAN,
  context_tokens INTEGER,
  enabled BOOLEAN NOT NULL DEFAULT FALSE,
  verified BOOLEAN NOT NULL DEFAULT FALSE,
  probe_status VARCHAR(8) NOT NULL DEFAULT 'never',
  probe_error VARCHAR(400),
  probed_at TIMESTAMP,
  note TEXT NOT NULL DEFAULT '',
  created_at TIMESTAMP NOT NULL DEFAULT now(),
  updated_at TIMESTAMP NOT NULL DEFAULT now(),
  CONSTRAINT ck_broker_models_source CHECK (source IN ('code', 'owner')),
  CONSTRAINT ck_broker_models_probe CHECK (probe_status IN ('never', 'queued', 'running', 'ok', 'failed'))
);
-- The subscription workers read the list and write the result of a probe they ran.
DO $grants$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aibroker_agent') THEN
    GRANT SELECT ON broker_models, broker_providers TO aibroker_agent;
    GRANT UPDATE (enabled, verified, probe_status, probe_error, probed_at, updated_at)
      ON broker_models TO aibroker_agent;
  END IF;
END
$grants$;
RESET lock_timeout;
