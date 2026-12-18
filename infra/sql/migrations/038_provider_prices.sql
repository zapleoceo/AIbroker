-- Owner-maintained provider prices (038): the console "Прайс" editor and Vivix A1 billing.
-- A NULL usd_per_unit means the price is not set: Vivix A1 jobs still run, their cost is
-- recorded as unknown and settled once the owner enters the price.
--
-- Order: apply BEFORE deploying the code that reads it, then set VIVIX_A1_ENABLED=1:
--   docker exec -i aibroker-postgres psql -v ON_ERROR_STOP=1 -U aibroker aibroker \
--     < /var/www/aibroker/infra/sql/migrations/038_provider_prices.sql
-- Idempotent, additive. Rollback: deploy the previous code; the table can stay.
SET lock_timeout = '5s';
CREATE TABLE IF NOT EXISTS provider_prices (
  provider       VARCHAR(50)  NOT NULL,
  model          VARCHAR(120) NOT NULL,
  variant        VARCHAR(32)  NOT NULL,
  unit           VARCHAR(32)  NOT NULL,
  usd_per_unit   NUMERIC(24,8) CHECK (usd_per_unit IS NULL OR usd_per_unit >= 0),
  source         TEXT NOT NULL DEFAULT '',
  note           TEXT NOT NULL DEFAULT '',
  effective_date DATE,
  updated_at     TIMESTAMP NOT NULL DEFAULT now(),
  PRIMARY KEY (provider, model, variant)
);
RESET lock_timeout;
