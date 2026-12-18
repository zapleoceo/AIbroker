"""Route queues: read the active version of a queue, and hold its concurrency slots.

Policy and rules live in routing/queues.py; this module is the database and runtime side.
`resolve` caches each answer for a few seconds (a queue is read on every job) and fails OPEN to
the built-in system versions: a missing table or a sick database must never stop chat-fast /
chat-smart, whose built-in version is today's capability chain. A non-system queue that cannot
be read is unknown (the caller answers 404 / fails the job).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy import select

from aibroker.config import get_settings
from aibroker.db.engine import get_session
from aibroker.db.queue_models import RouteQueueRow, RouteQueueVersionRow
from aibroker.routing import shared_state
from aibroker.routing.queues import (
    CAPABILITY_SYSTEM_QUEUE,
    QueueInvalid,
    QueueVersion,
    builtin_system_version,
    is_system,
    parse_steps,
    validated,
)

log = logging.getLogger(__name__)

_CACHE_TTL_S = 10.0
_cache: dict[str, tuple[float, QueueVersion | None]] = {}

# Slot wait: how often a job waiting for a full queue looks again.
_SLOT_POLL_S = 0.2
_local_slots: dict[str, int] = {}


def clear_cache() -> None:
    _cache.clear()


def _from_rows(q: RouteQueueRow, v: RouteQueueVersionRow) -> QueueVersion:
    try:
        steps = parse_steps(v.steps)
    except QueueInvalid as e:
        raise QueueInvalid(q.name, e.problems) from e
    return validated(QueueVersion(
        name=q.name, version=v.version, capability=v.capability, steps=steps,
        deadline_ms=v.deadline_ms, kind=q.kind, hedge_after_ms=v.hedge_after_ms,
        max_concurrency=v.max_concurrency, json_required=v.json_required,
        data_policy=v.data_policy, note=v.note,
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


async def resolve(name: str) -> QueueVersion | None:
    """The version a job on queue `name` runs now: the active row, else for a system queue its
    built-in version 0; None = unknown queue. A broken active row is refused (logged) — a system
    queue then falls back to its built-in version, any other queue is unknown."""
    hit = _cache.get(name)
    now = time.monotonic()
    if hit is not None and hit[0] > now:
        return hit[1]
    try:
        found = await _load(name)
    except QueueInvalid as e:
        log.error("route queue %s: active version refused: %s", name, e)
        found = None
    except Exception:  # noqa: BLE001 — fail open: the built-in system queues must keep serving
        log.warning("route queue %s: lookup failed, using the built-in version", name,
                    exc_info=True)
        found = None
    if found is None and is_system(name):
        found = builtin_system_version(name)
    _cache[name] = (now + _CACHE_TTL_S, found)
    return found


async def for_capability(capability: str) -> QueueVersion | None:
    """The system queue a plain `capability=` job runs on (chat:fast -> chat-fast), else None.
    With ROUTE_QUEUES_ENABLED off the tables are never read: the built-in version is returned."""
    name = CAPABILITY_SYSTEM_QUEUE.get(capability)
    if name is None:
        return None
    if not get_settings().ROUTE_QUEUES_ENABLED:
        return builtin_system_version(name)
    return await resolve(name)


def _slot_key(name: str) -> str:
    return f"aib:qslot:{name}"


async def _try_take(name: str, limit: int, ttl_s: float) -> bool:
    shared = await shared_state.slot_acquire(_slot_key(name), limit, ttl_s)
    if shared is not None:
        return shared
    if _local_slots.get(name, 0) >= limit:
        return False
    _local_slots[name] = _local_slots.get(name, 0) + 1
    return True


async def _give_back(name: str) -> None:
    await shared_state.slot_release(_slot_key(name))
    if _local_slots.get(name):
        _local_slots[name] -= 1


@contextlib.asynccontextmanager
async def queue_slot(queue: QueueVersion | None, wait_s: float) -> AsyncIterator[bool]:
    """Hold one of the queue's `max_concurrency` slots for the walk; yields False when no slot
    freed within `wait_s` (the caller then does not run). A queue without a cap always yields
    True. Slots are shared across workers through Redis, per process without it."""
    limit = queue.max_concurrency if queue is not None else None
    if not limit or queue is None:
        yield True
        return
    ttl_s = queue.deadline_ms / 1000 + 30
    give_up = time.monotonic() + max(0.0, wait_s)
    taken = await _try_take(queue.name, limit, ttl_s)
    while not taken and time.monotonic() < give_up:
        await asyncio.sleep(_SLOT_POLL_S)
        taken = await _try_take(queue.name, limit, ttl_s)
    try:
        yield taken
    finally:
        if taken:
            await _give_back(queue.name)


def route_payload(queue: QueueVersion | None, steps: list[dict[str, Any]],
                  chosen: dict[str, Any] | None) -> dict[str, Any]:
    """The `route` object of a job response (T1 §5.2)."""
    return {"queue": queue.name if queue else None,
            "version": queue.version if queue else None,
            "steps": steps, "chosen": chosen}
