"""The unified Requests list: ONE row per CLIENT request.

`usage_log` holds one row per provider ATTEMPT; the attempts of one client
request share `request_id` (a uuid for direct calls, `job-<id>` for queued jobs,
migration 015). Rows predating it have NULL and each count as their own request
(`u-<usage id>`). Queued jobs (`deep_jobs`) are LEFT JOINed on `job-<id>`, and a
job that has no attempt yet (pending / running) still appears, straight from
`deep_jobs`.

Aggregation happens in the database inside the range window (a bounded scan of
`ix_usage_created_at`). The default page joins its served attempt, project and
key after pagination. Displayed-column filters and sort keys join only the
necessary lookups before pagination.
Portable SQL: the same text runs on Postgres and on the SQLite test database.
"""
from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import text

from aibroker.db import get_session
from aibroker.routes.dashboard_queries import (
    _dialect,
    _opt_int,
    _opt_str,
    _row,
    _utc_now,
    _where,
    _win,
    get_job,
    get_request,
    request_attempts,
)

REQUEST_PAGE_SIZE = 50
CSV_EXPORT_LIMIT = 20_000

# Newest-first pages are cut from a narrow slice of the window first (1 d, 7 d,
# 30 d, then the whole range): the first page is nearly always inside the last
# day, and aggregating a day is ~100x cheaper than aggregating the retention
# window. A slice is only trusted when it alone fills the page, and it reaches
# `_MARGIN` further back than it keeps, so a request that started just before
# the cut is still aggregated whole.
_SLICES = (timedelta(days=1), timedelta(days=7), timedelta(days=30))
_MARGIN = timedelta(days=1)

STATUSES = ("ok", "failed", "pending", "running", "cancelled")
KINDS = ("job", "direct", "agent")   # `agent`: subscription agent runs (deep_jobs only)

_GK = "COALESCE(u.request_id, 'u-' || CAST(u.id AS VARCHAR(20)))"
_JOB_GK = "'job-' || CAST(j.id AS VARCHAR(20))"
_JOB_PREFIX = "job-"
_AGENT_LIKE = "j.capability LIKE 'agent:%'"
# Agent runs never write usage_log (subscription billing), so their provider /
# model / tokens come from deep_jobs + agent_runs: provider = what the run
# reported, else derived from the capability; model = the pinned CLI model.
_AGENT_PROVIDER = (
    "COALESCE(j.result_meta ->> 'provider', CASE j.capability "
    "WHEN 'agent:codex' THEN 'codex-sub' WHEN 'agent:claude' THEN 'claude-sub' "
    "WHEN 'agent:opencode' THEN 'opencode-sub' END)")
_LABEL_KEYS = ("exam_run_id", "run_id")
# Agent run duration in ms, the one dialect switch here: the latency sort must order
# agent rows by the duration the row shows (their latency_ms is not an attempt sum).
_DURATION_SQL = {
    "postgresql": "CAST(EXTRACT(EPOCH FROM (j.completed_at - j.started_at)) * 1000 AS BIGINT)",
    "sqlite": "CAST((julianday(j.completed_at) - julianday(j.started_at)) * 86400000 AS INTEGER)",
}
_SEARCH_RE = re.compile(r"(?:(job|u)-)?(\d+)")

_METRICS = {"latency": "{a}latency_ms", "tokens": "({a}tokens_in + {a}tokens_out)", "cost": "{a}cost_usd"}
# Whitelisted ORDER BY expressions. Display lookups are joined before pagination
# only when one of these columns is used to sort or filter.
_SORTS = {
    "time": "{a}sort_time", "id": "LOWER({a}gk)", "project": "LOWER({a}sort_project)",
    "type": "{a}sort_kind", "status": "{a}state",
    "provider": "LOWER({a}sort_provider)", "model": "LOWER({a}sort_model)", **_METRICS,
}
_MAX_INT = 2**63 - 1

# The one place a request's state is derived: a job's own state wins while it is
# live / when it ended; otherwise a request is ok iff some attempt succeeded.
_STATE_SQL = (
    "CASE WHEN r.job_status IN ('pending', 'running') THEN r.job_status "
    "WHEN r.job_status = 'done' THEN 'ok' WHEN r.job_status = 'error' THEN 'failed' "
    "WHEN r.job_status = 'cancelled' THEN 'cancelled' "
    "WHEN r.ok_id IS NOT NULL THEN 'ok' ELSE 'failed' END"
)
_KIND_SQL = ("CASE WHEN r.is_agent = 1 THEN 'agent' WHEN r.job_id IS NOT NULL "
             "THEN 'job' ELSE 'direct' END")

