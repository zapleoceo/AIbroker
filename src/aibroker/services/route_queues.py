"""Route queues: read the active version of a queue, and hold its concurrency slots.

Policy and rules live in routing/queues.py; this module is the database and runtime side.
`resolve` caches each answer for a few seconds at submit (a queue is read on every job); the
worker reads it again fresh (`fresh=True`) right before the walk, so a revoked or changed queue is
never run from a stale copy. A read error falls back to the built-in system versions (today's
capability chain, the route chat-fast / chat-smart callers always had); for any other queue a
fresh read error raises QueueUnavailable (the job is retried later, never run on a guess).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy import select

from aibroker.config import get_settings
from aibroker.db.engine import get_session
from aibroker.db.queue_models import RouteQueueRow, RouteQueueVersionRow
from aibroker.providers.media_inputs import media_kinds
from aibroker.providers.model_table import OWNER_OFF
from aibroker.providers.registry import disabled_reason
from aibroker.providers.subscriptions import subscription_model
from aibroker.routing import shared_state
from aibroker.routing.queues import (
    CAPABILITY_SYSTEM_QUEUE,
    NIGHTLY,
    QueueInvalid,
    QueueStep,
    QueueVersion,
    builtin_system_version,
    is_system,
    on_lane,
    parse_steps,
    validated,
)

log = logging.getLogger(__name__)


class QueueUnavailable(RuntimeError):
    """A non-system queue could not be read right now (database error): retry, do not guess."""

_CACHE_TTL_S = 10.0
_cache: dict[str, tuple[float, QueueVersion | None]] = {}

# Slot wait: how often a job waiting for a full queue looks again.
_SLOT_POLL_S = 0.2
# A lease outlives the walk it guards by this much (the walk itself is bounded by the deadline).
_LEASE_MARGIN_S = 30.0
# Per-process leases when Redis is off or failing: queue -> {holder: monotonic expiry}.
_local_leases: dict[str, dict[str, float]] = {}


def clear_cache() -> None:
    _cache.clear()


def _switched_off(step: QueueStep, queue: str) -> bool:
    """A queue with its own verified model (video.recognize) does not wait for that model's general
    probe: only the owner's switch takes the step out."""
    off = disabled_reason(step.model)
    return off is not None and (off == OWNER_OFF or subscription_model(step.model, queue=queue) is None)


def _from_rows(q: RouteQueueRow, v: RouteQueueVersionRow) -> QueueVersion:
    try:
        steps = parse_steps(v.steps)
    except QueueInvalid as e:
        raise QueueInvalid(q.name, e.problems) from e
    # Switching a model off must not break the queues that name it: its step is left out.
    if left := tuple(s for s in steps if s.follow_latest or not _switched_off(s, q.name)):
        if len(left) < len(steps):
            log.info("route queue %s: %d step(s) skipped, model switched off", q.name,
                     len(steps) - len(left))
        steps = left
    return validated(QueueVersion(
        name=q.name, version=v.version, capability=v.capability, steps=steps,
        deadline_ms=v.deadline_ms, kind=q.kind, hedge_after_ms=v.hedge_after_ms,
        max_concurrency=v.max_concurrency, json_required=v.json_required,
        data_policy=v.data_policy, note=v.note, owner_project_id=q.owner_project_id,
        budget_usd_day=float(v.budget_usd_day) if v.budget_usd_day is not None else None,
    ))


async def _load(name: str) -> QueueVersion | None:
    async with get_session() as s:
        q = await s.get(RouteQueueRow, name)
        if q is None or q.active_version is None:
            return None
        v = await s.scalar(select(RouteQueueVersionRow).where(
            RouteQueueVersionRow.name == name, RouteQueueVersionRow.version == q.active_version,
            RouteQueueVersionRow.status == "active"))
        if v is None:
            return None
        return _from_rows(q, v)


async def resolve(name: str, *, fresh: bool = False) -> QueueVersion | None:
    """The version a job on queue `name` runs now: the active row, else for a system queue its
    built-in version 0; None = unknown queue. A broken active row is refused (logged) — a system
    queue then falls back to its built-in version, any other queue is unknown. `fresh` skips the
    cache (the worker's check right before the walk) and raises QueueUnavailable when a
    non-system queue cannot be read."""
    # This queue is immutable, including between admission and an agent retry.
    if name == NIGHTLY.name:
        return NIGHTLY
    hit = _cache.get(name)
    now = time.monotonic()
    if not fresh and hit is not None and hit[0] > now:
        return hit[1]
    try:
        found = await _load(name)
    except QueueInvalid as e:
        log.error("route queue %s: active version refused: %s", name, e)
        found = None
    except Exception as e:  # noqa: BLE001 — system queues fall back to their built-in version
        if fresh and not is_system(name):
            raise QueueUnavailable(f"route queue {name!r} cannot be read now") from e
        log.warning("route queue %s: lookup failed, using the built-in version", name,
                    exc_info=True)
        found = None
    if found is None and is_system(name):
        found = builtin_system_version(name)
    _cache[name] = (now + _CACHE_TTL_S, found)
    return found


