-- Apply before enabling catalog discovery. Previous code can read the extra source.
BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE broker_models DROP CONSTRAINT ck_broker_models_source;
ALTER TABLE broker_models ADD CONSTRAINT ck_broker_models_source
  CHECK (source IN ('code', 'owner', 'catalog'));
COMMIT;
