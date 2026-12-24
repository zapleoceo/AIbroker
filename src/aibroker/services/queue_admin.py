"""Route-queue management for the owner console (Office redesign T1 §5.3, part B2).

List, save, draft, statically check, activate and roll back a queue WITHOUT a deploy. Rules live in
routing/queues.py (`problems`); the database side of reading a queue is services/route_queues.py.
Every change is one transaction with an audit_log row (the journal), like project_limits.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import case, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from aibroker.db import get_session
from aibroker.db.models import ApiKeyRow, AuditLogRow, DeepJobRow, UsageLogRow
from aibroker.db.queue_models import RouteQueueRow, RouteQueueVersionRow
from aibroker.providers.subscriptions import VIDEO_PROJECT, VIDEO_QUEUE
from aibroker.routing.queues import (
    AGENT_LANES,
    MAX_SYSTEM_STEPS,
    NAME_RE,
    NO_RETRY_DEADLINE_MS,
    QueueInvalid,
    QueueVersion,
    builtin_system_version,
    is_system,
    parse_steps,
    problems,
)
from aibroker.services import route_queues

log = logging.getLogger(__name__)
ACTOR = "console:owner"
_UNAVAILABLE = "Queues unavailable"


class StepIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    provider: str = Field(min_length=1, max_length=50)
    model: str | None = Field(default=None, max_length=120)
    tier: Literal["free", "paid"] | None = None
    timeout_ms: int = Field(default=60_000, gt=0, le=3_600_000)
    follow_latest: bool = False


class VersionIn(BaseModel):
    """A new draft version. Rules beyond the shape are checked by routing.queues.problems."""
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    kind: Literal["request_type", "agent", "system"] | None = None   # used when the queue is new
    # An agent chain may omit both: its lane and its total time then follow from the chain
    # (`_completed`). Every other kind must name them.
    capability: str | None = Field(default=None, min_length=1, max_length=30)
    steps: list[StepIn] = Field(min_length=1, max_length=MAX_SYSTEM_STEPS)
    deadline_ms: int | None = Field(default=None, gt=0, le=3_600_000)
    max_concurrency: int | None = Field(default=None, gt=0, le=1000)
    budget_usd_day: float | None = Field(default=None, ge=0)
    data_policy: Literal["personal_ok", "no_personal"] = "personal_ok"
    json_required: bool = False
    note: str | None = Field(default=None, max_length=2000)


class SaveIn(VersionIn):
    """A complete configuration and a precondition for applying it in one transaction."""

    expected_current: int | None = Field(ge=0)
    op: str = Field(pattern=r"^[0-9a-f]{32}$")


def _steps_json(steps: list[StepIn]) -> list[dict[str, Any]]:
    return [{k: v for k, v in s.model_dump().items()
             if v is not None and (k != "follow_latest" or v)} for s in steps]


def _candidate(name: str, kind: str, v: RouteQueueVersionRow | VersionIn, version: int) -> QueueVersion:
    steps = parse_steps(v.steps if isinstance(v, RouteQueueVersionRow) else _steps_json(v.steps))
    return QueueVersion(
        name=name, version=version, capability=v.capability, steps=steps, deadline_ms=v.deadline_ms,
        owner_project_id=VIDEO_PROJECT if name == VIDEO_QUEUE else None,
        kind=kind, hedge_after_ms=getattr(v, "hedge_after_ms", None), max_concurrency=v.max_concurrency,
        json_required=v.json_required, data_policy=v.data_policy,
        budget_usd_day=float(v.budget_usd_day) if v.budget_usd_day is not None else None)


def _problems(name: str, kind: str, v: RouteQueueVersionRow | VersionIn, version: int) -> list[str]:
    try:
        return problems(_candidate(name, kind, v, version))
    except QueueInvalid as e:
        return e.problems


def _run_deadline_ms(name: str, kind: str, v: RouteQueueVersionRow) -> int:
    """The time a job of this version runs under; a row with broken steps shows the stored one."""
    try:
        return _candidate(name, kind, v, v.version).run_deadline_ms
    except QueueInvalid:
        return v.deadline_ms


def _version_view(name: str, kind: str, v: RouteQueueVersionRow) -> dict[str, Any]:
    return {"version": v.version, "status": v.status, "capability": v.capability, "steps": v.steps,
            "deadline_ms": v.deadline_ms, "run_deadline_ms": _run_deadline_ms(name, kind, v),
            "max_concurrency": v.max_concurrency,
            "budget_usd_day": float(v.budget_usd_day) if v.budget_usd_day is not None else None,
            "data_policy": v.data_policy, "json_required": v.json_required, "note": v.note,
            "created_by": v.created_by, "created_at": v.created_at.isoformat() if v.created_at else None,
            "problems": _problems(name, kind, v, v.version)}


def _builtin_view(name: str) -> dict[str, Any]:
    b = builtin_system_version(name)
    return {"version": 0, "status": "builtin", "capability": b.capability,
            "steps": [{"provider": s.provider, "timeout_ms": s.timeout_ms} for s in b.steps],
            "deadline_ms": b.deadline_ms, "run_deadline_ms": b.run_deadline_ms,
            "max_concurrency": None, "budget_usd_day": None,
            "data_policy": b.data_policy, "json_required": False, "note": "built-in capability chain",
            "created_by": None, "created_at": None, "problems": []}


async def _versions(db, name: str) -> list[RouteQueueVersionRow]:
    return list(await db.scalars(select(RouteQueueVersionRow)
                                 .where(RouteQueueVersionRow.name == name)
                                 .order_by(RouteQueueVersionRow.version)))


def _queue_view(q: RouteQueueRow | None, name: str, versions: list[RouteQueueVersionRow],
                rollback_to: int | None = None) -> dict[str, Any]:
    system = is_system(name)
    kind = "system" if system else q.kind if q else "request_type"
    views = [_version_view(name, kind, v) for v in versions]
    if system:
        views.insert(0, _builtin_view(name))
    active = q.active_version if q else None
    return {"name": name, "kind": kind, "active_version": active if active is not None else
            (0 if system else None), "editable": True,
            "owner_project_id": q.owner_project_id if q else None, "rollback_to": rollback_to,
            "versions": views}


async def _project_queues(db: AsyncSession, project_id: int,
                          name: str | None = None) -> list[dict[str, Any]]:
    # Only explicit ownership counts. A job using a shared queue grants
    # no visibility into its configuration or the other projects using it.
    query = (select(RouteQueueRow, RouteQueueVersionRow)
             .outerjoin(RouteQueueVersionRow, RouteQueueVersionRow.name == RouteQueueRow.name)
             .where(RouteQueueRow.owner_project_id == project_id)
             .order_by(RouteQueueRow.name, RouteQueueVersionRow.version))
    if name is not None:
        query = query.where(RouteQueueRow.name == name)
    views: dict[str, dict[str, Any]] = {}
    for q, v in await db.execute(query):
        view = views.setdefault(q.name, {"name": q.name, "kind": q.kind, "active_version": q.active_version,
                                         "editable": False, "versions": []})
        if v is not None:
            item = _version_view(q.name, q.kind, v)
            view["versions"].append({k: value for k, value in item.items() if k not in {"note", "created_by"}})
    return list(views.values())


async def list_queues(*, project_id: int | None = None) -> list[dict[str, Any]]:
    try:
        async with get_session() as db:
            if project_id is not None:
                return await _project_queues(db, project_id)
            rows = {q.name: q for q in await db.scalars(select(RouteQueueRow))}
            versions: dict[str, list[RouteQueueVersionRow]] = {}
            for v in await db.scalars(select(RouteQueueVersionRow).order_by(
                    RouteQueueVersionRow.name, RouteQueueVersionRow.version)):
                versions.setdefault(v.name, []).append(v)
            names = sorted(set(rows) | {"chat-fast", "chat-smart"})
            return [_queue_view(rows.get(n), n, versions.get(n, []),
                                await _rollback_to(db, n, rows.get(n), versions.get(n, []))) for n in names]
    except SQLAlchemyError as exc:
        raise HTTPException(503, _UNAVAILABLE) from exc


async def get_queue(name: str, *, project_id: int | None = None) -> dict[str, Any]:
    try:
        async with get_session() as db:
            if project_id is not None:
                matches = await _project_queues(db, project_id, name)
                if not matches:
                    raise HTTPException(404, "Queue not found")
                return matches[0]
            q = await db.get(RouteQueueRow, name)
            if q is None and not is_system(name):
                raise HTTPException(404, "Queue not found")
            versions = await _versions(db, name)
            return _queue_view(q, name, versions, await _rollback_to(db, name, q, versions))
    except SQLAlchemyError as exc:
        raise HTTPException(503, _UNAVAILABLE) from exc


def _audit(db, action: str, name: str, **meta: Any) -> None:
    db.add(AuditLogRow(actor=ACTOR, action=action, target=f"queue:{name}", metadata_=meta))


async def _locked_queue(db: AsyncSession, name: str, body: VersionIn) -> RouteQueueRow:
    if not NAME_RE.match(name):
        raise HTTPException(422, {"problems": ["name: lowercase letters, digits, '.', '_' or '-', at most 64"]})
    system = is_system(name)
    if system and body.kind not in (None, "system"):
        raise HTTPException(422, {"problems": [f"kind: {name} is a system queue"]})
    if not system and body.kind == "system":
        raise HTTPException(422, {"problems": ["kind: 'system' is reserved for the built-in system queues"]})
    kind = "system" if system else body.kind or "request_type"
    # The first save can race another editor before there is a row to lock.
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    await db.execute(insert(RouteQueueRow).values(name=name, kind=kind,
                                                   owner_project_id=VIDEO_PROJECT if name == VIDEO_QUEUE else None)
                     .on_conflict_do_nothing(index_elements=[RouteQueueRow.name]))
    return (await db.execute(select(RouteQueueRow).where(RouteQueueRow.name == name)
                             .with_for_update())).scalar_one()


def _saved(versions: list[RouteQueueVersionRow], active: int | None) -> RouteQueueVersionRow | None:
    """The version a save replaces: the active one, else the latest."""
    return next((v for v in versions if v.version == active), versions[-1] if versions else None)


def _agent_deadline_ms(steps: list[StepIn], saved: RouteQueueVersionRow | None) -> int:
    """The stored deadline of an agent chain saved without one: the sum of its timeouts. The save
    does not take away what the saved chain had: a deadline set above its own steps, and retries
    (a deadline over NO_RETRY_DEADLINE_MS)."""
    total = sum(s.timeout_ms for s in steps)
    if saved is None:
        return total
    if saved.deadline_ms > sum(s.timeout_ms for s in parse_steps(saved.steps)):
        total = max(total, saved.deadline_ms)
    return max(total, NO_RETRY_DEADLINE_MS + 1) if saved.deadline_ms > NO_RETRY_DEADLINE_MS else total


def _agent_lane(name: str, body: VersionIn, saved: RouteQueueVersionRow | None) -> str:
    """The lane of an agent chain saved without one. A saved chain keeps its own, so an agent that
    reads images cannot lose them to a model that does not; a new chain gets the first lane all
    its steps serve (the plain text lane when none fits: the save then names the bad step)."""
    if saved is not None:
        return saved.capability
    for lane in AGENT_LANES:
        if not _problems(name, "agent", body.model_copy(update={"capability": lane}), 1):
            return lane
    return AGENT_LANES[0]


def _completed(q: RouteQueueRow, body: VersionIn, versions: list[RouteQueueVersionRow]) -> VersionIn:
    """`body` with the lane and the total time an agent chain may leave out."""
    missing = [f for f in ("capability", "deadline_ms") if getattr(body, f) is None]
    if not missing:
        return body
    if q.kind != "agent":
        raise HTTPException(422, {"problems": [f"{f} is required" for f in missing]})
    saved = _saved(versions, q.active_version)
    body = body.model_copy(update={"deadline_ms": body.deadline_ms or _agent_deadline_ms(body.steps, saved)})
    return body.model_copy(update={"capability": body.capability or _agent_lane(q.name, body, saved)})


def _new_version(q: RouteQueueRow, body: VersionIn, versions: list[RouteQueueVersionRow],
                 status: Literal["draft", "active"]) -> RouteQueueVersionRow:
    version = versions[-1].version + 1 if versions else 1
    body = _completed(q, body, versions)
    found = _problems(q.name, q.kind, body, version)
    if found:
        raise HTTPException(422, {"problems": found})
    return RouteQueueVersionRow(
        name=q.name, version=version, status=status, capability=body.capability,
        steps=_steps_json(body.steps), deadline_ms=body.deadline_ms,
        max_concurrency=body.max_concurrency, budget_usd_day=body.budget_usd_day,
        data_policy=body.data_policy, json_required=body.json_required, created_by=ACTOR,
        note=body.note)


async def create_version(name: str, body: VersionIn) -> dict[str, Any]:
    """Save a draft, or refuse it with the full list of rule violations."""
    try:
        async with get_session() as db:
            q = await _locked_queue(db, name, body)
            versions = await _versions(db, name)
            row = _new_version(q, body, versions, "draft")
            db.add(row)
            await db.flush()
            _audit(db, "queue.draft", name, version=row.version)
            versions.append(row)
            return _queue_view(q, name, versions, await _rollback_to(db, name, q, versions))
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Could not persist queue") from exc


def _set_active(q: RouteQueueRow, active: RouteQueueVersionRow, versions: list[RouteQueueVersionRow]) -> None:
    for v in versions:
        if v.status == "active":
            v.status = "retired"
    active.status = "active"
    q.active_version = active.version


async def save(name: str, body: SaveIn) -> dict[str, Any]:
    """Validate and replace the active configuration as a single audited change."""
    try:
        async with get_session() as db:
            q = await _locked_queue(db, name, body)
            versions = await _versions(db, name)
            if await _already_applied(db, name, body.op):
                return _queue_view(q, name, versions, await _rollback_to(db, name, q, versions))
            previous = q.active_version
            current = 0 if previous is None and is_system(name) else previous
            if body.expected_current != current:
                raise HTTPException(409, "The queue changed in the meantime; reload and try again")
            row = _new_version(q, body, versions, "active")
            db.add(row)
            _set_active(q, row, versions)
            _audit(db, "queue.activate", name, version=row.version, previous=previous, op=body.op)
            await db.flush()
            versions.append(row)
            view = _queue_view(q, name, versions, await _rollback_to(db, name, q, versions))
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Could not persist queue") from exc
    route_queues.clear_cache()
    return view


async def _load_for_change(db, name: str, version: int) -> tuple[RouteQueueRow, RouteQueueVersionRow]:
    q = await db.get(RouteQueueRow, name, with_for_update=True)
    v = await db.get(RouteQueueVersionRow, (name, version)) if q else None
    if q is None or v is None:
        raise HTTPException(404, "Version not found")
    return q, v


async def activate(name: str, version: int, op: str | None = None) -> dict[str, Any]:
    try:
        async with get_session() as db:
            q, v = await _load_for_change(db, name, version)
            if await _already_applied(db, name, op):
                versions = await _versions(db, name)
                return _queue_view(q, name, versions, await _rollback_to(db, name, q, versions))
            if q.active_version == version and v.status == "active":
                versions = await _versions(db, name)
                return _queue_view(q, name, versions, await _rollback_to(db, name, q, versions))
            found = _problems(name, q.kind, v, version)
            if found:
                raise HTTPException(422, {"problems": found})
            previous = q.active_version
            versions = await _versions(db, name)
            _set_active(q, v, versions)
            await db.flush()
            _audit(db, "queue.activate", name, version=version, previous=previous, op=op)
            view = _queue_view(q, name, versions, await _rollback_to(db, name, q, versions))
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Could not persist queue") from exc
    route_queues.clear_cache()
    return view


async def _was_active_before(db, name: str, current: int, versions) -> int | None:
    """The version that was ACTIVE just before `current` took over, from the journal (the last
    activate/rollback row that made `current` active). None: nothing, or the built-in chain."""
    rows = await db.scalars(select(AuditLogRow).where(
        AuditLogRow.target == f"queue:{name}",
        AuditLogRow.action.in_(("queue.activate", "queue.rollback"))).order_by(AuditLogRow.id.desc()).limit(1))
    last = next(iter(rows), None)
    meta = (last.metadata_ if last else None) or {}
    prev = meta.get("previous") if last and last.action == "queue.activate" else meta.get("from_version")
    known = {v.version for v in versions}
    return prev if isinstance(prev, int) and prev in known and prev != current else None


async def _already_applied(db, name: str, op: str | None) -> bool:
    if not op:
        return False
    applied = await db.scalar(select(AuditLogRow.id).where(
        AuditLogRow.target == f"queue:{name}",
        AuditLogRow.action.in_(("queue.activate", "queue.rollback")),
        AuditLogRow.metadata_["op"].as_string() == op).limit(1))
    return applied is not None


async def _rollback_to(db, name: str, q: RouteQueueRow | None, versions) -> int | None:
    """Where a rollback of this queue would go now (None: nowhere); the console sends it back."""
    current = (q.active_version or 0) if q else 0
    if current == 0:
        return None
    prev = await _was_active_before(db, name, current, versions)
    if prev is not None and any(v.version == prev and v.status == "retired" for v in versions):
        return prev
    return 0                                                # nothing earlier: back to inactive / built-in


async def rollback(name: str, expected_current: int, to: int, op: str) -> dict[str, Any]:
    """Move the queue from `expected_current` to the explicit target `to` (0 = a system queue's
    built-in chain, any other queue back to inactive). A retry of the same request is harmless: if `to`
    is already active nothing
    is written and the same view comes back. A stale `expected_current` gives 409. Undoing a
    rollback is a new request with the other version as the target. A version that was never
    active (a draft) cannot be a target. `op` is the caller's operation id: one already applied to
    this queue writes nothing, however the versions have moved since."""
    try:
        async with get_session() as db:
            q = await db.get(RouteQueueRow, name, with_for_update=True)
            if q is None:
                raise HTTPException(404, "Queue not found")
            versions = await _versions(db, name)
            current = q.active_version or 0
            if await _already_applied(db, name, op):            # a delayed retry, whatever is active now
                return _queue_view(q, name, versions, await _rollback_to(db, name, q, versions))
            if to == current:                                   # a retry: already there
                return _queue_view(q, name, versions, await _rollback_to(db, name, q, versions))
            if expected_current != current:
                raise HTTPException(409, "The queue changed in the meantime; reload and try again")
            if to == 0:
                if current == 0:
                    raise HTTPException(409, "No earlier version to roll back to")
                for v in versions:
                    if v.status == "active":
                        v.status = "retired"
                q.active_version = None
                _audit(db, "queue.rollback", name, from_version=current, to_version=0, op=op)
            else:
                target = next((v for v in versions if v.version == to), None)
                if target is None:
                    raise HTTPException(404, "Version not found")
                if target.status != "retired":
                    raise HTTPException(409, "Only a version that was active before can be rolled back to")
                found = _problems(name, q.kind, target, to)
                if found:
                    raise HTTPException(422, {"problems": found})
                for v in versions:
                    if v.status == "active":
                        v.status = "retired"
                target.status = "active"
                q.active_version = to
                _audit(db, "queue.rollback", name, from_version=current, to_version=to, op=op)
            await db.flush()
            view = _queue_view(q, name, versions, await _rollback_to(db, name, q, versions))
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Could not persist queue") from exc
    route_queues.clear_cache()
    return view


async def check(name: str, version: int) -> dict[str, Any]:
    """Static check: the rules from routing/queues.py against this version, nothing else. No
    provider call, no cost, no database write — safe under queues:read. A live test against a
    provider is NOT part of this release."""
    try:
        async with get_session() as db:
            q = await db.get(RouteQueueRow, name)
            v = await db.get(RouteQueueVersionRow, (name, version)) if q else None
            if q is None or v is None:
                raise HTTPException(404, "Version not found")
            queue = _candidate(name, q.kind, v, version)
    except SQLAlchemyError as exc:
        raise HTTPException(503, _UNAVAILABLE) from exc
    found = problems(queue)
    steps = [{"step": i, "provider": st.provider, "model": st.model, "timeout_ms": st.timeout_ms}
             for i, st in enumerate(queue.steps, 1)]
    return {"name": name, "version": version, "problems": found, "steps": steps, "ok": not found,
            "live": False}


def _step_name(step: dict[str, Any]) -> str:
    provider = step["provider"]
    model = str(step.get("model") or "-")
    return model if model.startswith(f"{provider}/") else f"{provider}/{model}"


async def stats(name: str, hours: int = 24, *, project_id: int | None = None) -> dict[str, Any]:
    """Jobs, per-step share and spend of a queue over the last `hours` (default a day), from the
    `route` the worker stored on each job."""
    since = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=hours)
    try:
        async with get_session() as db:
            queue_jobs = (DeepJobRow.created_at >= since, DeepJobRow.result_meta.is_not(None),
                          DeepJobRow.result_meta["route"]["queue"].as_string() == name)
            if project_id is not None:
                owned = select(RouteQueueRow.name).where(
                    RouteQueueRow.name == name, RouteQueueRow.owner_project_id == project_id)
                if await db.scalar(owned) is None:
                    raise HTTPException(404, "Queue not found")
                queue_jobs += (DeepJobRow.project_id == project_id,)
            metas = list(await db.scalars(select(DeepJobRow.result_meta).where(*queue_jobs)))
            # Both API and subscription workers persist their confirmed identity here.
            # The chosen route model and weaker subscription observations can be aliases.
            served_model = DeepJobRow.result_meta["model_served"].as_string()
            last_served_model = await db.scalar(
                select(served_model)
                .where(*queue_jobs, DeepJobRow.status == "done", func.trim(served_model) != "")
                .order_by(DeepJobRow.completed_at.desc().nulls_last(), DeepJobRow.id.desc())
                .limit(1))
            usage_ids = [m["route"]["chosen"]["usage_id"] for m in metas
                         if (m.get("route") or {}).get("chosen", {}) and m["route"]["chosen"].get("usage_id")]
            spend = 0.0
            if usage_ids:
                costs = select(func.coalesce(func.sum(UsageLogRow.cost_usd), 0.0)).where(
                    UsageLogRow.id.in_(usage_ids))
                if project_id is not None:
                    costs = costs.where(UsageLogRow.project_id == project_id)
                spend = float(await db.scalar(costs) or 0.0)
    except SQLAlchemyError as exc:
        raise HTTPException(503, _UNAVAILABLE) from exc
    answered: dict[str, int] = {}
    attempts: dict[str, dict[str, int]] = {}
    for m in metas:
        route = m.get("route") or {}
        chosen = route.get("chosen") or {}
        if chosen.get("provider"):
            key = _step_name(chosen)
            answered[key] = answered.get(key, 0) + 1
        for s in route.get("steps") or []:
            if not s.get("provider"):
                continue
            key = _step_name(s)
            outcomes = attempts.setdefault(key, {})
            outcomes[s.get("outcome") or "?"] = outcomes.get(s.get("outcome") or "?", 0) + 1
    total = len(metas)
    return {"name": name, "hours": hours, "jobs": total, "spend_usd": round(spend, 6),
            "last_served_model": last_served_model,
            "answered": [{"step": k, "count": n, "share": round(n / total, 4) if total else 0.0}
                         for k, n in sorted(answered.items(), key=lambda kv: -kv[1])],
            "attempts": [{"step": k, "outcomes": o} for k, o in sorted(attempts.items())]}


async def _project_health(db: AsyncSession, project_id: int, now: datetime) -> dict[str, Any]:
    # Shared provider keys, balances and their health counters belong to the
    # owner. Report only this project's observed traffic, including across UTC midnight.
    log_row = UsageLogRow
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    hour = now - timedelta(hours=1)
    recent = log_row.created_at >= hour
    rows = await db.execute(
        select(log_row.provider, func.sum(case((recent, 1), else_=0)),
               func.sum(case((recent & (log_row.status != "ok"), 1), else_=0)),
               func.sum(case((log_row.created_at >= midnight, log_row.cost_usd), else_=0)))
        .where(log_row.project_id == project_id, log_row.created_at >= min(midnight, hour))
        .group_by(log_row.provider).order_by(log_row.provider))
    return {"providers": {provider: {"calls_1h": calls, "errors_1h": errors,
                                     "spend_today_usd": round(float(spend or 0), 6)}
                          for provider, calls, errors, spend in rows}}


async def health(*, project_id: int | None = None) -> dict[str, Any]:
    """Per provider: keys usable now, in cooldown, dead; spend today and the last hour's calls."""
    now = datetime.now(UTC).replace(tzinfo=None)
    try:
        async with get_session() as db:
            if project_id is not None:
                return await _project_health(db, project_id, now)
            keys = list(await db.scalars(select(ApiKeyRow).where(ApiKeyRow.is_active.is_(True))))
            hour = (await db.execute(
                select(UsageLogRow.provider, func.count(),
                       func.coalesce(func.sum(case((UsageLogRow.status != "ok", 1), else_=0)), 0))
                .where(UsageLogRow.created_at >= now - timedelta(hours=1))
                .group_by(UsageLogRow.provider))).all()
    except SQLAlchemyError as exc:
        raise HTTPException(503, _UNAVAILABLE) from exc
    out: dict[str, dict[str, Any]] = {}
    for k in keys:
        p = out.setdefault(k.provider, {"keys": 0, "usable": 0, "cooldown": 0, "dead": 0,
                                        "spend_today_usd": 0.0})
        p["keys"] += 1
        cooling = k.cooldown_until is not None and k.cooldown_until > now
        if not k.is_alive:
            p["dead"] += 1
        elif cooling:
            p["cooldown"] += 1
        else:
            p["usable"] += 1
        p["spend_today_usd"] = round(p["spend_today_usd"] + (k.daily_cost_used_usd or 0.0), 6)
    for provider, calls, errs in hour:
        p = out.setdefault(provider, {"keys": 0, "usable": 0, "cooldown": 0, "dead": 0,
                                      "spend_today_usd": 0.0})
        p["calls_1h"], p["errors_1h"] = int(calls), int(errs)
    return {"providers": dict(sorted(out.items()))}
