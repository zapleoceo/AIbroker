"""Read-only owner observability for the console, backed by dashboard queries."""
from __future__ import annotations

import contextlib
import csv
import io
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Path, Query, Request, Response
from pydantic import AfterValidator, BaseModel, Field, ValidationError

from aibroker import __version__
from aibroker.agent.redact import redact
from aibroker.config import get_settings
from aibroker.providers.live_camera import CameraIssue
from aibroker.providers.openai_live import MODEL as OPENAI_LIVE_MODEL
from aibroker.providers.public_errors import scrub_secrets
from aibroker.routes import dashboard_queries, dashboard_requests
from aibroker.routes.dashboard_pages import _csv_cell
from aibroker.routes.dashboard_range import resolve_range
from aibroker.routes.dashboard_scopes import _KNOWN_SCOPES
from aibroker.routes.dashboard_time import client_tz
from aibroker.routes.management import _require
from aibroker.routes.management_overview import _overview_data
from aibroker.routing.queues import RouteSkipReason
from aibroker.services.job_queue import _USAGE_RETENTION_DAYS
from aibroker.services.live_service import CallerCommand
from aibroker.services.unknown_holds import AGE_AFTER, list_holds
from aibroker.telemetry.audit import live_video_completion

router = APIRouter(prefix="/management", include_in_schema=False,
                   dependencies=[_require("observability:read")])

_MAX_ID = 2**63 - 1
_MAX_PAGE = 10_000
_HOLDS_PAGE_SIZE = 50


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


def _display(value: str) -> str:
    return scrub_secrets(redact(value))


_Timestamp = Annotated[datetime, AfterValidator(_utc)]
_Display = Annotated[str, AfterValidator(_display)]


class _Usage(BaseModel):
    provider: str | None
    model: _Display | None
    model_served: _Display | None
    tokens_in: int | None
    tokens_out: int | None
    cache_read_tokens: int | None
    cache_write_tokens: int | None
    cost_usd: float | None
    latency_ms: int | None


class _RequestRow(_Usage):
    ref: str
    request_id: _Display
    created_at: _Timestamp
    project_id: int | None
    project: _Display | None
    workflow: _Display | None
    capability: str | None
    state: str
    kind: Literal["job", "direct", "agent"]
    tries: int
    wait_ms: int | None
    queue_age_ms: int | None
    job_retries: int | None
    billing: str | None


class _RequestPage(BaseModel):
    items: list[_RequestRow]
    next_page: int | None


class _QueueStatus(BaseModel):
    by_status: dict[str, int]
    oldest_pending: _Timestamp | None
    oldest_running: _Timestamp | None
    stuck_pending: bool
    stuck_running: bool
    failed_24h: int


class _Attempt(_Usage):
    id: int
    created_at: _Timestamp
    status: str
    http_status: int | None
    error_kind: _Display | None
    key_label: _Display | None


class _RouteChoice(BaseModel):
    provider: _Display | None = None
    model: _Display | None = None


class _RouteStep(_RouteChoice):
    outcome: _Display | None = None
    ms: int | None = None


class _TimedRouteStep(_RouteChoice):
    timeout_ms: int | None = None


class _PlannedRouteStep(_TimedRouteStep):
    tier: _Display | None = None
    follow_latest: bool


class _SkippedRouteStep(_TimedRouteStep):
    reason: RouteSkipReason


class _RoutePlan(BaseModel):
    deadline_ms: int | None
    steps: list[_PlannedRouteStep]


class _JobRoute(BaseModel):
    queue: _Display | None
    version: int | None
    chosen: _RouteChoice | None
    steps: list[_RouteStep]
    plan: _RoutePlan | None
    skipped_steps: list[_SkippedRouteStep]


class _Job(BaseModel):
    id: int
    status: str
    created_at: _Timestamp
    started_at: _Timestamp | None
    completed_at: _Timestamp | None
    retry_count: int
    key_tier: Literal["free", "paid", "auto"] | None
    pending_reason: Literal["subscription_lane_full", "waiting_memory"] | None
    route: _JobRoute | None = None


