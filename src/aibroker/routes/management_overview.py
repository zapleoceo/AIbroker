"""Aggregate-only overview for the console. No job payloads, key labels or request IDs."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import text

from aibroker.agent.redact import redact
from aibroker.db import get_session
from aibroker.providers.public_errors import scrub_secrets
from aibroker.routes import dashboard_queries as q
from aibroker.routes.dashboard_data import _fetch_keys, _fetch_projects
from aibroker.routes.dashboard_labels import key_status
from aibroker.routes.dashboard_requests import RequestFilter
from aibroker.routes.dashboard_views import group_by_provider


def _name(value: str) -> str:
    return scrub_secrets(redact(value))[:160]


async def _requests(start: datetime, end: datetime, bucket: str) -> dict[datetime, tuple[int, int, int]]:
    """Use the journal's final state, including queue jobs without provider attempts."""
    dialect = await q._dialect()
    cte, binds = RequestFilter(start=start, end=end).sql(dialect=dialect, paged=False)
    expr = q._bucket_sql(bucket, dialect, "sort_time")
    sql = (f"{cte} SELECT {expr} AS b, COUNT(*) AS n, "
           "SUM(CASE WHEN state = 'failed' THEN 1 ELSE 0 END) AS failed, "
           "SUM(CASE WHEN state = 'ok' THEN 1 ELSE 0 END) AS ok "
           "FROM pg WHERE sort_time >= :w_start AND sort_time < :w_end GROUP BY b")
    async with get_session() as db:
        rows = (await db.execute(text(sql), binds)).all()
    return {at: (int(row.n), int(row.failed), int(row.ok)) for row in rows if (at := q._dt(row.b))}


async def _overview_data(period: str) -> dict[str, Any]:
    end = q._utc_now()
    span = timedelta(days={"24h": 1, "7d": 7, "30d": 30}[period])
    start = end - span
    bucket = "hour" if period == "24h" else "day"
    # Bound parallelism. Dashboard queries use one session each.
    traffic, series, current = await q.gather(
        _requests(start, end, bucket), q.time_series(start, end, bucket), q.range_totals(start, end))
    models, p95, previous = await q.gather(
        q.usage_by_model_series(start, end, bucket), q.latency_percentile(start, end),
        q.range_totals(start - span, start))
    projects, stats, jobs = await q.gather(
        _fetch_projects(), q.project_range_stats(start, end, bucket), q.job_overview())
    keys, activity = await q.gather(_fetch_keys(), q.provider_activity(end - timedelta(hours=1)))
    groups = group_by_provider([{"key": key, "status": key_status(key, end)} for key in keys], activity)
    providers = [{"provider": _name(g["provider"]), **{k: g[k] for k in (
        "alive", "cooling", "dead", "disabled", "total", "calls_1h", "errs_1h")}} for g in groups]
    top = [{"name": _name(p.name), "calls": stats[p.id]["calls"], "spend": stats[p.id]["spend"]}
           for p in projects if p.id in stats]
    for metric in ("spend", "calls"):
        models[metric]["names"] = [_name(label) for label in models[metric]["names"]]
    for point in series:
        requests, errors, ok = traffic.get(point["ts"], (0, 0, 0))
        point.update(ts=point["ts"].isoformat() + "Z", requests=requests, errors=errors, succeeded=ok)
    return {
        "period": period, "start": start.isoformat()+"Z", "end": end.isoformat()+"Z", "bucket": bucket,
        "series": series, "attempts": {**current, "p95_ms": p95}, "previous_attempts": previous,
        "providers": providers, "models": models,
        "projects": sorted(top, key=lambda row: (-row["spend"], -row["calls"]))[:5],
        "queue": {k: jobs[k] for k in ("by_status", "failed_24h", "stuck_pending", "stuck_running")},
    }
