-- Worker-death counter (035). Additive: one NOT NULL column with a constant DEFAULT
-- (metadata-only on Postgres >= 11, no table rewrite). Existing rows start at 0.
-- deep_jobs.worker_deaths counts the runs of a job lost to a dead worker (stale reclaim or media
-- parking); the per-capability reclaim cap is compared with it, not with retry_count.
--
-- Order: apply this BEFORE deploying the code (the ORM names the column, so new code fails on a DB
-- without it; see "Migrations vs pgbouncer prepared statements" in docs/deploy-ops.md). Run it with
--   docker exec -i aibroker-postgres psql -v ON_ERROR_STOP=1 -U aibroker aibroker \
--     < /var/www/aibroker/infra/sql/migrations/035_deep_jobs_worker_deaths.sql
--
-- Idempotent. Code from before this change ignores the column (explicit column lists).
-- Rollback: deploy the previous code first; the column can stay.
SET lock_timeout = '5s';
ALTER TABLE deep_jobs ADD COLUMN IF NOT EXISTS worker_deaths INTEGER NOT NULL DEFAULT 0;
RESET lock_timeout;