class _LiveMedia(BaseModel):
    end_reason: Literal["caller_hung_up", "caller_ended", "caller_error", "upstream_error",
                        "upstream_closed", "upstream_go_away", "time_limit"]
    audio_bytes_in: int
    audio_bytes_out: int
    video_frames_in: int
    usage_finalized: bool
    video_frames_rejected: int | None = Field(default=None, exclude_if=lambda value: value is None)
    video_stop_timeouts: int | None = Field(default=None, exclude_if=lambda value: value is None)
    last_camera_issue: CameraIssue | None = Field(default=None, exclude_if=lambda value: value is None)
    failed_command: CallerCommand | None = Field(default=None, exclude_if=lambda value: value is None)


class _RequestDetail(BaseModel):
    summary: _RequestRow
    job: _Job | None
    attempts: list[_Attempt]
    live_media: _LiveMedia | None = Field(default=None, exclude_if=lambda value: value is None)


class _AuditEntry(BaseModel):
    id: int
    actor: str
    action: str
    target: _Display | None
    created_at: _Timestamp


class _AuditPage(BaseModel):
    items: list[_AuditEntry]
    next_before: int | None


class _Hold(BaseModel):
    ref: str
    job_id: int | str
    project_id: int
    project: _Display
    kind: str
    model: _Display | None
    amount: Decimal
    since: _Timestamp | None
    aged: bool
    guidance: tuple[str, str]
    undetermined: bool


class _HoldPage(BaseModel):
    items: list[_Hold]
    next_page: int | None
    total_amount: Decimal
    age_hours: int


class _SettingsView(BaseModel):
    version: str
    global_daily_cap_usd: float
    usage_retention_days: int
    public_host: str
    time_zone: str
    scopes: tuple[str, ...]


def _request_filter(request: Request) -> dashboard_requests.RequestFilter:
    params = request.query_params
    try:
        for bound in ("from", "to"):
            if value := params.get(bound):
                date.fromisoformat(value)
        window = resolve_range(params, client_tz(params.get("tz")))
    except (ValueError, OverflowError) as exc:
        raise HTTPException(422, "Invalid request date range") from exc
    try:
        filters = dashboard_requests.RequestFilter.from_params(
            params, window.start, window.end, strict_metrics=True)
    except ValueError as exc:
        raise HTTPException(422, "Invalid request filters") from exc
    target = dashboard_requests.search_target(filters.search)
    if (filters.project_id is not None and filters.project_id > _MAX_ID
            or target is not None and target[1] is not None and target[1] > _MAX_ID):
        raise HTTPException(422, "Identifier outside supported range")
    return filters


def _summary(row: dict[str, Any]) -> _RequestRow:
    kind = "agent" if row["is_agent"] else "job" if row["is_job"] else "direct"
    return _RequestRow.model_validate({**row, "kind": kind})


def _attempt(row: dict[str, Any]) -> _Attempt:
    # Error codes are generated internally, but legacy storage can contain upstream text.
    error_kind = row["error_kind"]
    if error_kind and not re.fullmatch(r"[a-zA-Z][a-zA-Z_.-]{0,59}", error_kind):
        error_kind = "provider_error"
    return _Attempt.model_validate({**row, "error_kind": error_kind})


def _job(row: dict[str, Any] | None) -> _Job | None:
    if row is None:
        return None
    key_tier = row["key_tier"] if row["key_tier"] in ("free", "paid", "auto") else None
    reason = row["pending_reason"] if row["pending_reason"] in ("subscription_lane_full", "waiting_memory") else None
    return _Job.model_validate({**row, "key_tier": key_tier, "pending_reason": reason})


@router.get("/overview", dependencies=[_require("usage:read")])
async def _overview(period: Literal["24h", "7d", "30d"] = "24h") -> dict[str, Any]:
    return await _overview_data(period)


@router.get("/requests")
async def _requests(request: Request) -> _RequestPage:
    filters = _request_filter(request)
    rows, more = await dashboard_requests.query_requests(filters)
    return _RequestPage(items=[_summary(row) for row in rows],
                        next_page=filters.page + 1 if more and filters.page < _MAX_PAGE else None)


