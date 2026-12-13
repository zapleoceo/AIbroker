"""Long-poll delivery of job results: GET /v1/jobs/{id}?wait=N and POST /v1/jobs/wait.

A waiter holds no DB session and no thread while it waits: it registers an
asyncio.Event for its job ids in this process and sleeps on it. Two things set it:

- Redis pub/sub (fast path, sub-second): every terminal transition written through
  `deep_jobs._finish` (chat, structured, vision, transcription, image, video, vivix)
  publishes the job id on CHANNEL; one subscriber task per process
  wakes the matching waiters.
- A per-process sweep (safety net): while anyone waits, ONE query per SWEEP_S checks
  every registered id for a terminal status, so a transition written by a path that
  does not publish (agent runs, stale-run reaper, media reconciliation) or a Redis outage still
  wakes the waiter within about a second. DB load is bounded per process, not per waiter.

One batch response carries at most MAX_RESPONSE_BYTES of stored results (see over_budget),
so 100 finished media jobs are never loaded and serialised at once.

Lost-wakeup race: a waiter registers first, then reads the DB once; a transition that
lands between the caller's read and the registration is caught by that read.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections import Counter
from typing import Any

from sqlalchemy import LargeBinary, Text, cast, func, select

from aibroker.db.engine import get_session
from aibroker.db.models import DeepJobFileRow, DeepJobRow

log = logging.getLogger(__name__)

CHANNEL = "aib:jobs:terminal"
TERMINAL_STATUSES = ("done", "error", "cancelled")
MAX_WAIT_S = 25          # well below nginx (120 s proxy_read_timeout) and Cloudflare (100 s)
MAX_IDS = 100
MAX_RESPONSE_BYTES = 16 * 1024 * 1024   # stored results in one POST /v1/jobs/wait response
_ID_BATCH = 10_000       # ids per status query
MAX_WAITERS_PER_PROJECT = 200
RETRY_AFTER_S = 2
SWEEP_S = 1.0

_waiters: dict[int, set[asyncio.Event]] = {}
_per_project: Counter[int] = Counter()
_tasks: list[asyncio.Task[None]] = []
_tasks_loop: asyncio.AbstractEventLoop | None = None
_pub_client: Any = None


class TooManyWaiters(Exception):
    """The project already has MAX_WAITERS_PER_PROJECT open long polls (HTTP 429)."""


def _redis_url() -> str:
    return os.environ.get("REDIS_URL", "")


def _wake(job_id: int) -> None:
    for event in _waiters.get(job_id, ()):
        event.set()


async def publish_terminal(job_id: int) -> None:
    """Announce that `job_id` reached a terminal status. Best effort: a missing or sick
    Redis only costs the waiter the sweep latency (about SWEEP_S), never an error."""
    _wake(job_id)                          # waiters in this very process, no round trip
    global _pub_client
    url = _redis_url()
    if not url:
        return
    try:
        if _pub_client is None:
            import redis.asyncio as redis_asyncio
            _pub_client = redis_asyncio.from_url(url, socket_connect_timeout=0.5,
                                                 socket_timeout=0.5)
        await _pub_client.publish(CHANNEL, str(job_id))
    except Exception as e:  # noqa: BLE001 — a wake-up hint must never fail a job write
        log.debug("job_wait: publish %s failed: %s", job_id, e)


async def _subscribe_while_waiting() -> None:  # pragma: no cover — needs a live Redis
    """Redis subscriber that lives only while this process has waiters (no idle task,
    no idle connection): it exits within a second of the last waiter leaving."""
    url = _redis_url()
    if not url:
        return
    import redis.asyncio as redis_asyncio
    while _waiters:
        client = None
        try:
            client = redis_asyncio.from_url(url, socket_connect_timeout=2, socket_timeout=5)
            pubsub = client.pubsub(ignore_subscribe_messages=True)
            await pubsub.subscribe(CHANNEL)
            while _waiters:
                message = await pubsub.get_message(timeout=1.0)
                if message and message.get("type") == "message":
                    try:
                        _wake(int(message["data"]))
                    except (TypeError, ValueError):
                        continue
            await pubsub.aclose()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — the sweep covers the outage
            log.warning("job_wait: redis subscriber down (%s); sweep-only for now", e)
            await asyncio.sleep(min(5.0, SWEEP_S * 5))
        finally:
            if client is not None:
                with contextlib.suppress(Exception):
                    await client.aclose()


async def terminal_ids(ids: list[int]) -> set[int]:
    """Which of `ids` are terminal. Queried in batches: asyncpg caps one statement at 32767
    bind parameters, and a sweep over more waiters than that would fail as a whole."""
    found: set[int] = set()
    if not ids:
        return found
    async with get_session() as s:
        for start in range(0, len(ids), _ID_BATCH):
            rows = await s.scalars(select(DeepJobRow.id).where(
                DeepJobRow.id.in_(ids[start:start + _ID_BATCH]),
                DeepJobRow.status.in_(TERMINAL_STATUSES)))
            found.update(rows.all())
    return found


async def over_budget(ids: list[int]) -> set[int]:
    """Which of these terminal jobs do not fit one POST /v1/jobs/wait response. Sizes are
    computed in the database, so nothing heavy is loaded to decide. The budget goes to the
    longest-finished job first (newer ones cannot starve a large result), and that one is
    delivered however big it is, so every call makes progress."""
    if len(ids) < 2:
        return set()
    row = DeepJobRow
    async with get_session() as s:
        sqlite = s.get_bind().dialect.name == "sqlite"

        def octets(col: Any) -> Any:
            size = func.length(cast(col, LargeBinary)) if sqlite else func.octet_length(col)
            return func.coalesce(size, 0)

        files = select(func.sum(DeepJobFileRow.size)).where(
            DeepJobFileRow.job_id == row.id).scalar_subquery()
        sizes = (await s.execute(
            select(row.id, octets(row.result_text) + octets(cast(row.result_meta, Text)),
                   func.coalesce(files, 0))
            .where(row.id.in_(ids))
            .order_by(row.completed_at.asc().nulls_first(), row.id))).all()
    used, deferred = 0, set()
    for job_id, inline, raw_files in sizes:
        size = inline + raw_files * 4 // 3          # raw file bytes are served as base64
        if used and used + size > MAX_RESPONSE_BYTES:
            deferred.add(job_id)
        else:
            used += size
    return deferred


async def _sweep_while_waiting() -> None:
    """One status query per SWEEP_S for every id being waited on; exits as soon as
    this process has no waiters (restarted by the next one)."""
    while _waiters:
        await asyncio.sleep(SWEEP_S)
        if not _waiters:
            return
        try:
            for job_id in await terminal_ids(list(_waiters)):
                _wake(job_id)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — the next sweep retries
            log.warning("job_wait: sweep failed: %s", e)


def _ensure_started() -> None:
    """Start whichever of the sweep and the subscriber is not running in this loop; a running
    one is shared by every waiter and never restarted (a restart would postpone the sweep).
    Called after the waiter registered, so the tasks see a non-empty registry."""
    global _tasks_loop
    loop = asyncio.get_running_loop()
    if _tasks_loop is not loop:
        _tasks.clear()
        _tasks_loop = loop
    _tasks[:] = [t for t in _tasks if not t.done()]
    running = {t.get_name() for t in _tasks}
    if "job-wait-sweep" not in running:
        _tasks.append(asyncio.create_task(_sweep_while_waiting(), name="job-wait-sweep"))
    if _redis_url() and "job-wait-redis" not in running:
        _tasks.append(asyncio.create_task(_subscribe_while_waiting(), name="job-wait-redis"))


async def stop() -> None:
    """Shutdown hook: cancel the per-process sweep and subscriber."""
    for t in _tasks:
        t.cancel()
    _tasks.clear()


async def wait_any(project_id: int, ids: list[int], wait_s: float) -> None:
    """Return as soon as any of `ids` is terminal, or after `wait_s` seconds.
    Raises TooManyWaiters when the project already holds MAX_WAITERS_PER_PROJECT."""
    if not ids or wait_s <= 0:
        return
    if _per_project[project_id] >= MAX_WAITERS_PER_PROJECT:
        raise TooManyWaiters
    event = asyncio.Event()
    _per_project[project_id] += 1
    for job_id in ids:
        _waiters.setdefault(job_id, set()).add(event)
    _ensure_started()
    try:
        if await terminal_ids(ids):        # registered first: no lost wake-up
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(event.wait(), timeout=min(wait_s, MAX_WAIT_S))
    finally:
        for job_id in ids:
            group = _waiters.get(job_id)
            if group is not None:
                group.discard(event)
                if not group:
                    del _waiters[job_id]
        _per_project[project_id] -= 1
        if _per_project[project_id] <= 0:
            del _per_project[project_id]