_GROUPED = (
    f"SELECT {_GK} AS gk, MIN(u.id) AS first_id, MAX(u.id) AS last_id, "
    "MAX(CASE WHEN u.status = 'ok' THEN u.id END) AS ok_id, COUNT(*) AS tries, "
    "MIN(u.created_at) AS first_at, MAX(u.project_id) AS project_id, "
    "MAX(u.capability) AS capability, MAX(u.workflow) AS workflow, "
    "SUM(u.cost_usd) AS cost_usd, SUM(u.tokens_in) AS tokens_in, "
    "SUM(u.tokens_out) AS tokens_out, SUM(u.cache_read_tokens) AS cache_read_tokens, "
    "SUM(u.cache_write_tokens) AS cache_write_tokens, "
    "COALESCE(SUM(u.latency_ms), 0) AS latency_ms{extra} "
    "FROM usage_log u {where} GROUP BY {gk}"
)
_JOB_COLS = ("j.id AS job_id, j.status AS job_status, j.created_at AS job_created, "
             "j.started_at AS job_started, j.completed_at AS job_completed, "
             "j.retry_count AS job_retries, j.error_message AS job_error, "
             "j.labels ->> 'exam_run_id' AS lbl_exam, j.labels ->> 'run_id' AS lbl_run")
# Same column count/order in both halves of the UNION: plain jobs carry NULLs.
_AGENT_NONE = ("0 AS is_agent, NULL AS agent_provider, NULL AS agent_model, NULL AS agent_served, "
               "NULL AS failover_from, NULL AS failover_reason")
_AGENT_COLS = (f"CASE WHEN {_AGENT_LIKE} THEN 1 ELSE 0 END AS is_agent, "
               f"{_AGENT_PROVIDER} AS agent_provider, ar.model AS agent_model, "
               "j.result_meta ->> 'model_served' AS agent_served, "
               # quota failover (agent/failover.py): the provider the run left, and why
               "j.request -> 'failover' ->> 'from_provider' AS failover_from, "
               "j.request -> 'failover' ->> 'reason' AS failover_reason")


def parse_label(raw: str | None) -> tuple[str | None, str] | None:
    """`exam_run_id:abc` / `run_id:abc` pin the key; a bare value matches either
    label. None when empty."""
    if not raw:
        return None
    key, sep, val = raw.partition(":")
    if sep and key in _LABEL_KEYS and val:
        return key, val
    return None, raw


def _label_sql(exprs: Mapping[str, str], label: str | None) -> tuple[str, str] | None:
    """(condition, bound value); `exprs` maps lbl_exam / lbl_run to the SQL
    expression that reads each label in the caller's scope."""
    parsed = parse_label(label)
    if parsed is None:
        return None
    key, val = parsed
    cols = {"exam_run_id": ("lbl_exam",), "run_id": ("lbl_run",)}.get(key or "", ("lbl_exam", "lbl_run"))
    return "(" + " OR ".join(f"{exprs[c]} = :lbl" for c in cols) + ")", val


def search_target(term: str | None) -> tuple[str, int | None] | None:
    """Parse the request-id search box into (kind, number): `job-12` / `12` can
    be a job or a legacy single row, `u-77` a legacy row; anything else is an
    opaque request id matched exactly. None when empty."""
    if not term:
        return None
    m = _SEARCH_RE.fullmatch(term)
    if not m:
        return ("rid", None)
    return (m.group(1) or "any", int(m.group(2)))


def _metric_bound(text_value: str | None, metric: str) -> int | float | None:
    if not text_value or not text_value.strip():
        return None
    if metric == "cost":
        amount = float(text_value)
        if math.isfinite(amount) and amount >= 0:
            return amount
    elif (quantity := _opt_int(text_value)) is not None and quantity <= _MAX_INT:
        return quantity
    raise ValueError(f"Invalid {metric} bound")


def _metric_ranges(params: Mapping[str, str]) -> tuple[tuple[str, int | float | None, int | float | None], ...]:
    ranges = []
    for name in _METRICS:
        low = _metric_bound(params.get(name + "_min"), name)
        high = _metric_bound(params.get(name + "_max"), name)
        if low is not None and high is not None and low > high:
            raise ValueError(f"Invalid {name} range")
        if low is not None or high is not None:
            ranges.append((name, low, high))
    return tuple(ranges)


