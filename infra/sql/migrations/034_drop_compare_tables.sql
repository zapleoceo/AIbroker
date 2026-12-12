-- Drop the compare_requests / compare_results tables (034). DESTRUCTIVE: all rows are lost.
--
-- BACK UP BOTH TABLES FIRST. The dump holds user prompts and IP addresses: keep it private.
--   docker exec aibroker-postgres pg_dump -U aibroker -t compare_requests -t compare_results \
--     aibroker > /root/aibroker-compare-tables.sql
--
-- Apply AFTER the code without the compare models is deployed, and only by hand. The guard from
-- migration 012 refuses DROP TABLE unless the session allows it. This file deliberately does NOT
-- set the flag: the operator passes it for this one run (without it, nothing is dropped):
--   docker exec -i -e PGOPTIONS='-c aibroker.allow_destructive_ddl=on' aibroker-postgres \
--     psql -v ON_ERROR_STOP=1 -U aibroker aibroker \
--     < /var/www/aibroker/infra/sql/migrations/034_drop_compare_tables.sql
--
-- Idempotent. Projects, jobs and usage_log rows are not touched.
BEGIN;
DROP TABLE IF EXISTS compare_results;
DROP TABLE IF EXISTS compare_requests;
COMMIT;