async def for_capability(capability: str, *, pinned: bool = False) -> QueueVersion | None:
    """The system queue a plain `capability=` job runs on (chat:fast -> chat-fast), else None.
    Explicit model pins and disabled route queues keep the built-in capability walk."""
    name = CAPABILITY_SYSTEM_QUEUE.get(capability)
    if name is None:
        return None
    if pinned or not get_settings().ROUTE_QUEUES_ENABLED:
        return builtin_system_version(name)
    return await resolve(name)


def for_job(queue: QueueVersion, capability: str, messages: list[dict[str, Any]]) -> QueueVersion:
    """`queue` for a job stored on lane `capability`: an image, inline video or PDF sent to an agent
    chain waits on `vision` (routes/proxy.py) and runs the steps that read it. The active version
    is kept even when no step can serve the request."""
    if queue.is_agent and capability == "vision":
        return on_lane(queue, "vision", inline_media=bool(media_kinds(messages)))
    return queue


def _slot_key(name: str) -> str:
    return f"aib:qslot:{name}"


def _local_take(name: str, limit: int, holder: str, ttl_s: float) -> bool:
    now = time.monotonic()
    leases = {h: exp for h, exp in _local_leases.get(name, {}).items() if exp > now}
    if holder not in leases and len(leases) >= limit:
        _local_leases[name] = leases
        return False
    leases[holder] = now + ttl_s
    _local_leases[name] = leases
    return True


async def _try_take(name: str, limit: int, holder: str, ttl_s: float) -> bool:
    shared = await shared_state.lease_acquire(_slot_key(name), limit, holder, int(ttl_s * 1000))
    if shared is not None:
        return shared
    return _local_take(name, limit, holder, ttl_s)


async def _give_back(name: str, holder: str) -> None:
    await shared_state.lease_release(_slot_key(name), holder)
    _local_leases.get(name, {}).pop(holder, None)


@contextlib.asynccontextmanager
async def queue_slot(queue: QueueVersion | None, deadline_at: float,
                     walk_s: float = 0.0) -> AsyncIterator[bool]:
    """Hold one of the queue's `max_concurrency` leases for the walk; yields False when none
    freed before `deadline_at` (time.monotonic(): the SAME deadline the walk then runs under, so
    waiting for a slot eats into the queue's deadline instead of adding to it). A queue without
    a cap always yields True. `walk_s`: how long the walk may run past `deadline_at` (an agent
    chain, whose wait ends earlier than its steps), added to the lease. Leases are shared across workers through Redis (atomic, one per
    holder, each with its own expiry); with Redis off or failing they are per process."""
    limit = queue.max_concurrency if queue is not None else None
    if not limit or queue is None:
        yield True
        return
    holder = uuid.uuid4().hex
    ttl_s = max(0.0, deadline_at - time.monotonic()) + walk_s + _LEASE_MARGIN_S
    taken = await _try_take(queue.name, limit, holder, ttl_s)
    while not taken and time.monotonic() + _SLOT_POLL_S < deadline_at:
        await asyncio.sleep(_SLOT_POLL_S)
        taken = await _try_take(queue.name, limit, holder, ttl_s)
    try:
        yield taken
    finally:
        if taken:
            await _give_back(queue.name, holder)


def route_payload(queue: QueueVersion | None, steps: list[dict[str, Any]],
                  chosen: dict[str, Any] | None) -> dict[str, Any]:
    """The `route` object of a job response (T1 §5.2)."""
    route = {"queue": queue.name if queue else None,
             "version": queue.version if queue else None,
             "steps": steps, "chosen": chosen}
    if queue and not queue.legacy:
        route["plan"] = {"deadline_ms": queue.run_deadline_ms, "steps": [
            {"provider": step.provider, "model": step.model, "timeout_ms": step.timeout_ms,
             "tier": step.tier, "follow_latest": step.follow_latest}
            for step in queue.steps
        ]}
    if queue and queue.skipped_steps:
        route["skipped_steps"] = [
            {"provider": item.step.provider, "model": item.step.model,
             "timeout_ms": item.step.timeout_ms, "reason": item.reason}
            for item in queue.skipped_steps
        ]
    return route
