"""Owner totals for the retained API ledger and job queue, grouped without client payloads."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import text

from aibroker.db.engine import get_session
from aibroker.services.project_usage import _at, check_range

# Attempts keep their own date and cost. A queued request is counted on its job
# row when present, otherwise on the first visible attempt. Partition by project
# as callers may supply their own request ids. NULL ids have no grouping evidence.
_REPORT = """
WITH events AS (
    SELECT u.project_id AS pid, u.request_id AS rid,
           CASE WHEN u.request_id IS NULL THEN u.id END AS single_id,
           u.id AS event_id, u.created_at AS stamp, u.capability AS cap,
           0 AS is_job, 0 AS sub, 0 AS sub_ok, 0 AS job_ok,
           u.cost_usd AS usd, u.tokens_in AS tin, u.tokens_out AS tout,
           u.cache_read_tokens AS cached
    FROM usage_log u
    WHERE u.created_at >= :start AND u.created_at < :end
      AND (:all_projects OR u.project_id = :project_id)
    UNION ALL
    SELECT j.project_id, 'job-' || CAST(j.id AS VARCHAR(20)), NULL, j.id,
           j.created_at, j.capability, 1,
           CASE WHEN a.run_id IS NOT NULL OR j.capability LIKE 'agent:%' THEN 1 ELSE 0 END,
           CASE WHEN a.outcome = 'completed'
                     OR (a.outcome IS NULL AND j.capability LIKE 'agent:%' AND j.status = 'done')
                THEN 1 ELSE 0 END,
           CASE WHEN j.status = 'done' THEN 1 ELSE 0 END, 0, 0, 0, 0
    FROM deep_jobs j LEFT JOIN agent_runs a ON a.run_id = j.id AND a.project_id = j.project_id
    WHERE j.created_at >= :start AND j.created_at < :end
      AND (:all_projects OR j.project_id = :project_id)
), ranked AS (
    SELECT pid, cap, stamp, is_job, sub, sub_ok, job_ok, usd, tin, tout, cached,
           ROW_NUMBER() OVER (PARTITION BY pid, rid, single_id
                              ORDER BY is_job DESC, stamp, event_id) AS seq
    FROM events
)
SELECT p.name AS project, r.cap AS capability, date(r.stamp) AS day,
       SUM(CASE WHEN r.seq = 1 THEN 1 ELSE 0 END) AS requests,
       SUM(r.is_job) AS jobs, SUM(r.job_ok) AS jobs_done,
       SUM(1 - r.is_job) AS calls, SUM(r.usd) AS cost_usd,
       SUM(r.tin) AS tokens_in, SUM(r.tout) AS tokens_out, SUM(r.cached) AS cache_read_tokens,
       SUM(r.sub) AS subscription_runs, SUM(r.sub_ok) AS subscription_done
FROM ranked r LEFT JOIN projects p ON p.id = r.pid
GROUP BY p.name, r.cap, date(r.stamp)
"""
# No request ids, workflow names, labels or account metadata leave the database.
_COVERAGE = """
SELECT (SELECT MIN(created_at) FROM usage_log WHERE :all_projects OR project_id = :project_id) AS api_first,
       (SELECT MAX(created_at) FROM usage_log WHERE :all_projects OR project_id = :project_id) AS api_last,
       (SELECT MIN(created_at) FROM deep_jobs WHERE :all_projects OR project_id = :project_id) AS jobs_first,
       (SELECT MAX(created_at) FROM deep_jobs WHERE :all_projects OR project_id = :project_id) AS jobs_last,
       MIN(j.created_at) AS subscriptions_first, MAX(j.created_at) AS subscriptions_last
FROM deep_jobs j LEFT JOIN agent_runs a ON a.run_id = j.id AND a.project_id = j.project_id
WHERE (a.run_id IS NOT NULL OR j.capability LIKE 'agent:%')
  AND (:all_projects OR j.project_id = :project_id)
"""
_COUNTS = ("requests", "jobs", "jobs_done", "calls", "subscription_runs", "subscription_done",
           "tokens_in", "tokens_out", "cache_read_tokens")


def _empty() -> dict[str, Any]:
    return {**dict.fromkeys(_COUNTS, 0), "cost_usd": Decimal(0)}


def _metrics(row: dict[str, Any]) -> dict[str, Any]:
    ratio = row["cache_read_tokens"] / row["tokens_in"] if row["tokens_in"] else None
    return {**row, "cost_usd": round(float(row["cost_usd"]), 6),
            "cache_hit_ratio": round(ratio, 4) if ratio is not None else None}


def _utc(value: datetime | str | None) -> str | None:
    return datetime.fromisoformat(str(value)).isoformat() + "Z" if value is not None else None


async def owner_usage(start: date, end: date, *, project_id: int | None = None) -> dict[str, Any]:
    """Return grouped aggregates for a half-open UTC window and observed source bounds."""
    check_range(start, end)
    scope = {"all_projects": project_id is None, "project_id": project_id}
    async with get_session() as session:
        rows = (await session.execute(text(_REPORT), {**scope, "start": _at(start), "end": _at(end)})).all()
        bounds = (await session.execute(text(_COVERAGE), scope)).mappings().one()

    total = _empty()
    groups: dict[str, dict[str, dict[str, Any]]] = {
        key: defaultdict(_empty) for key in ("project", "day", "capability")}
    for row in rows:
        for bucket in (total, groups["project"][row.project or "(unattributed)"],
                       groups["day"][str(row.day)], groups["capability"][row.capability or "other"]):
            for name in _COUNTS:
                bucket[name] += int(getattr(row, name))
            bucket["cost_usd"] += Decimal(str(row.cost_usd))
    return {
        "scope": "owner" if project_id is None else "project", "from": start.isoformat(), "to": end.isoformat(),
        "currency": "USD", "subscription_cost_usd": None,
        "coverage": {source: {"first": _utc(bounds[source + "_first"]),
                              "last": _utc(bounds[source + "_last"])}
                     for source in ("api", "jobs", "subscriptions")},
        "total": _metrics(total),
        **{"by_" + name: [{name: label, **_metrics(bucket)}
                          for label, bucket in sorted(group.items())]
           for name, group in groups.items()},
    }