@router.get("/requests.csv")
async def _requests_csv(request: Request) -> Response:
    filters = _request_filter(request)
    rows, _ = await dashboard_requests.query_requests(filters, limit=dashboard_requests.CSV_EXPORT_LIMIT)
    out = io.StringIO()
    csv_out = csv.writer(out)
    columns = tuple(_RequestRow.model_fields)
    csv_out.writerow(columns)
    for row in rows:
        fields = _summary(row).model_dump(mode="json")
        csv_out.writerow([_csv_cell(fields[column]) for column in columns])
    return Response(out.getvalue(), media_type="text/csv", headers={
        "Content-Disposition": 'attachment; filename="aibroker-requests.csv"',
        "Cache-Control": "no-store",
    })


@router.get("/requests/queue")
async def _queue_status() -> _QueueStatus:
    return _QueueStatus.model_validate(await dashboard_queries.job_overview())


@router.get("/requests/{ref}")
async def _request_detail(ref: Annotated[str, Path(pattern=r"^(job-)?[0-9]{1,19}$")]) -> _RequestDetail:
    if int(ref.removeprefix("job-")) > _MAX_ID:
        raise HTTPException(422, "Identifier outside supported range")
    row = await dashboard_requests.request_detail(ref)
    if row is None:
        raise HTTPException(404, "Request not found")
    media = None
    if row["summary"]["capability"] == "live" and row["summary"]["model"] == OPENAI_LIVE_MODEL:
        for attempt in reversed(row["attempts"]):
            if attempt["model"] == OPENAI_LIVE_MODEL and attempt["status"] == "ok":
                metadata = await live_video_completion(attempt["id"])
                if metadata is not None:
                    with contextlib.suppress(ValidationError):
                        media = _LiveMedia.model_validate(metadata)
                break
    return _RequestDetail(summary=_summary(row["summary"]), job=_job(row["job"]),
                          attempts=[_attempt(attempt) for attempt in row["attempts"]], live_media=media)


@router.get("/audit")
async def _audit(before: Annotated[int | None, Query(gt=0, le=_MAX_ID)] = None,
                 actor: Annotated[str | None, Query(max_length=100)] = None,
                 action: Annotated[str | None, Query(max_length=50)] = None) -> _AuditPage:
    rows, more = await dashboard_queries.audit_page(before_id=before, actor=actor, action=action,
                                                   with_details=False)
    return _AuditPage(
        items=[_AuditEntry.model_validate(row) for row in rows],
        next_before=rows[-1]["id"] if more and rows else None,
    )


@router.get("/holds")
async def _holds(page: Annotated[int, Query(ge=0, le=_MAX_PAGE)] = 0,
                 project: Annotated[int | None, Query(gt=0, le=_MAX_ID)] = None,
                 kind: Annotated[str | None, Query(max_length=20)] = None,
                 aged: bool | None = None) -> _HoldPage:
    rows = [row for row in await list_holds()
            if (project is None or row.project_id == project) and (kind is None or row.kind == kind)
            and (aged is None or row.aged == aged)]
    start = page * _HOLDS_PAGE_SIZE
    stop = start + _HOLDS_PAGE_SIZE
    return _HoldPage(
        items=[_Hold.model_validate(row, from_attributes=True) for row in rows[start:stop]],
        next_page=page + 1 if len(rows) > stop and page < _MAX_PAGE else None,
        total_amount=sum((row.amount for row in rows), Decimal("0")),
        age_hours=int(AGE_AFTER.total_seconds() // 3600),
    )


@router.get("/settings")
async def _settings(tz: Annotated[str | None, Query(max_length=64)] = None) -> _SettingsView:
    settings = get_settings()
    return _SettingsView(version=__version__, global_daily_cap_usd=settings.GLOBAL_DAILY_CAP_USD,
                         usage_retention_days=_USAGE_RETENTION_DAYS, public_host=settings.PUBLIC_HOST,
                         time_zone=str(client_tz(tz)), scopes=_KNOWN_SCOPES)
