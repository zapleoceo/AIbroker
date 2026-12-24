"""An interactive chat job does not sleep through its backoff when a key it can use is free again.

The backoff (5 s doubling to 300 s) is the same for every priority, so a live job could wait five
minutes beside a recovered key while fresh batch jobs took it. Before each claim the dispatcher looks
for ONE such job and runs it at once. The number of provider calls stays bounded:
- nothing runs while the keys of the job are cooling; a job gets one early attempt per recovery;
- one early attempt at a time per process: if it meets a 429, the key cools again and the other jobs
  stay asleep;
- it walks free keys only (`no_paid`) and never a subscription: paid steps keep their regular time;
- it is extra to the schedule: it spends no retry, moves no regular attempt, and only an answer ends the job.

State is per process, and the API runs two (`--workers 2`). So two early attempts may run at once, for two
different jobs: the claim is a conditional UPDATE, one job never runs twice at the same time. A job may
get one early attempt per recovery from each process, one after the other.
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

from sqlalchemy import Row, select, update

from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import ApiKeyModelCooldownRow, ApiKeyRow, DeepJobRow
from aibroker.providers.registry import paid_providers
from aibroker.routing.chains import CHAT_FAMILY, chain_for, pin_chain_for, scope_for
from aibroker.routing.key_tier import SUBSCRIPTION_ONLY
from aibroker.services import route_queues
from aibroker.services.deep_jobs import PRIORITY_INTERACTIVE

_MIN_RETRIES = 3                      # earlier retries come within 10 s anyway
_MIN_LEFT = timedelta(seconds=5)
_SCAN = 20


class Due(NamedTuple):
    """The regular schedule of a job that is running early."""
    run_after: datetime
    retry_count: int


_running: dict[int, Due] = {}
_tried: dict[int, datetime] = {}               # job id -> its last early attempt
_cooling: set[tuple[int, str | None]] = set()  # (key id, model or None for the whole key)
_recovered: dict[tuple[int, str | None], datetime] = {}


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def due(job_id: int) -> Due | None:
    return _running.get(job_id)


def finished(job_id: int) -> None:
    _running.pop(job_id, None)


def _observe(slot: tuple[int, str | None], until: datetime | None, now: datetime) -> bool:
    """Record one cooldown value; True while it is cooling. A success clears a key's cooldown
    before its time, so the moment it was first seen free counts as the recovery."""
    if until is not None and until > now:
        _cooling.add(slot)
        return True
    if slot in _cooling:
        _cooling.discard(slot)
        _recovered[slot] = now
    elif until is not None:
        _recovered[slot] = max(until, _recovered.get(slot, until))
    return False


async def _routes(row: Row[Any]) -> dict[str, set[str]]:
    """Free provider -> the models the job may use there; an empty set = any model."""
    name, paid = row.queue, paid_providers()
    if name and not get_settings().ROUTE_QUEUES_ENABLED:
        return {}
    pinned = bool(row.model)
    queue = (await route_queues.resolve(name) if name
             else await route_queues.for_capability(row.capability, pinned=pinned))
    if queue is None or queue.legacy:
        chain = pin_chain_for if pinned else chain_for
        return {provider: set() for provider in chain(row.capability)
                if provider not in paid}
    routes: dict[str, set[str]] = {}
    unnamed = {step.provider for step in queue.steps if step.model is None}
    for step in queue.steps:
        if step.tier != "paid" and step.provider not in paid:
            routes.setdefault(step.provider, set())
            if step.provider not in unnamed and step.model:
                routes[step.provider].add(step.model)
    return routes


def _key_recovered(key: Row[Any], models: set[str], cooled: dict[int, set[str]],
                   since: datetime) -> bool:
    """The key is usable for the job now and was not at `since`."""
    if (key.id, None) in _cooling or (models and models <= cooled.get(key.id, set())):
        return False
    if (at := _recovered.get((key.id, None))) and at > since:
        return True
    return any(at > since for (key_id, model), at in _recovered.items()
               if key_id == key.id and model is not None and (not models or model in models))


async def claim(backoff_s: Callable[[int], int]) -> DeepJobRow | None:
    """The oldest interactive chat job in backoff whose key came back, claimed as running; else None."""
    if _running:
        return None
    now = _now()
    async with get_session() as s:
        # Not the whole row: `request` holds the full prompt, and this runs on every pass.
        jobs = (await s.execute(
            select(DeepJobRow.id, DeepJobRow.capability, DeepJobRow.retry_count, DeepJobRow.run_after,
                   *(DeepJobRow.request[name].as_string().label(name)
                     for name in ("queue", "model", "key_tier"))).where(
                DeepJobRow.status == "pending", DeepJobRow.priority == PRIORITY_INTERACTIVE,
                DeepJobRow.capability.in_(CHAT_FAMILY), DeepJobRow.retry_count >= _MIN_RETRIES,
                DeepJobRow.run_after > now + _MIN_LEFT)
            .order_by(DeepJobRow.created_at).limit(_SCAN))).all()
        if not jobs:
            _tried.clear()
            return None
        keys = (await s.execute(select(ApiKeyRow.id, ApiKeyRow.provider, ApiKeyRow.scopes,
                                       ApiKeyRow.cooldown_until).where(
            ApiKeyRow.is_active.is_(True), ApiKeyRow.is_alive.is_(True),
            ApiKeyRow.tier == "free"))).all()
        parked = (await s.scalars(select(ApiKeyModelCooldownRow))).all()
    for key in keys:
        _observe((key.id, None), key.cooldown_until, now)
    cooled: dict[int, set[str]] = {}
    for row in parked:
        if _observe((row.api_key_id, row.model), row.cooldown_until, now):
            cooled.setdefault(row.api_key_id, set()).add(row.model)
    for job in jobs:
        if job.key_tier in ("paid", SUBSCRIPTION_ONLY):   # no free key may serve it
            continue
        since = max(job.run_after - timedelta(seconds=backoff_s(job.retry_count)),
                    _tried.get(job.id, datetime.min))
        routes, scope = await _routes(job), scope_for(job.capability)
        if not any(key.provider in routes and scope in key.scopes
                   and _key_recovered(key, routes[key.provider], cooled, since) for key in keys):
            continue
        async with get_session() as s:
            taken = await s.execute(
                update(DeepJobRow)
                .where(DeepJobRow.id == job.id, DeepJobRow.status == "pending",
                       DeepJobRow.run_after == job.run_after)
                .values(status="running", started_at=now))
            row = await s.get(DeepJobRow, job.id) if taken.rowcount else None
        if row is None:
            continue
        _tried[row.id] = now
        _running[row.id] = Due(job.run_after, job.retry_count)
        row.retry_count -= 1      # detached: the attempt being repeated, not one more
        return row
    return None
