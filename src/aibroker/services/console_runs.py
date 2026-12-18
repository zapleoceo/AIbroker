"""All client requests across projects for the owner console: list, filters, one card, CSV.

The same SQL as the old dashboard's Requests page (routes/dashboard_requests.py), shaped
as JSON. No prompt, payload, result or secret is part of a row: the broker keeps none of
them in usage_log, and job payloads are not read here.
"""
from __future__ import annotations

import csv
import io
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from aibroker.providers.registry import provider_names
from aibroker.routes import dashboard_queries as q
from aibroker.routes import dashboard_requests as rq
from aibroker.routes.dashboard_data import _fetch_projects
from aibroker.routes.dashboard_labels import _friendly_call_error
from aibroker.routes.dashboard_pages import _CSV_COLUMNS, _csv_row
from aibroker.routes.dashboard_range import resolve_range
from aibroker.routes.dashboard_time import client_tz
from aibroker.routing.chains import CAPABILITY_CHAINS

RUN_FIELDS = ("ref", "request_id", "created_at", "is_job", "is_agent", "state", "tries",
              "project_id", "project", "workflow", "capability", "provider", "model",
              "model_served", "key_label", "tokens_in", "tokens_out", "cache_read_tokens",
              "cache_write_tokens", "cost_usd", "billing", "wait_ms", "latency_ms",
              "job_retries", "job_error", "labels", "http_status", "error_kind")
ATTEMPT_FIELDS = ("id", "created_at", "provider", "model", "model_served", "key_label",
                  "capability", "workflow", "status", "http_status", "error_kind",
                  "tokens_in", "tokens_out", "cache_read_tokens", "cache_write_tokens",
                  "cost_usd", "latency_ms")
JOB_FIELDS = ("id", "capability", "status", "retry_count", "created_at", "started_at",
              "completed_at", "error_message")


def _json(value: Any) -> Any:
    """Naive UTC datetimes leave as ISO 8601 with Z, so the browser reads them as UTC."""
    return value.isoformat() + "Z" if isinstance(value, datetime) else value


def _error(d: Mapping[str, Any]) -> str | None:
    label = _friendly_call_error(d.get("http_status"), d.get("error_kind"))
    return label[1] if label else None


def _pick(d: Mapping[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    out = {k: _json(d.get(k)) for k in fields}
    out["error_label"] = _error(d)
    return out


def run_filter(params: Mapping[str, str]) -> rq.RequestFilter:
    """The old page's query string: range or from/to (in `tz`), then the request filters."""
    rng = resolve_range(params, client_tz(params.get("tz")))
    return rq.RequestFilter.from_params(params, rng.start, rng.end)


async def list_runs(params: Mapping[str, str]) -> dict[str, Any]:
    f = run_filter(params)
    rows, more = await rq.query_requests(f)
    return {"runs": [_pick(r, RUN_FIELDS) for r in rows], "page": f.page,
            "page_size": rq.REQUEST_PAGE_SIZE, "has_more": more}


async def run_filters() -> dict[str, Any]:
    """Choices for the filter bar and the live queue strip."""
    now = datetime.now(UTC).replace(tzinfo=None)
    projects, facets, jobs = await q.gather(
        _fetch_projects(), q.request_facets(now - timedelta(days=7)), q.job_overview())
    return {"projects": [{"id": p.id, "name": p.name} for p in projects],
            "providers": sorted(provider_names()), "capabilities": list(CAPABILITY_CHAINS),
            "workflows": facets["workflow"], "statuses": list(rq.STATUSES), "kinds": list(rq.KINDS),
            "queue": {"by_status": jobs["by_status"], "failed_24h": jobs["failed_24h"],
                      "stuck_pending": jobs["stuck_pending"], "stuck_running": jobs["stuck_running"]}}


async def run_detail(ref: str) -> dict[str, Any] | None:
    d = await rq.request_detail(ref)
    if d is None:
        return None
    job = d["job"]
    return {"summary": _pick(d["summary"], RUN_FIELDS),
            "job": {k: _json(job.get(k)) for k in JOB_FIELDS} if job else None,
            "attempts": [_pick(a, ATTEMPT_FIELDS) for a in d["attempts"]]}


async def runs_csv(params: Mapping[str, str]) -> str:
    """The old export: same columns, formula-safe cells, at most CSV_EXPORT_LIMIT rows."""
    rows, _ = await rq.query_requests(run_filter(params), limit=rq.CSV_EXPORT_LIMIT)
    buf = io.StringIO()
    out = csv.writer(buf)
    out.writerow(_CSV_COLUMNS)
    out.writerows(_csv_row(r) for r in rows)
    return buf.getvalue()
