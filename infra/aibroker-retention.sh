#!/bin/bash
# Retention for the broker database (owner decision 2026-12-12: 90 days).
# Runs nightly on the server; install and restore steps: docs/deploy-ops.md "Retention".
# --dry-run prints how many rows each rule would delete and deletes nothing.
set -euo pipefail

DAYS="${RETENTION_DAYS:-90}"
case "$DAYS" in ''|*[!0-9]*) echo "RETENTION_DAYS must be a whole number" >&2; exit 2 ;; esac
# the monthly caps add up the usage_log rows of the current month
[ "$DAYS" -ge 35 ] || { echo "RETENTION_DAYS below 35 would cut into monthly budgets" >&2; exit 2; }

DRY=0
case "${1:-}" in
    "") ;;
    --dry-run) DRY=1 ;;
    *) echo "usage: $0 [--dry-run]" >&2; exit 2 ;;
esac

CONTAINER="${AIBROKER_PG_CONTAINER:-aibroker-postgres}"
sql() { docker exec "$CONTAINER" psql -v ON_ERROR_STOP=1 -U aibroker -d aibroker -tAc "$1"; }

OLD="now() - interval '$DAYS days'"
OLD_UTC="(now() at time zone 'utc') - interval '$DAYS days'"   # usage_log stores naive UTC
NOW_UTC="(now() at time zone 'utc')"

# table|rows that go. Events first: deleting a job would cascade to them anyway.
RULES=(
    "usage_log|created_at < $OLD_UTC"
    "agent_run_events|ts < $OLD"
    "deep_jobs|status NOT IN ('pending', 'running') AND created_at < $OLD"
    "deep_job_files|expires_at < $NOW_UTC"
)

echo "retention: $(date -u +%FT%TZ) days=$DAYS dry_run=$DRY"
for rule in "${RULES[@]}"; do
    table="${rule%%|*}"
    where="${rule#*|}"
    # assign first: a failing psql inside `echo "$(...)"` would not stop the script
    if [ "$DRY" -eq 1 ]; then
        out="$(sql "SELECT count(*) FROM $table WHERE $where")"
        echo "$table: would delete $out"
    else
        out="$(sql "DELETE FROM $table WHERE $where")"
        echo "$table: $out"
        # PARALLEL 0: parallel workers need more /dev/shm than the postgres container has
        sql "VACUUM (PARALLEL 0, ANALYZE) $table" >/dev/null
    fi
done
