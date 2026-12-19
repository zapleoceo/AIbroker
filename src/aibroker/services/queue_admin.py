"""Route-queue management for the owner console (Office redesign T1 §5.3, part B2).

List, draft, dry-run check, activate and roll back a queue WITHOUT a deploy. Rules live in
routing/queues.py (`problems`); the database side of reading a queue is services/route_queues.py.
Every change is one transaction with an audit_log row (the journal), like project_limits.
"""
from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import case, func, select
from sqlalchemy.exc import SQLAlchemyError

from aibroker.db import get_session
from aibroker.db.models import ApiKeyRow, AuditLogRow, DeepJobRow, ProjectRow, UsageLogRow
from aibroker.db.queue_models import RouteQueueRow, RouteQueueVersionRow
from aibroker.routing.queues import (
    NAME_RE,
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


class VersionIn(BaseModel):
    """A new draft version. Rules beyond the shape are checked by routing.queues.problems."""
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    kind: Literal["request_type", "agent", "system"] | None = None   # used when the queue is new
    capability: str = Field(min_length=1, max_length=30)
    steps: list[StepIn] = Field(min_length=1, max_length=20)
    deadline_ms: int = Field(gt=0, le=3_600_000)
    max_concurrency: int | None = Field(default=None, gt=0, le=1000)
    budget_usd_day: float | None = Field(default=None, ge=0)
    data_policy: Literal["personal_ok", "no_personal"] = "personal_ok"
    json_required: bool = False
    note: str | None = Field(default=None, max_length=2000)


def _steps_json(steps: list[StepIn]) -> list[dict[str, Any]]:
    return [{k: v for k, v in s.model_dump().items() if v is not None} for s in steps]


def _candidate(name: str, kind: str, v: RouteQueueVersionRow | VersionIn, version: int) -> QueueVersion:
    steps = parse_steps(v.steps if isinstance(v, RouteQueueVersionRow) else _steps_json(v.steps))
    return QueueVersion(
        name=name, version=version, capability=v.capability, steps=steps, deadline_ms=v.deadline_ms,
        kind=kind, hedge_after_ms=getattr(v, "hedge_after_ms", None), max_concurrency=v.max_concurrency,
        json_required=v.json_required, data_policy=v.data_policy,
        budget_usd_day=float(v.budget_usd_day) if v.budget_usd_day is not None else None)


def _problems(name: str, kind: str, v: RouteQueueVersionRow | VersionIn, version: int) -> list[str]:
    try:
        return problems(_candidate(name, kind, v, version))
    except QueueInvalid as e:
        return e.problems


def _version_view(name: str, kind: str, v: RouteQueueVersionRow) -> dict[str, Any]:
    return {"version": v.version, "status": v.status, "capability": v.capability, "steps": v.steps,
            "deadline_ms": v.deadline_ms, "max_concurrency": v.max_concurrency,
            "budget_usd_day": float(v.budget_usd_day) if v.budget_usd_day is not None else None,
            "data_policy": v.data_policy, "json_required": v.json_required, "note": v.note,
            "created_by": v.created_by, "created_at": v.created_at.isoformat() if v.created_at else None,
            "problems": _problems(name, kind, v, v.version)}


def _builtin_view(name: str) -> dict[str, Any]:
    b = builtin_system_version(name)
    return {"version": 0, "status": "builtin", "capability": b.capability,
            "steps": [{"provider": s.provider, "timeout_ms": s.timeout_ms} for s in b.steps],
            "deadline_ms": b.deadline_ms, "max_concurrency": None, "budget_usd_day": None,
            "data_policy": b.data_policy, "json_required": False, "note": "built-in capability chain",
            "created_by": None, "created_at": None, "problems": []}


async def _versions(db, name: str) -> list[RouteQueueVersionRow]:
    return list(await db.scalars(select(RouteQueueVersionRow)
                                 .where(RouteQueueVersionRow.name == name)
                                 .order_by(RouteQueueVersionRow.version)))


def _queue_view(q: RouteQueueRow | None, name: str, versions: list[RouteQueueVersionRow]) -> dict[str, Any]:
    kind = q.kind if q else "system"
    views = [_version_view(name, kind, v) for v in versions]
    if is_system(name):
        views.insert(0, _builtin_view(name))
    active = q.active_version if q else None
    return {"name": name, "kind": kind, "active_version": active if active is not None else
            (0 if is_system(name) else None),
            "owner_project_id": q.owner_project_id if q else None, "versions": views}


async def list_queues() -> list[dict[str, Any]]:
    try:
        async with get_session() as db:
            rows = {q.name: q for q in await db.scalars(select(RouteQueueRow))}
            versions: dict[str, list[RouteQueueVersionRow]] = {}
            for v in await db.scalars(select(RouteQueueVersionRow).order_by(
                    RouteQueueVersionRow.name, RouteQueueVersionRow.version)):
                versions.setdefault(v.name, []).append(v)
    except SQLAlchemyError as exc:
        raise HTTPException(503, _UNAVAILABLE) from exc
    names = sorted(set(rows) | {"chat-fast", "chat-smart"})
    return [_queue_view(rows.get(n), n, versions.get(n, [])) for n in names]


async def get_queue(name: str) -> dict[str, Any]:
    try:
        async with get_session() as db:
            q = await db.get(RouteQueueRow, name)
            if q is None and not is_system(name):
                raise HTTPException(404, "Queue not found")
            return _queue_view(q, name, await _versions(db, name))
    except SQLAlchemyError as exc:
        raise HTTPException(503, _UNAVAILABLE) from exc


def _audit(db, action: str, name: str, **meta: Any) -> None:
    db.add(AuditLogRow(actor=ACTOR, action=action, target=f"queue:{name}", metadata_=meta))


async def create_version(name: str, body: VersionIn) -> dict[str, Any]:
    """Save a new DRAFT version (creates the queue on first save). A draft that breaks a rule is
    refused with the full list — nothing half-saved."""
    if not NAME_RE.match(name):
        raise HTTPException(422, {"problems": ["name: lowercase letters, digits, '.', '_' or '-', at most 64"]})
    try:
        async with get_session() as db:
            q = await db.get(RouteQueueRow, name, with_for_update=True)
            kind = q.kind if q else ("system" if is_system(name) else (body.kind or "request_type"))
            found = _problems(name, kind, body, 0)
            if found:
                raise HTTPException(422, {"problems": found})
            if q is None:
                q = RouteQueueRow(name=name, kind=kind)
                db.add(q)
                await db.flush()
            last = await db.scalar(select(func.max(RouteQueueVersionRow.version))
                                   .where(RouteQueueVersionRow.name == name))
            row = RouteQueueVersionRow(
                name=name, version=(last or 0) + 1, status="draft", capability=body.capability,
                steps=_steps_json(body.steps), deadline_ms=body.deadline_ms,
                max_concurrency=body.max_concurrency, budget_usd_day=body.budget_usd_day,
                data_policy=body.data_policy, json_required=body.json_required, created_by=ACTOR,
                note=body.note)
            db.add(row)
            await db.flush()
            _audit(db, "queue.draft", name, version=row.version)
            return _queue_view(q, name, await _versions(db, name))
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Could not persist queue") from exc


async def _load_for_change(db, name: str, version: int) -> tuple[RouteQueueRow, RouteQueueVersionRow]:
    q = await db.get(RouteQueueRow, name, with_for_update=True)
    v = await db.get(RouteQueueVersionRow, (name, version)) if q else None
    if q is None or v is None:
        raise HTTPException(404, "Version not found")
    return q, v


async def activate(name: str, version: int) -> dict[str, Any]:
    try:
        async with get_session() as db:
            q, v = await _load_for_change(db, name, version)
            if q.active_version == version and v.status == "active":
                return _queue_view(q, name, await _versions(db, name))
            found = _problems(name, q.kind, v, version)
            if found:
                raise HTTPException(422, {"problems": found})
            previous = q.active_version
            for other in await _versions(db, name):
                if other.status == "active":
                    other.status = "retired"
            v.status = "active"
            q.active_version = version
            await db.flush()
            _audit(db, "queue.activate", name, version=version, previous=previous)
            view = _queue_view(q, name, await _versions(db, name))
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Could not persist queue") from exc
    route_queues.clear_cache()
    return view


async def rollback(name: str, to: int | None = None) -> dict[str, Any]:
    """Back to version `to`, else to the version that was active before the current one (the
    highest retired version below it). A system queue with nothing before returns to its
    built-in chain."""
    try:
        async with get_session() as db:
            q = await db.get(RouteQueueRow, name, with_for_update=True)
            if q is None or q.active_version is None:
                raise HTTPException(409, "Queue has no active version")
            versions = await _versions(db, name)
            current = q.active_version
            if to is None:
                earlier = [v.version for v in versions if v.version < current and v.status == "retired"]
                to = max(earlier) if earlier else None
            if to is None:
                if not is_system(name):
                    raise HTTPException(409, "No earlier version to roll back to")
                for v in versions:
                    if v.status == "active":
                        v.status = "retired"
                q.active_version = None
                _audit(db, "queue.rollback", name, from_version=current, to_version=0)
                await db.flush()
                view = _queue_view(q, name, versions)
            else:
                target = next((v for v in versions if v.version == to), None)
                if target is None or to == current:
                    raise HTTPException(404, "Version not found")
                found = _problems(name, q.kind, target, to)
                if found:
                    raise HTTPException(422, {"problems": found})
                for v in versions:
                    if v.status == "active":
                        v.status = "retired"
                target.status = "active"
                q.active_version = to
                await db.flush()
                _audit(db, "queue.rollback", name, from_version=current, to_version=to)
                view = _queue_view(q, name, versions)
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Could not persist queue") from exc
    route_queues.clear_cache()
    return view


_CHECK_PROMPT = [{"role": "user", "content": "Reply with the single word: ok"}]
_CHECK_JSON_PROMPT = [{"role": "user", "content": 'Reply with the JSON object {"ok": true} and nothing else.'}]
_NO_SYNTHETIC = frozenset({"vision"})


async def _check_project() -> ProjectRow | None:
    async with get_session() as db:
        return await db.scalar(select(ProjectRow).where(ProjectRow.is_active.is_(True))
                               .order_by(ProjectRow.id).limit(1))


async def check(name: str, version: int) -> dict[str, Any]:
    """Dry run: the rules, then one tiny synthetic request per step (each step alone, so a slow
    first step cannot hide the others). Nothing is saved; the calls are real and cost a few tokens."""
    from aibroker.services.llm_service import (
        run_chat,  # late: llm_service pulls the whole provider stack
    )

    try:
        async with get_session() as db:
            q = await db.get(RouteQueueRow, name)
            v = await db.get(RouteQueueVersionRow, (name, version)) if q else None
            if q is None or v is None:
                raise HTTPException(404, "Version not found")
            kind = q.kind
            queue = _candidate(name, kind, v, version)
    except SQLAlchemyError as exc:
        raise HTTPException(503, _UNAVAILABLE) from exc
    found = problems(queue)
    out: dict[str, Any] = {"name": name, "version": version, "problems": found, "steps": [], "ok": False}
    if found:
        return out
    project = await _check_project()
    for i, step in enumerate(queue.steps, 1):
        item: dict[str, Any] = {"step": i, "provider": step.provider, "model": step.model,
                                "timeout_ms": step.timeout_ms}
        if queue.capability in _NO_SYNTHETIC or project is None:
            item.update(ok=None, outcome="skipped",
                        detail="no synthetic request for this capability" if project else "no project to bill")
            out["steps"].append(item)
            continue
        single = QueueVersion(
            name=name, version=version, capability=queue.capability, steps=(step,), kind=kind,
            deadline_ms=step.timeout_ms, json_required=queue.json_required, data_policy=queue.data_policy)
        trace: list[dict[str, Any]] = []
        began = time.monotonic()
        try:
            res = await run_chat(
                project=project, capability=queue.capability,
                messages=_CHECK_JSON_PROMPT if queue.json_required else _CHECK_PROMPT,
                model=None, max_tokens=32, temperature=0.0,
                response_format={"type": "json_object"} if queue.json_required else None,
                workflow="queue-check", queue=single, trace=trace)
        except Exception as exc:  # noqa: BLE001 — a failing step is the answer, not an error
            log.warning("queue check %s v%s step %s failed", name, version, i, exc_info=True)
            item.update(ok=False, outcome="error", detail=type(exc).__name__)
        else:
            answered = res is not None and hasattr(res, "provider")
            last = trace[-1] if trace else {}
            item.update(ok=answered, outcome="ok" if answered else last.get("outcome", "failed"),
                        model=getattr(res, "model", None) or step.model)
        item["ms"] = int((time.monotonic() - began) * 1000)
        out["steps"].append(item)
    out["ok"] = all(s["ok"] is not False for s in out["steps"])
    try:
        async with get_session() as db:
            _audit(db, "queue.check", name, version=version, ok=out["ok"])
    except SQLAlchemyError:
        log.warning("queue check audit failed", exc_info=True)
    return out


async def stats(name: str, hours: int = 24) -> dict[str, Any]:
    """Jobs, per-step share and spend of a queue over the last `hours` (default a day), from the
    `route` the worker stored on each job."""
    since = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=hours)
    try:
        async with get_session() as db:
            metas = list(await db.scalars(
                select(DeepJobRow.result_meta).where(
                    DeepJobRow.created_at >= since, DeepJobRow.result_meta.is_not(None),
                    DeepJobRow.result_meta["route"]["queue"].as_string() == name)))
            usage_ids = [m["route"]["chosen"]["usage_id"] for m in metas
                         if (m.get("route") or {}).get("chosen", {}) and m["route"]["chosen"].get("usage_id")]
            spend = 0.0
            if usage_ids:
                spend = float(await db.scalar(select(func.coalesce(func.sum(UsageLogRow.cost_usd), 0.0))
                                              .where(UsageLogRow.id.in_(usage_ids))) or 0.0)
    except SQLAlchemyError as exc:
        raise HTTPException(503, _UNAVAILABLE) from exc
    answered: dict[str, int] = {}
    attempts: dict[str, dict[str, int]] = {}
    for m in metas:
        route = m.get("route") or {}
        chosen = route.get("chosen") or {}
        if chosen.get("provider"):
            key = f"{chosen['provider']}/{chosen.get('model') or '-'}"
            answered[key] = answered.get(key, 0) + 1
        for s in route.get("steps") or []:
            if not s.get("provider"):
                continue
            key = f"{s['provider']}/{s.get('model') or '-'}"
            outcomes = attempts.setdefault(key, {})
            outcomes[s.get("outcome") or "?"] = outcomes.get(s.get("outcome") or "?", 0) + 1
    total = len(metas)
    return {"name": name, "hours": hours, "jobs": total, "spend_usd": round(spend, 6),
            "answered": [{"step": k, "count": n, "share": round(n / total, 4) if total else 0.0}
                         for k, n in sorted(answered.items(), key=lambda kv: -kv[1])],
            "attempts": [{"step": k, "outcomes": o} for k, o in sorted(attempts.items())]}


async def health() -> dict[str, Any]:
    """Per provider: keys usable now, in cooldown, dead; spend today and the last hour's calls."""
    now = datetime.now(UTC).replace(tzinfo=None)
    try:
        async with get_session() as db:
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
