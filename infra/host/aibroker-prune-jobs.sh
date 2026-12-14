#!/usr/bin/env bash
# Host copy: /usr/local/bin/aibroker-prune-jobs.sh, run by root's crontab (infra/host/crontab.root).
# deep_jobs grows without bound: keep 7 days of finished jobs (their results were collected long
# ago), never touch pending ones. A plain VACUUM returns the space without blocking the broker.
set -euo pipefail
docker exec aibroker-postgres psql -U aibroker -d aibroker -c   "DELETE FROM deep_jobs WHERE status IN ('done','error') AND created_at < now() - interval '7 days'"
docker exec aibroker-postgres psql -U aibroker -d aibroker -c 'VACUUM ANALYZE deep_jobs'
echo "[$(date)] deep_jobs: $(docker exec aibroker-postgres psql -U aibroker -d aibroker -tAc "SELECT count(*)||' rows, '||pg_size_pretty(pg_total_relation_size('deep_jobs')) FROM deep_jobs")"