def _contains_pattern(value: str) -> str:
    literal = value.replace("!", "!!").replace("%", "!%").replace("_", "!_")
    return f"%{literal}%"


@dataclass
class RequestFilter:
    start: datetime | None = None
    end: datetime | None = None
    project_id: int | None = None
    workflow: str | None = None
    capability: str | None = None
    provider: str | None = None        # any attempt went to this provider
    model: str | None = None           # any attempt was routed to this model
    status: str | None = None          # ok | failed | pending | running | cancelled
    kind: str | None = None            # job | direct | agent
    label: str | None = None           # exam_run_id / run_id label of a job
    search: str | None = None          # request id (exact)
    match_request_id: bool = False     # detail has already resolved the reference
    sort: str = "time"
    desc: bool = True
    page: int = 0
    request_id: str | None = None
    request_kind: str | None = None
    project_name: str | None = None
    provider_name: str | None = None
    model_name: str | None = None
    metric_ranges: tuple[tuple[str, int | float | None, int | float | None], ...] = ()

    @classmethod
    def from_params(cls, params: Mapping[str, str], start: datetime | None,
                    end: datetime | None, *, strict_metrics: bool = False) -> RequestFilter:
        status = {"error": "failed"}.get(params.get("status", ""), params.get("status"))
        sort = params.get("sort", "time")
        kind = params.get("type")
        request_kind = params.get("request_kind")
        try:
            metric_ranges = _metric_ranges(params)
        except ValueError:
            if strict_metrics:
                raise
            metric_ranges = ()
        return cls(
            start=start, end=end,
            project_id=_opt_int(params.get("project")),
            workflow=_opt_str(params.get("workflow")),
            capability=_opt_str(params.get("capability")),
            provider=_opt_str(params.get("provider")),
            model=_opt_str(params.get("model")),
            status=status if status in STATUSES else None,
            kind=kind if kind in KINDS else None,
            label=_opt_str(params.get("label"), 140),
            search=_opt_str(params.get("q"), 64),
            sort=sort if sort in _SORTS else "time",
            desc=params.get("dir", "desc") != "asc",
            page=min(_opt_int(params.get("page")) or 0, 10_000),
            request_id=_opt_str(params.get("request_id"), 64),
            request_kind=request_kind if request_kind in KINDS else None,
            project_name=_opt_str(params.get("project_name")),
            provider_name=_opt_str(params.get("provider_name")),
            model_name=_opt_str(params.get("model_name")),
            metric_ranges=metric_ranges,
        )

    def as_query(self) -> dict[str, str]:
        """Active filters as query params (sans range/page) — for links."""
        out: dict[str, str] = {}
        for key, val in (("project", self.project_id), ("workflow", self.workflow),
                         ("capability", self.capability), ("provider", self.provider),
                         ("model", self.model), ("status", self.status), ("type", self.kind),
                         ("label", self.label), ("q", self.search), ("request_id", self.request_id),
                         ("request_kind", self.request_kind), ("project_name", self.project_name),
                         ("provider_name", self.provider_name), ("model_name", self.model_name)):
            if val is not None:
                out[key] = str(val)
        for metric, low, high in self.metric_ranges:
            if low is not None:
                out[f"{metric}_min"] = str(low)
            if high is not None:
                out[f"{metric}_max"] = str(high)
        if self.sort != "time" or not self.desc:
            out["sort"] = self.sort
            out["dir"] = "desc" if self.desc else "asc"
        return out

    def order_by(self, alias: str) -> str:
        direction = "DESC" if self.desc else "ASC"
        if self.sort == "time":
            return f"{alias}sort_time {direction}, {alias}gk {direction}"
        col = _SORTS[self.sort].format(a=alias)
        return f"{col} {direction} NULLS LAST, {alias}sort_time DESC, {alias}gk DESC"

    def _usage_conditions(self, since: datetime | None) -> tuple[list[str], dict[str, Any]]:
        """Attempt-level conditions — every attempt of a request shares these,
        so filtering rows here never splits a request."""
        lo = self.start if since is None else since - _MARGIN
        conds, p = _win(lo if self.start is None or lo is None else max(lo, self.start),
                        self.end, "u.created_at")
        for col, val, key in (("u.project_id", self.project_id, "proj"),
                              ("u.workflow", self.workflow, "wf"),
                              ("u.capability", self.capability, "cap")):
            if val is not None:
                conds.append(f"{col} = :{key}")
                p[key] = val
        if self.kind == "job":
            conds.append(f"u.request_id LIKE '{_JOB_PREFIX}%'")
        elif self.kind == "direct":
            conds.append(f"(u.request_id IS NULL OR u.request_id NOT LIKE '{_JOB_PREFIX}%')")
        elif self.kind == "agent":
            conds.append("1 = 0")          # agent runs have no usage_log attempts
        if self.label:
            conds.append(f"u.request_id LIKE '{_JOB_PREFIX}%'")   # labels live on jobs only
        target = ("rid", None) if self.match_request_id else search_target(self.search)
        if target:
            kind, num = target
            if kind == "rid":
                conds.append("u.request_id = :rid")
                p["rid"] = self.search
            else:
                legacy = "(u.request_id IS NULL AND u.id = :num)" if kind != "job" else "1 = 0"
                job = "u.request_id = :jobrid" if kind != "u" else "1 = 0"
                conds.append(f"({job} OR {legacy})")
                p.update(num=num, jobrid=f"{_JOB_PREFIX}{num}")
        return conds, p

    def _job_conditions(self, since: datetime | None) -> tuple[list[str], dict[str, Any]] | None:
        """Conditions for jobs WITHOUT attempts (they only exist in deep_jobs:
        queued, or agent runs), or None when this filter can never match one."""
        if self.match_request_id:
            return None
        if self.workflow or self.kind == "direct":
            return None
        conds, p = _win(self.start if since is None else max(since, self.start or since),
                        self.end, "j.created_at")
        for col, val, key in (("j.project_id", self.project_id, "proj"),
                              ("j.capability", self.capability, "cap")):
            if val is not None:
                conds.append(f"{col} = :{key}")
                p[key] = val
        if self.provider or self.model or self.kind == "agent":
            conds.append(_AGENT_LIKE)      # only agent runs report provider/model here
        if self.provider:
            conds.append(f"{_AGENT_PROVIDER} = :prov")
            p["prov"] = self.provider
        if self.model:
            conds.append("ar.model = :mod")
            p["mod"] = self.model
        if lab := _label_sql({"lbl_exam": "j.labels ->> 'exam_run_id'",
                              "lbl_run": "j.labels ->> 'run_id'"}, self.label):
            conds.append(lab[0])
            p["lbl"] = lab[1]
        target = search_target(self.search)
        if target:
            kind, num = target
            if kind not in ("job", "any"):
                return None
            conds.append("j.id = :num")
            p["num"] = num
        conds.append("NOT EXISTS (SELECT 1 FROM usage_log x WHERE x.request_id = "
                     f"{_JOB_GK})")
        return conds, p

    def _hit_sql(self) -> str:
        """Per-attempt test behind the provider / model filters (a request
        matches when ANY of its attempts does)."""
        return " AND ".join(c for c, v in (("u.provider = :prov", self.provider),
                                           ("u.model = :mod", self.model)) if v)

    def _outer_conditions(self, since: datetime | None) -> tuple[list[str], dict[str, Any]]:
        conds: list[str] = []
        p: dict[str, Any] = {}
        if since is not None:
            conds.append("r2.sort_time >= :since")
            p["since"] = since
        if self.status:
            conds.append("r2.state = :state")
            p["state"] = self.status
        if self._hit_sql():
            conds.append("r2.prov_hit = 1")
        if lab := _label_sql({"lbl_exam": "r2.lbl_exam", "lbl_run": "r2.lbl_run"}, self.label):
            conds.append(lab[0])
            p["lbl"] = lab[1]
        if self.request_kind is not None:
            conds.append("r2.sort_kind = :request_kind")
            p["request_kind"] = self.request_kind
        for col, value in (("gk", self.request_id), ("sort_project", self.project_name),
                           ("sort_provider", self.provider_name), ("sort_model", self.model_name)):
            if value is not None:
                key = f"shown_{col}"
                conds.append(f"LOWER(r2.{col}) LIKE LOWER(:{key}) ESCAPE '!'")
                p[key] = _contains_pattern(value)
        for metric, low, high in self.metric_ranges:
            col = _METRICS[metric].format(a="r2.")
            if low is not None:
                conds.append(f"{col} >= :{metric}_min")
                p[f"{metric}_min"] = low
            if high is not None:
                conds.append(f"{col} <= :{metric}_max")
                p[f"{metric}_max"] = high
        return conds, p

    def _ranking_joins(self) -> tuple[str, str]:
        cols = joins = ""
        if self.sort == "project" or self.project_name:
            cols += ", ranked_project.name AS sort_project"
            joins += " LEFT JOIN projects ranked_project ON ranked_project.id = r.project_id"
        if self.sort in ("provider", "model") or self.provider_name or self.model_name:
            cols += (", COALESCE(ranked_attempt.provider, r.agent_provider) AS sort_provider, "
                     "COALESCE(ranked_attempt.model_served, r.agent_served, ranked_attempt.model, r.agent_model) "
                     "AS sort_model")
            joins += " LEFT JOIN usage_log ranked_attempt ON ranked_attempt.id = COALESCE(r.ok_id, r.last_id)"
        if self.sort == "type" or self.request_kind:
            cols += f", {_KIND_SQL} AS sort_kind"
        return cols, joins

    def sql(self, since: datetime | None = None,
            dialect: str = "postgresql", *, paged: bool = True,
            include_queue: bool = False) -> tuple[str, dict[str, Any]]:
        """The CTE chain up to (and including) the filtered, ordered page
        window `pg`; `take` / `offset` are bound by the caller. `since` keeps
        only requests that started at or after it (see _SLICES)."""
        uc, p = self._usage_conditions(since)
        extra = ""
        if hit := self._hit_sql():
            extra = f", MAX(CASE WHEN {hit} THEN 1 ELSE 0 END) AS prov_hit"
            p.update({k: v for k, v in (("prov", self.provider), ("mod", self.model)) if v})
        grouped = _GROUPED.format(extra=extra, where=_where(uc), gk=_GK)
        job_cols = _JOB_COLS
        if include_queue:
            # Keyed video jobs store the queue in their immutable route snapshot.
            if dialect == "sqlite":
                route = "COALESCE(json_extract(j.request, '$.queue'), json_extract(j.request, '$.video_route.queue'))"
            else:
                route = "COALESCE(j.request ->> 'queue', j.request -> 'video_route' ->> 'queue')"
            job_cols += f", {route} AS route_queue"
        prov_cols = ", g.prov_hit" if hit else ""
        joined = (
            "SELECT g.gk, g.first_id, g.last_id, g.ok_id, g.tries, g.first_at, "
            "g.project_id, g.capability, g.workflow, g.cost_usd, g.tokens_in, "
            "g.tokens_out, g.cache_read_tokens, g.cache_write_tokens, g.latency_ms"
            f"{prov_cols}, {job_cols}, {_AGENT_NONE} FROM g "
            f"LEFT JOIN deep_jobs j ON g.gk = {_JOB_GK}"
        )
        jc = self._job_conditions(since)
        if jc is not None:
            conds, jp = jc
            p.update(jp)
            hit_col = ", 1" if hit else ""      # conditions above already matched
            joined += (
                f" UNION ALL SELECT {_JOB_GK}, NULL, NULL, NULL, 0, NULL, j.project_id, "
                "j.capability, NULL, 0.0, COALESCE(ar.usage_input_tokens, 0), "
                "COALESCE(ar.usage_output_tokens, 0), COALESCE(ar.usage_cache_read_tokens, 0), "
                f"0, CASE WHEN {_AGENT_LIKE} THEN COALESCE({_DURATION_SQL.get(dialect, '0')}, 0) "
                f"ELSE 0 END{hit_col}, {job_cols}, {_AGENT_COLS} "
                f"FROM deep_jobs j LEFT JOIN agent_runs ar ON ar.run_id = j.id {_where(conds)}"
            )
        oc, op = self._outer_conditions(since)
        p.update(op)
        ranks, lookups = self._ranking_joins()
        window = f"ORDER BY {self.order_by('r2.')} LIMIT :take OFFSET :offset" if paged else ""
        sql = (
            f"WITH g AS ({grouped}), r AS ({joined}), "
            f"r2 AS (SELECT r.*, {_STATE_SQL} AS state, "
            "COALESCE(r.job_created, r.first_at) AS sort_time, "
            f"COALESCE(r.ok_id, r.last_id) AS served_id{ranks} FROM r{lookups}), "
            f"pg AS (SELECT * FROM r2 {_where(oc)} {window}) "
        )
        return sql, p


