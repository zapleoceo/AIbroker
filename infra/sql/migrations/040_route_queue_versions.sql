-- Route queue versions (040): the steps of a queue, one row per version (T1 §5.1, part B1).
-- steps: JSON array of 1..5 {provider, model, tier, timeout_ms}; the broker checks the rules
-- (distinct providers for steps 2-3, model serves the capability, sum(timeout_ms) <= deadline_ms)
-- when it reads a version too, so a bad row is refused, never half-run.
-- status: draft | active | retired; route_queues.active_version points at the active one.
--
-- Order: after 039, before the code. Run with
--   docker exec -i aibroker-postgres psql -v ON_ERROR_STOP=1 -U aibroker aibroker \
--     < /var/www/aibroker/infra/sql/migrations/040_route_queue_versions.sql
--
-- Idempotent. Rollback: deploy the previous code; the table can stay.
SET lock_timeout = '5s';
CREATE TABLE IF NOT EXISTS route_queue_versions (
  name VARCHAR(64) NOT NULL REFERENCES route_queues(name) ON DELETE CASCADE,
  version INTEGER NOT NULL,
  status VARCHAR(16) NOT NULL DEFAULT 'draft',
  capability VARCHAR(30) NOT NULL,
  steps JSONB NOT NULL,
  deadline_ms INTEGER NOT NULL,
  hedge_after_ms INTEGER,
  max_concurrency INTEGER,
  budget_usd_day NUMERIC(12, 4),
  data_policy VARCHAR(16) NOT NULL DEFAULT 'personal_ok',
  json_required BOOLEAN NOT NULL DEFAULT FALSE,
  created_by VARCHAR(128),
  created_at TIMESTAMP NOT NULL DEFAULT now(),
  note TEXT,
  PRIMARY KEY (name, version),
  CONSTRAINT ck_route_queue_versions_status CHECK (status IN ('draft', 'active', 'retired')),
  CONSTRAINT ck_route_queue_versions_policy CHECK (data_policy IN ('personal_ok', 'no_personal')),
  CONSTRAINT ck_route_queue_versions_deadline CHECK (deadline_ms > 0),
  CONSTRAINT ck_route_queue_versions_concurrency CHECK (max_concurrency IS NULL OR max_concurrency > 0)
);
RESET lock_timeout;