_FINAL = (
    "SELECT pg.*, p.name AS project, COALESCE(s.provider, pg.agent_provider) AS provider, "
    "COALESCE(s.model, pg.agent_model) AS model, "
    "COALESCE(s.model_served, pg.agent_served) AS model_served, "
    "s.status AS served_status, s.http_status, s.error_kind, k.label AS key_label "
    "FROM pg LEFT JOIN projects p ON p.id = pg.project_id "
    "LEFT JOIN usage_log s ON s.id = pg.served_id "
    "LEFT JOIN api_keys k ON k.id = s.api_key_id"
)


def _shape(r: Any, now: datetime) -> dict[str, Any]:
    """Row → template/CSV dict: datetimes parsed, `ref` (drawer key), `kind`,
    queue wait (jobs only) and the request's start time."""
    d = _row(r, "first_at", "job_created", "job_started", "job_completed")
    d["created_at"] = d["job_created"] or d["first_at"]
    d["is_job"] = d["job_id"] is not None
    d["ref"] = f"{_JOB_PREFIX}{d['job_id']}" if d["is_job"] else str(d["first_id"])
    d["request_id"] = d["gk"]
    d["wait_ms"] = None
    d["queue_age_ms"] = None
    if d["is_job"] and d["job_created"]:
        end = d["job_started"] or d["job_completed"]
        waiting = end is None and d["state"] == "pending"
        if waiting:
            end = now
        if end is not None:
            d["wait_ms"] = max(0, (end - d["job_created"]) // timedelta(milliseconds=1))
            if waiting:
                d["queue_age_ms"] = d["wait_ms"]
    d["cost_usd"] = float(d["cost_usd"] or 0.0)
    d["is_agent"] = bool(d["is_agent"])
    d["billing"] = "subscription" if d["is_agent"] else None
    d["labels"] = {k: v for k, v in (("exam_run_id", d["lbl_exam"]), ("run_id", d["lbl_run"])) if v}
    d["duration_ms"] = None
    if d["is_agent"] and d["job_started"] and d["job_completed"]:
        d["duration_ms"] = max(0, int((d["job_completed"] - d["job_started"]).total_seconds() * 1000))
        d["latency_ms"] = d["duration_ms"]
    return d


async def _fetch(f: RequestFilter, since: datetime | None, take: int, offset: int
                 ) -> list[dict[str, Any]]:
    head, p = f.sql(since, await _dialect())
    p.update(take=take, offset=offset)
    async with get_session() as s:
        rows = (await s.execute(text(
            f"{head}{_FINAL} ORDER BY {f.order_by('pg.')}"), p)).all()
    now = _utc_now()
    return [_shape(r, now) for r in rows]


async def query_requests(f: RequestFilter, *, page_size: int = REQUEST_PAGE_SIZE,
                         limit: int | None = None) -> tuple[list[dict[str, Any]], bool]:
    """One page of client requests (+ whether another page exists). `limit`
    overrides paging for the CSV export (a single bounded query)."""
    if limit is not None:
        return await _fetch(f, None, limit, 0), False
    offset = f.page * page_size
    if f.sort == "time" and f.desc and not f.search:   # a search is already index-selective
        now = _utc_now()
        for span in _SLICES:
            since = now - span
            if f.start is not None and since <= f.start:
                break
            rows = await _fetch(f, since, page_size + 1, offset)
            if len(rows) > page_size:          # the slice alone fills the page
                return rows[:page_size], True
    rows = await _fetch(f, None, page_size + 1, offset)
    return rows[:page_size], len(rows) > page_size


async def request_detail(ref: str) -> dict[str, Any] | None:
    """Everything the drawer shows for one list row (`ref` is the row's drawer
    key: a usage_log id, or `job-<id>`): the summary row (same shape and same
    SQL as the list, so totals and state never disagree), the job, and every
    attempt. None when nothing of it is left (history purged)."""
    job_m = re.fullmatch(rf"{_JOB_PREFIX}(\d+)", ref)
    row: dict[str, Any] | None = None
    if job_m:
        rid: str | None = ref
    elif ref.isdigit():
        row = await get_request(int(ref))
        if row is None:
            return None
        rid = row["request_id"]
    else:
        return None
    attempts = await request_attempts(rid) if rid else [row]
    if rid and (m := re.fullmatch(rf"{_JOB_PREFIX}(\d+)", rid)):
        job = await get_job(int(m.group(1)))
    else:
        job = None
    if not attempts and job is None:
        return None
    # An attempt reference already pins its stored request id. A caller can set
    # X-Request-Id to a number, so do not re-interpret it as a job or usage row id.
    filters = RequestFilter(search=rid or f"u-{ref}", match_request_id=bool(rid and not job_m))
    found, _ = await query_requests(filters, page_size=1)
    if not found:
        return None
    return {"summary": found[0], "job": job, "attempts": attempts}
