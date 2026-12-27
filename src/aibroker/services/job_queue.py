"""Job queue dispatcher — drains the `deep_jobs` queue with backpressure.

Submit (services/deep_jobs.submit_job) only ENQUEUES a `pending` row. This
loop is what actually runs the calls: woken instantly by submit's NOTIFY (or
by the `_IDLE_POLL_INTERVAL_S` fallback poll; plain `_POLL_INTERVAL_S` polling
on SQLite), it claims up to `_MAX_CONCURRENCY` pending rows (atomic UPDATE …
FOR UPDATE SKIP LOCKED, so the 2 uvicorn workers each run this loop and never
double-claim a job), runs each via run_chat, and writes the result back.
Started once per web worker from the app lifespan (main.py); cancelled cleanly
on shutdown.

Why a drained queue instead of the old fire-and-forget `asyncio.create_task`:
  - Survives a worker restart (a deploy). A job whose worker died mid-run sits
    in `running` past the stale window and is re-queued by the next tick — the
    request isn't lost, just delayed. A few minutes of broker downtime delays
    answers; it never drops them.
  - Backpressure. A flood of submits no longer means a flood of concurrent
    provider calls — at most `_MAX_CONCURRENCY` run per worker; the rest wait
    their turn in the queue.
  - Transient no-capacity is retried. If run_chat finds no available provider
    right now (whole pool cooling), the job is re-queued with backoff instead
    of failing — it drains as capacity frees up. Capped at `_MAX_RETRIES` so a
    genuinely impossible job eventually errors rather than looping forever.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
from sqlalchemy import func, select, text, update

from aibroker.agent import opencode_qa
from aibroker.agent.failover import failover_waiting_runs
from aibroker.agent.runs import fail_disabled_project_runs
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.media_models import MediaDispatchRow
from aibroker.db.models import DeepJobRow, ProjectRow
from aibroker.db.resilience import retry_stale_statement
from aibroker.providers.catalog import UnknownModel
from aibroker.providers.subscriptions import VIDEO_MODEL, VIDEO_QUEUE
from aibroker.routing.chains import has_paid_tail
from aibroker.routing.key_tier import normalize as normalize_key_tier
from aibroker.routing.queues import (
    NIGHTLY,
    NO_RETRY_DEADLINE_MS,
    SUBSCRIPTION_PROVIDERS,
    QueueVersion,
)
from aibroker.services import (
    early_retry,
    queue_quota,
    route_queues,
    speech_jobs,
    subscription_chain,
    subscription_only,
    subscription_primary,
)
from aibroker.services.attempt import PaidCall, paid_call
from aibroker.services.deep_jobs import AUDIO_FIELD, JOBS_CHANNEL, VIDEO_ROUTE_FIELD, _finish
from aibroker.services.image_service import (
    IMAGE_FIELD,
    IMAGE_MAX_RETRIES,
    ImagePaidTimeout,
    image_request_from_job,
    run_image,
)
from aibroker.services.image_unknown import end_unknown_image
from aibroker.services.job_control import cancel_flag
from aibroker.services.job_meta import log_tag
from aibroker.services.llm_service import (
    _CHAT_WALL_DEADLINE_S,
    CANCELLED,
    CONTENT_FAILED,
    ChatOutcome,
    RequestRejected,
    TranscribeBudgetExhausted,
    _BudgetExhausted,
    _exhausted_for,
    cap_message,
    free_only,
    run_chat,
    run_transcribe,
)
from aibroker.services.media_dispatch import (
    MediaDispatch,
    MediaUnknown,
    media_quarantine,
    media_wait,
)
from aibroker.services.project_gate import (
    PROJECT_DISABLED,
    SENT_CALL_NOT_RETRIED,
    ProjectDisabled,
    QueuedJob,
    is_disabled,
    project_enabled,
    queued_job,
)
from aibroker.services.request_cap import return_request
from aibroker.services.video_service import (
    VIDEO_FIELD,
    VIDEO_MAX_RETRIES,
    run_video,
    video_request_from_job,
    video_route_meta,
)
from aibroker.services.vivix_jobs import VIVIX_FIELD, VIVIX_UNRESOLVED, release_unsent
from aibroker.services.vivix_jobs import execute as execute_vivix
from aibroker.telemetry.notifier import alert
from aibroker.telemetry.request_context import job_request_id, request_scope

log = logging.getLogger(__name__)

# Explicit RETURNING column list (never a star projection): behind pgbouncer's server-side
# prepared statements a star projection changes result type after ADD COLUMN and
# Postgres cannot re-plan it (InvalidCachedStatementError, prod 2026-10-13).
_JOB_COLS_SQL = ", ".join(c.name for c in DeepJobRow.__table__.columns)

# Slots are almost entirely I/O waits (a provider call blocks ~1-60s), so the
# ceiling gates throughput, not CPU. 8 floored storm throughput at 8×60s while
# the queue backed up (2026-07-16); 24 gives real headroom. Env-tunable for a
# node that needs to dial it back.
_MAX_CONCURRENCY = int(os.environ.get("JOB_MAX_CONCURRENCY", "24"))
_POLL_INTERVAL_S = float(os.environ.get("JOB_POLL_INTERVAL_S", "1.0"))
# With the LISTEN/NOTIFY wake-up (Postgres) the timed poll is only a fallback
# for a missed NOTIFY, so it can be lazier than the old 1s hot poll.
_IDLE_POLL_INTERVAL_S = 5.0
_LISTEN_RECONNECT_MAX_S = 30.0
_MAX_RETRIES = int(os.environ.get("JOB_MAX_RETRIES", "8"))
# A walk where every provider returned a billed EmptyBody / InvalidJSON and nothing
# transient happened is a verdict on the PROMPT: re-running it 8 times just re-bills
# the same input (2026-10-04: ~36 attempts / 13 min for one job). One retry covers
# the odd coin-flip empty; then the job fails with an honest message.
_MAX_CONTENT_RETRIES = int(os.environ.get("JOB_MAX_CONTENT_RETRIES", "1"))
# Worker deaths a transcription job survives: a re-run may be billed again. Only the
# stale reclaim uses it; a failed attempt keeps the general budget.
_TRANSCRIPTION_MAX_WORKER_DEATHS = 2
# A `running` row whose worker died mid-call is re-queued after this long. Must
# sit safely ABOVE the longest a live worker can hold a job: run_chat's own hard
# backstop is _DEEP_CALL_TIMEOUT_S (19 min via asyncio.wait_for), so a live
# worker always returns within ~19 min. 25 min gives a 6-min margin — a job
# still `running` past it means the worker really died, not that it's slow.
# (At 20 min the margin was ~1 min: a legit 19-min deep call could be re-queued
# and double-executed. See fix 2026-07-10.)
_STALE_RUNNING_S = 25 * 60

# Graceful shutdown (SIGTERM → lifespan exit): in-flight calls get this long to
# finish naturally, then are cancelled and the jobs THIS process still holds are
# put straight back to `pending`. Without it every deploy left them `running`
# with no executor until the 25-min stale reclaim above (2026-10-13: vision jobs
# 552804/552805 sat 22 min after a restart). Clamped below main.py's 15 s wait
# on the dispatcher so the requeue itself is never cut off.
# Whole-stop budget vs Docker's `stop_grace_period: 30s` (SIGKILL timer starts at
# SIGTERM): uvicorn drains open HTTP requests first (`--timeout-graceful-shutdown
# 10`), then main.py gives the dispatcher 15 s = this grace (<= 8) + cancel +
# release. 10 + 15 = 25 s, leaving ~5 s for the engine close.
_SHUTDOWN_GRACE_S = min(float(os.environ.get("JOB_SHUTDOWN_GRACE_S", "5")), 8.0)

# Jobs this process claimed and has not finished: job id -> the started_at it
# claimed with. Only _execute_guarded writes it; an entry survives only when the
# task was cancelled (shutdown), which is exactly the set to hand back.
_CLAIMED: dict[int, datetime | None] = {}
# Same lifetime: did the job send a paid call whose answer may be lost with the task.
_PAID_CALLS: dict[int, PaidCall] = {}

# How long a FINISHED job (done/error/cancelled) is kept before it is deleted. Nothing
# reads them: the dashboard and monitor never touch deep_jobs, and a caller
# polls its result within seconds — a week is already far past any real poll.
# Left unbounded until 2026-07-26 the table had grown to 1.6 GB / 103k rows,
# because every row stores the FULL request payload (Stepan's system prompt
# alone is ~79k chars, and async transcription now parks audio there too). That
# made the nightly dump ~886 MB of finished work nobody would ever read again.
# Deletion is capped per pass so a first run on a huge backlog can't lock the
# table or blow up WAL — it simply takes several passes to catch up.
JOB_RETENTION_DAYS = int(os.environ.get("JOB_RETENTION_DAYS", "7"))
_JOB_RETENTION_BATCH = int(os.environ.get("JOB_RETENTION_BATCH", "5000"))
# Stale-running requeue cadence. Its window is _STALE_RUNNING_S (25 min), so
# sweeping every ~1-5 s tick bought nothing but a write-lock round trip.
_REQUEUE_STALE_EVERY_S = 60.0
# Subscription-first runs waiting for a codex slot are checked this often (queue timeout ~20 s).
_SUBSCRIPTION_SWEEP_EVERY_S = 5.0
# Dispatcher ticks between retention sweeps. The tick fires as often as once a
# second, and this is pure housekeeping — at the 5s idle poll this is roughly
# every 25 minutes, and a busy loop only makes it more frequent, never less.
_PURGE_EVERY_TICKS = int(os.environ.get("JOB_RETENTION_EVERY_TICKS", "300"))

# usage_log / audit_log had NO retention at all (2026-09-07 review) — the
# purge above was written for deep_jobs after it hit 1.6GB, and nothing ever
# covered the two tables written on EVERY attempt. Measured: usage_log 618MB /
# 1.92M rows back to June; audit_log 255MB / 842k rows of which 99.98% are
# `cap_block` — a per-attempt breadcrumb that is useful for a couple of weeks
# and pure weight after. usage_log is billing-relevant and feeds the daily-cap
# SQL (which only ever looks at TODAY), so it keeps a long window. Same batched
# DELETE as deep_jobs so a first sweep over the backlog cannot hold a lock.
_USAGE_RETENTION_DAYS = int(os.environ.get("USAGE_RETENTION_DAYS", "120"))
_AUDIT_CAPBLOCK_RETENTION_DAYS = int(os.environ.get("AUDIT_CAPBLOCK_RETENTION_DAYS", "14"))
_AUDIT_RETENTION_DAYS = int(os.environ.get("AUDIT_RETENTION_DAYS", "365"))


# Errors that retrying cannot fix: the job's own request is malformed (missing
# field, bad value, incompatible tool request). Re-running them 8 times just
# burns provider attempts and delays the honest failure by ~10 minutes.
_DETERMINISTIC_ERRORS = (ValueError, TypeError, KeyError)

# Dispatcher tick failures (DB outage): back off exponentially instead of
# hammering a down database every second, and log the full traceback once per
# window rather than every tick (a 10-minute outage wrote ~600 tracebacks).
_TICK_BACKOFF_MAX_S = 30.0
_TICK_TRACEBACK_EVERY_S = 60.0


class _TickFailures:
    """Consecutive-failure tracker for the dispatcher loop."""

    def __init__(self, clock=time.monotonic) -> None:
        self._clock = clock
        self.consecutive = 0
        self._last_traceback = float("-inf")

    def ok(self) -> None:
        self.consecutive = 0

    def failed(self) -> tuple[float, bool]:
        """Record a failure -> (extra wait in seconds, log the full traceback?)."""
        self.consecutive += 1
        now = self._clock()
        full = now - self._last_traceback >= _TICK_TRACEBACK_EVERY_S
        if full:
            self._last_traceback = now
        return min(2.0 ** (self.consecutive - 1), _TICK_BACKOFF_MAX_S), full


def _backoff_s(retry_count: int) -> int:
    """Delay before a re-queued job is eligible again: 5,10,20,… capped at 300."""
    return min(5 * (2 ** max(0, retry_count - 1)), 300)


async def _requeue_stale_running() -> None:  # pragma: no cover
    """A `running` row past the stale window means its worker died mid-call
    (a deploy/crash). Re-queue it (or error it after too many dead workers) so
    the request isn't stuck forever. Idempotent; safe to run every tick. The
    limit is per capability (_max_worker_deaths) and compares `worker_deaths`
    only; `retry_count` is still bumped, as for any run that must be repeated.

    Postgres-only (make_interval) — covered for real by the SKIP-LOCKED
    Postgres run: test_job_queue.py::test_requeue_stale_running_reclaims_dead_
    worker_job (skipif ON_SQLITE), invisible to the SQLite diff-cover run."""
    await _reconcile_stale_media()
    await _reconcile_stale_speech()
    # CAST: Postgres would type a CASE made of bare parameters as text.
    cap = ("CASE capability "
           "  WHEN 'video' THEN CAST(:video AS INTEGER) "
           "  WHEN 'image' THEN CAST(:image AS INTEGER) "
           "  WHEN 'transcription' THEN CAST(:transcription AS INTEGER) "
           "  ELSE CAST(:max AS INTEGER) END")
    async with get_session() as s:
        await s.execute(
            text(
                "UPDATE deep_jobs SET "
                f"  status = CASE WHEN worker_deaths + 1 > {cap} THEN 'error' ELSE 'pending' END, "
                f"  error_message = CASE WHEN worker_deaths + 1 > {cap} "
                "    THEN 'gave up after repeated worker deaths mid-run' ELSE error_message END, "
                f"  completed_at = CASE WHEN worker_deaths + 1 > {cap} THEN now() ELSE completed_at END, "
                "  started_at = NULL, "
                "  retry_count = retry_count + 1, "
                "  worker_deaths = worker_deaths + 1 "
                "WHERE status = 'running' AND capability NOT LIKE 'agent:%' "
                "  AND capability <> 'speech' "
                "  AND NOT EXISTS (SELECT 1 FROM media_dispatch m WHERE m.job_id=deep_jobs.id "
                "    AND m.provider_id IS NOT NULL AND m.phase IN ('submitted','settled') "
                f"    AND (worker_deaths + 1 > {cap} OR error_message='reconciliation_manual_running')) "
                "  AND started_at < now() - make_interval(secs => :stale)"
            ),
            {**{c: _max_worker_deaths(c) for c in ("video", "image", "transcription")},
             "max": _MAX_RETRIES, "stale": _STALE_RUNNING_S},
        )


async def _sweep_subscription_first() -> None:
    """Hand subscription-first runs that got no codex slot in time back to the API walk.
    Runs even with SUBSCRIPTION_PRIMARY empty (leftover handoffs); never breaks the loop."""
    try:
        await subscription_primary.expire_overdue()
    except Exception as e:  # noqa: BLE001
        log.warning("subscription-first queue sweep failed: %s", e)


_QUOTA_FAILOVER_EVERY_S = 10.0
_last_quota_failover = float("-inf")


async def _sweep_quota_failover() -> None:
    """Move queued subscription runs off a provider that is out of quota to the other one
    (agent/failover.py), at most every _QUOTA_FAILOVER_EVERY_S. Off while AGENT_QUOTA_FAILOVER
    is empty; never breaks the loop."""
    global _last_quota_failover
    if time.monotonic() - _last_quota_failover < _QUOTA_FAILOVER_EVERY_S:
        return
    _last_quota_failover = time.monotonic()
    try:
        await failover_waiting_runs()
    except Exception as e:  # noqa: BLE001
        log.warning("quota failover sweep failed: %s", e)


async def _sweep_disabled_agent_runs() -> None:
    """End queued agent runs of disabled projects: the agent workers' DB role cannot see the
    flag (services/project_gate.py). Never breaks the dispatcher loop."""
    try:
        await fail_disabled_project_runs()
    except Exception as e:  # noqa: BLE001
        log.warning("disabled-project agent sweep failed: %s", e)


async def _reconcile_stale_speech() -> None:
    cutoff = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=_STALE_RUNNING_S)
    async with get_session() as s:
        stale = (await s.execute(select(DeepJobRow.id, DeepJobRow.started_at).where(
            DeepJobRow.status == "running", DeepJobRow.capability == "speech",
            DeepJobRow.started_at < cutoff,
        ).order_by(DeepJobRow.started_at).limit(200))).all()
    for job_id, claim in stale:
        await speech_jobs._stop_claim(job_id, claim)


async def _reconcile_stale_media() -> None:
    # Fence unknown media and spent manual grants before generic retry.
    async with get_session() as s:
        stale = (await s.scalars(select(DeepJobRow).where(
            DeepJobRow.status == "running", DeepJobRow.capability == "video",
            DeepJobRow.started_at < datetime.now(UTC).replace(tzinfo=None)
            - timedelta(seconds=_STALE_RUNNING_S)))).all()
    for job in stale:
        if VIVIX_FIELD not in job.request:
            await media_quarantine(job.id, job.started_at, worker_died=True)
            # Same cap as the reclaim UPDATE, which skips a known receipt past it.
            await media_wait(job.id, job.started_at, worker_died=True,
                             force=job.worker_deaths + 1 > _max_worker_deaths("video"))


@retry_stale_statement
async def _claim_batch(limit: int) -> list[DeepJobRow]:  # pragma: no cover
    """Atomically claim up to `limit` eligible pending rows → running. FOR
    UPDATE SKIP LOCKED lets every worker's loop claim in parallel without ever
    grabbing the same job. Postgres-only (SKIP LOCKED) — covered via the
    Postgres drain_once tests in test_job_queue.py (skipif ON_SQLITE)."""
    if limit <= 0:
        return []
    async with get_session() as s:
        rows = (await s.execute(
            text(
                "UPDATE deep_jobs SET status = 'running', started_at = now() "
                "WHERE id IN ("
                "  SELECT id FROM deep_jobs "
                "  WHERE status = 'pending' AND capability NOT LIKE 'agent:%' "
                "    AND (run_after IS NULL OR run_after < now()) "
                "  ORDER BY priority, created_at "
                "  LIMIT :n "
                "  FOR UPDATE SKIP LOCKED"
                f") RETURNING {_JOB_COLS_SQL}"
            ),
            {"n": limit},
        )).mappings().all()
    return [DeepJobRow(**dict(r)) for r in rows]


async def _claim_early() -> list[DeepJobRow]:
    """At most one interactive job whose key came back during its backoff. Never raises:
    a failure here must not stop the regular claim."""
    try:
        row = await early_retry.claim(_backoff_s)
    except Exception as e:  # noqa: BLE001
        log.warning("early retry skipped: %s", e)
        return []
    return [row] if row is not None else []


async def _requeue_or_fail(job_id: int, retry_count: int, reason: str,
                            expect_started_at: datetime | None = None,
                            max_retries: int | None = None,
                            result_meta: dict[str, Any] | None = None) -> None:  # pragma: no cover
    """A job attempt didn't produce a result (no capacity, or an error). Retry
    with backoff until `_MAX_RETRIES`, then give up and mark it error. Covered
    by test_job_queue.py's Postgres tests (test_drain_once_requeues_when_no_
    provider / test_drain_once_errors_after_max_retries), skipif ON_SQLITE.

    `expect_started_at` is the value this worker claimed the job with. Every
    write is guarded on it (matching _finish's success-path guard) so a stale
    worker whose job was already stale-reclaimed and re-claimed by another
    worker can't clobber the live claim — reset its started_at, or fail a job
    that's legitimately running elsewhere (2026-07-19 review: only the success
    path was guarded, so the error/no-provider paths could double-execute).

    Cancel ends ordinary work here; known media receipts retain GET-only reconciliation."""
    if await media_quarantine(job_id, expect_started_at):
        return
    if await media_wait(job_id, expect_started_at,
                        force=retry_count + 1 > (_MAX_RETRIES if max_retries is None else max_retries)):
        return
    async with get_session() as s:
        receipt = await s.get(MediaDispatchRow, job_id)
        reconcile = bool(receipt and receipt.provider_id and receipt.phase in ("submitted", "settled"))
    if await cancel_flag(job_id) and not reconcile:
        await _finish(job_id, status="cancelled", expect_started_at=expect_started_at)
        return
    if retry_count + 1 > (_MAX_RETRIES if max_retries is None else max_retries):
        await _finish(job_id, status="error",
                       error_message=f"{reason} (gave up after {retry_count} retries)",
                       result_meta=result_meta,
                       expect_started_at=expect_started_at)
        return
    if reconcile:
        # Cancellation prohibits generation, but must not discard GET-only accounting recovery.
        async with get_session() as s:
            await s.execute(update(DeepJobRow).where(
                DeepJobRow.id == job_id, DeepJobRow.project_id == receipt.project_id,
                DeepJobRow.status == "running", DeepJobRow.started_at == expect_started_at,
            ).values(status="pending", started_at=None, retry_count=retry_count + 1,
                     run_after=datetime.now(UTC).replace(tzinfo=None)
                     + timedelta(seconds=_backoff_s(retry_count + 1))))
        return
    early = early_retry.due(job_id)    # an early attempt leaves the regular schedule as it was
    async with get_session() as s:
        await s.execute(
            text(
                "UPDATE deep_jobs SET status = 'pending', started_at = NULL, "
                "  retry_count = :rc, "
                "  run_after = COALESCE(CAST(:due AS timestamp), now() + make_interval(secs => :backoff)) "
                "WHERE id = :id AND status = 'running' "
                "  AND (CAST(:expected AS timestamp) IS NULL OR started_at = :expected)"
            ),
            {"id": job_id, "rc": early.retry_count if early else retry_count + 1,
             "backoff": _backoff_s(retry_count + 1), "due": early.run_after if early else None,
             "expected": expect_started_at},
        )


async def _release_claim(job_id: int, started_at: datetime | None,
                         paid_sent: bool = False) -> bool:
    """Hand a job this process claimed back to the queue, eligible immediately (an early
    attempt: at its regular time, so no paid step runs ahead of schedule).
    Guarded on status='running' AND the exact started_at we claimed with (the
    same claim guard as _requeue_or_fail/_finish): a job that finished, or was
    stale-reclaimed and re-claimed by another process, is left alone. retry_count
    is deliberately NOT bumped — an operator restart is not a failed attempt and
    must not eat the retry budget. `paid_sent` (a paid call was interrupted or its
    answer not stored) counts in worker_deaths, under the stale reclaim's cap: a
    re-run may be billed again. Returns True when the claim was resolved."""
    if started_at is None:
        return False
    async with get_session() as s:
        capability = await s.scalar(select(DeepJobRow.capability).where(DeepJobRow.id == job_id))
    if capability == "speech":
        return await speech_jobs._stop_claim(job_id, started_at)
    if await media_quarantine(job_id, started_at):
        return True
    if await media_wait(job_id, started_at):
        return True
    claim = (DeepJobRow.id == job_id, DeepJobRow.status == "running",
             DeepJobRow.started_at == started_at)
    counted = {"worker_deaths": DeepJobRow.worker_deaths + 1} if paid_sent else {}
    if paid_sent:
        async with get_session() as s:
            spent = await s.execute(
                update(DeepJobRow)
                .where(*claim, DeepJobRow.worker_deaths >= _max_worker_deaths(capability),
                       DeepJobRow.cancel_requested.is_(False))
                .values(**counted))
        if spent.rowcount:
            await _finish(job_id, status="error",
                          error_message="gave up after repeated interruptions of a paid call",
                          expect_started_at=started_at)
            return True
    early = early_retry.due(job_id)
    early_retry.finished(job_id)
    async with get_session() as s:
        res = await s.execute(
            update(DeepJobRow)
            .where(*claim)
            .values(status="pending", started_at=None,
                    run_after=early.run_after if early else func.now(),   # DB clock, like the claim's now()
                    **counted)
        )
        return bool(res.rowcount)


async def release_claimed_jobs() -> int:
    """Shutdown: return every job this process still holds to `pending`. One INFO
    line per released job; a failing row never blocks the rest."""
    released = 0
    for job_id, started_at in list(_CLAIMED.items()):
        _CLAIMED.pop(job_id, None)
        mark = _PAID_CALLS.pop(job_id, None)
        try:
            if await _release_claim(job_id, started_at, bool(mark and mark.sent)):
                released += 1
                log.info("shutdown: job %d claim resolved", job_id)
        except Exception:  # noqa: BLE001 — stale reclaim still covers it
            log.exception("shutdown: could not release job %d", job_id)
    return released


async def _run_transcription_job(project: ProjectRow, req: dict[str, Any], *, last_attempt: bool):
    """Async transcription: decode the queued audio and walk the normal
    transcription chain.

    Async exists for this capability because the chain's fallback (self-hosted
    faster-whisper) legitimately takes 131-168s on this host — far past any
    sane client read timeout, so a sync call simply lost those transcripts.
    Queued, the slow path gets to finish and the caller polls for it. The fast
    path (groq, ~750ms) is unaffected and still available synchronously.

    TranscribeFailed propagates to _execute's handler → requeue/fail like any
    other job error, so a voice is retried rather than dropped. A spent budget
    ends the job like the other lanes, unless a free key may still serve it on a
    later attempt."""
    audio = base64.b64decode(req[AUDIO_FIELD])
    try:
        return await run_transcribe(
            project=project, audio=audio,
            filename=req.get("filename") or "audio.ogg",
            workflow=req.get("workflow"),
            key_tier=normalize_key_tier(req.get("key_tier")),
        )
    except TranscribeBudgetExhausted as e:
        if e.retryable and not last_attempt:
            raise
        return _exhausted_for(e)


async def _run_video_job(project: ProjectRow, req: dict[str, Any], dispatch: MediaDispatch):  # pragma: no cover - exercised via the Postgres drain_once tests
    """Async video clip: rebuild the queued request and walk the paid video keys.
    A VideoRejected (ValueError) ends the job at once; VideoFailed is retried at
    most VIDEO_MAX_RETRIES times, because every finished generation is billed."""
    return await run_video(
        project=project, request=video_request_from_job(req[VIDEO_FIELD]),
        model=req.get("model"), workflow=req.get("workflow"),
        dispatch=dispatch, route_timeout_ms=(req.get(VIDEO_ROUTE_FIELD) or {}).get("timeout_ms"),
    )


async def _run_image_job(project: ProjectRow, req: dict[str, Any]):
    """Async image: rebuild the queued request and walk the paid image keys. An
    ImageRejected (ValueError) ends the job at once; ImageFailed is retried at most
    IMAGE_MAX_RETRIES times, because every finished image is billed; after
    ImagePaidTimeout the job is never run again."""
    return await run_image(
        project=project, request=image_request_from_job(req[IMAGE_FIELD]),
        model=req.get("model"), workflow=req.get("workflow"),
    )


def _max_retries_for(capability: str) -> int | None:
    """Paid media lanes retry less than chat: each finished generation is billed."""
    return {"video": VIDEO_MAX_RETRIES, "image": IMAGE_MAX_RETRIES}.get(capability)


def _max_worker_deaths(capability: str) -> int:
    """How many dead workers a job survives before the stale reclaim gives up."""
    if capability == "transcription":
        return _TRANSCRIPTION_MAX_WORKER_DEATHS
    cap = _max_retries_for(capability)
    return _MAX_RETRIES if cap is None else cap


async def _end_disabled(row: DeepJobRow, *, call_sent: bool = False) -> None:
    """End a claimed job of a deactivated project; no provider call is made here.

    Nothing sent: `project_disabled`, the unsent hold released, and the request-cap unit back
    for a job no provider was ever tried for. A call that went out keeps what it booked or
    holds, and the job never reads as `project_disabled` for it: a fenced one (speech, video,
    Vivix) keeps its reconciliation state, any other ends `sent_call_not_retried`."""
    log.info("job %d (%s): project %s is disabled", row.id, row.capability, row.project_id)
    untouched = not (call_sent or row.retry_count or row.worker_deaths
                     or "subscription_tried" in row.request)
    error, meta = PROJECT_DISABLED, {"error_class": PROJECT_DISABLED}
    if row.capability == "speech":   # releases a prepared hold, keeps a sent one
        if await speech_jobs._stop_claim(row.id, row.started_at, PROJECT_DISABLED) and untouched:
            async with get_session() as s:
                receipt = await s.get(MediaDispatchRow, row.id)
            if receipt is None or receipt.phase == "prepared":
                await return_request(row.project_id)
        return
    if row.capability == "video" and VIVIX_FIELD in row.request:
        if not await release_unsent(row.id, row.project_id):
            error, meta, untouched = VIVIX_UNRESOLVED, None, False
    elif row.capability == "video":   # the dispatch receipt says what was sent
        if (await media_quarantine(row.id, row.started_at)
                or await media_wait(row.id, row.started_at, force=True)):
            return
    elif call_sent or row.worker_deaths:   # a worker that died mid-run had likely sent it
        error = (f"{SENT_CALL_NOT_RETRIED}: a provider call was already sent and may be "
                 "billed; no retry, the project is disabled")
        meta, untouched = {"error_class": SENT_CALL_NOT_RETRIED}, False
    ended = await _finish(row.id, status="error", error_message=error, result_meta=meta,
                          expect_started_at=row.started_at)
    if ended and untouched:
        await return_request(row.project_id)


async def _ended_after_send(row: DeepJobRow, walk: QueuedJob) -> bool:
    """Before a requeue: a call went out, failed, and the project is off by now. End the job
    here, since the next claim could no longer tell it from one that never sent anything."""
    if not walk.call_sent or await project_enabled(row.project_id):
        return False
    await _end_disabled(row, call_sent=True)
    return True


def routing_meta(req: dict[str, Any], skipped: list[str]) -> dict[str, Any] | None:
    """The subscription legs a job went through before the API walk answered it: each tried
    model with its outcome / error (`subscription_tried`) and why no further one took it.
    None when the job never was a subscription-first candidate."""
    last = req.get("subscription_tried")
    tried = req.get("subscription_tried_models")
    if not (last or tried or skipped):
        return None
    return {"subscription_tried": tried if isinstance(tried, list) else (
                [last.get("model")] if isinstance(last, dict) else []),
            "last_failure": last if isinstance(last, dict) else None,
            "skipped": "; ".join(skipped)[:600] or None}


_QUEUE_NO_RETRY_DEADLINE_MS = NO_RETRY_DEADLINE_MS


async def _job_queue_version(row: DeepJobRow, req: dict[str, Any]):
    """(queue version, error): the route queue the job runs on — `request.queue` for a
    `?queue=` job reads its queue FRESH here (no cache), so it runs the version active now.
    A queue that cannot be read now raises route_queues.QueueUnavailable (the caller requeues
    the job)."""
    name = req.get("queue")
    if not name:
        return await route_queues.for_capability(row.capability, pinned=bool(req.get("model"))), None
    if not get_settings().ROUTE_QUEUES_ENABLED:
        return None, "route queues are switched off (ROUTE_QUEUES_ENABLED)"
    queue = await route_queues.resolve(name, fresh=True)
    if queue is None:
        return None, f"unknown route queue {name!r}"
    queue = opencode_qa.for_request(queue, req)
    if not queue.steps:
        return queue, opencode_qa.QUICK_NO_ROUTE
    served = route_queues.for_job(queue, row.capability, req.get("messages") or [])
    return served, None if served.steps else f"route queue {name!r} has no model for {row.capability}"


def _wall_at(row: DeepJobRow) -> float:
    """When this claim must stop calling providers: one limit for all its API blocks and slot
    waits, well before `_STALE_RUNNING_S` lets another worker run the job a second time."""
    now = datetime.now(UTC).replace(tzinfo=None)
    age = (now - row.started_at).total_seconds() if row.started_at else 0.0
    return time.monotonic() + _CHAT_WALL_DEADLINE_S - max(age, 0.0)


async def _walk_on_queue(queue, trace: list[dict[str, Any]], *, wall_at: float | None = None,
                         deadline_at: float | None = None, **chat: Any):
    """run_chat under the queue's concurrency cap and ONE deadline: the clock starts before the
    slot wait, and the walk gets only what is left of it. An agent chain waits for a slot only as
    long as its steps still fit. No queue (or no cap) = plain run_chat."""
    if queue is None or queue.legacy:
        return await run_chat(queue=queue, trace=trace, **chat)
    if wall_at is None:
        wall_at = time.monotonic() + _CHAT_WALL_DEADLINE_S
    if deadline_at is None:
        deadline_at = time.monotonic() + queue.run_deadline_ms / 1000
    walk_s = (sum(s.timeout_ms for s in queue.steps if s.provider not in SUBSCRIPTION_PROVIDERS) / 1000
              if queue.is_agent else 0.0)
    # The lease outlives the wait by the steps and one more step started at the last moment.
    async with route_queues.queue_slot(queue, min(deadline_at - walk_s, wall_at), 2 * walk_s) as slot:
        if slot:
            if time.monotonic() < deadline_at:
                return await run_chat(queue=queue, trace=trace, deadline_at=deadline_at,
                                      wall_at=wall_at, **chat)
            trace.append({"provider": None, "model": None, "ms": 0, "outcome": "deadline"})
            return None
    trace.append({"provider": None, "model": None, "ms": 0, "outcome": "queue_busy"})
    return None


def _route_meta(queue, trace: list[dict[str, Any]], outcome: Any = None) -> dict[str, Any]:
    chosen = ({"provider": outcome.provider, "model": outcome.model,
               "key_label": outcome.key_label} if outcome is not None else None)
    uid = getattr(outcome, "request_id", None)
    if chosen is not None and uid:
        chosen["usage_id"] = uid   # the usage_log row of the answer: the console sums queue spend by it
    return route_queues.route_payload(queue, trace, chosen)


_HANDED_OFF = object()


def _interleaved(queue) -> bool:
    api_seen = False
    for step in queue.steps:
        if step.provider not in SUBSCRIPTION_PROVIDERS:
            api_seen = True
        elif api_seen:
            return True
    return False


async def _walk_ordered(row, queue, req, trace, skipped, deadline_at, **chat):
    """Walk each API block in place. A subscription persists the next index in its fallback."""
    project = chat["project"]
    pos = req.get("_queue_next", 0)
    failure = None
    while pos < len(queue.steps):
        if time.monotonic() >= deadline_at:
            break
        if await chat["should_stop"]():
            return CANCELLED
        step = queue.steps[pos]
        pos += 1
        if step.provider not in SUBSCRIPTION_PROVIDERS:
            start = pos - 1
            while pos < len(queue.steps) and queue.steps[pos].provider not in SUBSCRIPTION_PROVIDERS:
                pos += 1
            block = replace(queue, steps=queue.steps[start:pos])
            outcome = await _walk_on_queue(block, trace, deadline_at=deadline_at, **chat)
            if outcome is CONTENT_FAILED or isinstance(outcome, RequestRejected):
                failure = outcome
            elif outcome is not None or (trace and trace[-1].get("outcome") == "queue_busy"):
                return outcome
            continue
        proofs = await subscription_chain.queue_model_proofs(project, [step])
        models, budgets = subscription_chain.queue_subscription_routes(
            project, [step], subscription_chain.tried_models(req) or frozenset(), proofs)
        if (models and subscription_primary.wants_subscription(row.project_id, row.capability, req, models)
                and await subscription_primary.hand_off(
                    row, project, {**req, "_queue_next": pos, "_queue_version": queue.version},
                    skipped, models=models, budgets=budgets, proofs=proofs,
                    queue_deadline_s=queue.run_deadline_ms / 1000, full_step=queue.is_agent,
                    route=_route_meta(queue, trace))):
            return _HANDED_OFF
        trace.append({"provider": step.provider, "model": step.model, "ms": 0, "outcome": "skipped:subscription"})
    return failure


async def _finish_unserved(row: DeepJobRow, project: ProjectRow, req: dict[str, Any],
                           queue: QueueVersion | None, reason: str, meta: dict[str, Any]) -> None:
    """End a job nobody answered. Spent subscription quotas are named with their reset."""
    if spent := await queue_quota.spent_quota(project, row.capability, req, queue):
        reason, meta = spent.message(reason), {**meta, **spent.meta}
    await _finish(row.id, status="error", error_message=reason, result_meta=meta,
                  expect_started_at=row.started_at)


async def _retry_unserved(row: DeepJobRow, project: ProjectRow, req: dict[str, Any],
                          queue: QueueVersion | None, reason: str) -> None:
    """Requeue a job nobody could take now. The last attempt names spent quotas like `_finish_unserved`."""
    if row.retry_count >= _MAX_RETRIES and (
            spent := await queue_quota.spent_quota(project, row.capability, req, queue)):
        await _requeue_or_fail(row.id, row.retry_count, spent.message(reason),
                               expect_started_at=row.started_at, result_meta=spent.meta)
        return
    await _requeue_or_fail(row.id, row.retry_count, reason, expect_started_at=row.started_at)


async def _run_subscription_only(row: DeepJobRow, project: ProjectRow, req: dict[str, Any],
                                 queue: QueueVersion | None, trace: list[dict[str, Any]]) -> None:
    """Hand a `key_tier: "subscription"` job to an allowed subscription, wait for one, or end it.
    Every claim comes here (first run, retry, reclaim, return of a failed subscription), and no
    branch reaches an API key. `queue` is the version active now; None = the project's lane list."""
    models, budgets, proofs = await subscription_only.routes(project, row.capability, req, queue)
    skipped: list[str] = []
    route = _route_meta(queue, trace) if queue is not None else None
    if (subscription_primary.wants_subscription(row.project_id, row.capability, req, models)
            and await subscription_primary.hand_off(
                row, project, req, skipped, models=models, budgets=budgets, proofs=proofs,
                queue_deadline_s=queue.run_deadline_ms / 1000 if queue is not None else None,
                full_step=queue is not None and queue.is_agent,
                route=route)):
        return
    tried = subscription_chain.tried_models(req)
    left = [] if tried is None else [m for m in models if m not in tried]
    if left and (queue is None or queue.deadline_ms > _QUEUE_NO_RETRY_DEADLINE_MS):
        await _retry_unserved(
            row, project, req, queue,
            f"{subscription_only.UNAVAILABLE}: no subscription can take the job now "
            f"({'; '.join(skipped)[:300]})")
        return
    reason = "; ".join(skipped)[:300] or (
        "every allowed model was tried" if models else "no allowed subscription step")
    await _finish_unserved(row, project, req, queue, f"{subscription_only.UNAVAILABLE}: {reason}",
                           {"error_class": subscription_only.UNAVAILABLE,
                            **({"route": route} if route else {})})


async def _execute(row: DeepJobRow) -> None:  # pragma: no cover
    """Run one claimed job to a terminal state (done) or re-queue/fail it.
    Reached only from a real claimed row → Postgres-only via drain_once tests
    (skipif ON_SQLITE); the paid-only escalation branch is also driven directly
    on SQLite (test_execute_final_attempt_escalates_to_paid_only)."""
    async with get_session() as s:
        project = await s.get(ProjectRow, row.project_id)
    if is_disabled(project):
        await _end_disabled(row)
        return
    if row.capability == "speech":
        with request_scope(job_request_id(row.id)):
            try:
                await speech_jobs._execute_queued_speech(row)
            except Exception:  # never expose the provider's text or retry this paid lane
                log.warning("speech job %d did not return a durable result", row.id)
                if await project_enabled(row.project_id):
                    await speech_jobs._stop_claim(row.id, row.started_at)
                else:          # switched off before the send fence, or after it
                    await _end_disabled(row)
        return
    req = row.request
    tag = log_tag(row.trace_id, row.labels)
    if row.capability == "video" and VIVIX_FIELD in req:
        try:
            await execute_vivix(row, project)
        except ProjectDisabled:
            await _end_disabled(row)
        return
    dispatch = None
    recovering_media = False
    if row.capability == "video":
        dispatch = MediaDispatch(row.id, row.project_id, row.started_at)
        if await media_quarantine(row.id, row.started_at):
            return
        try:
            media = await dispatch.load()
        except MediaUnknown:
            if await project_enabled(row.project_id):
                raise
            await _end_disabled(row)
            return
        recovering_media = media["phase"] != "prepared"
    if row.cancel_requested and not recovering_media:   # no provider call before dispatch
        log.info("job %d (%s) cancelled before running%s", row.id, row.capability, tag)
        await _finish(row.id, status="cancelled", expect_started_at=row.started_at)
        return
    log.info("job %d running: project=%s %s attempt=%d%s", row.id, row.project_id, row.capability,
             row.retry_count + 1, tag)
    # Final attempt before give-up walks the paid tail only: free-pool storms
    # outlast the 8-retry window, so the last shot must not waste itself on a
    # cooling free pool (2026-07-16: 148 jobs/h died "no provider available"
    # while the paid deepseek tail was healthy the whole time). Only when the
    # capability's chain actually reaches a paid provider with a wired model —
    # else (e.g. chat:deep is nvidia-only) demanding a paid key is a guaranteed
    # no-op, so the final retry stays a normal walk instead.
    # Subscription-first projects (services/subscription_primary.py): the job goes to the
    # subscription before any API key; it comes back here only if the subscription failed.
    skipped: list[str] = []
    queue, queue_error = None, None
    if row.capability not in ("transcription", "video", "image"):
        try:
            queue, queue_error = await _job_queue_version(row, req)
        except route_queues.QueueUnavailable as e:
            await _requeue_or_fail(row.id, row.retry_count, str(e),
                                   expect_started_at=row.started_at)
            return
    nightly = req.get("queue") == NIGHTLY.name
    if nightly and (queue != NIGHTLY or row.project_id != NIGHTLY.owner_project_id
                    or row.capability != NIGHTLY.capability or req.get("model") or req.get("key_tier")
                    or req.get("tools") or req.get("workflow") != "office.nightly"):
        queue_error = "agent.office.nightly: invalid route"
    video = req.get("queue") == VIDEO_QUEUE
    if video and not queue_error and (
            row.capability != "vision" or queue is None or queue.owner_project_id != row.project_id
            or req.get("key_tier") == "paid" or req.get("model") or req.get("tools")
            or subscription_chain.video_problem(project)):
        queue_error = "video.recognize: access denied"
    only = subscription_chain.subscription_only(req)
    # API steps are never walked for a subscription-only job, so their position does not matter
    ordered = bool(queue and not queue.legacy and _interleaved(queue)) and not only
    queue_changed = "_queue_next" in req and (not ordered or req.get("_queue_version") != queue.version)
    if queue_changed:
        queue_error = "route queue changed during subscription"
    previous = (row.result_meta or {}).get("route")
    if queue_error:
        log.warning("job %d: %s%s", row.id, queue_error, tag)
        receipt = previous if queue_changed else None
        if not queue_changed and queue and queue.skipped_steps:
            receipt = _route_meta(queue, [])
        meta = {"route": receipt} if receipt is not None else None
        await _finish(row.id, status="error", error_message=queue_error,
                      result_meta=meta, expect_started_at=row.started_at)
        return
    custom_queue = queue is not None and not queue.legacy
    trace: list[dict[str, Any]] = []
    if (queue is not None and previous and previous.get("queue") == queue.name
            and previous.get("version") == queue.version and req.get("subscription_tried")):
        trace.extend(previous.get("steps") or [])
    deadline_at = paid_until = None
    subscription_deadline_s = None
    # Capability jobs use the project's subscription-first list; a route queue its own leading
    # subscription steps (codex-sub, claude-sub), each with the step's time budget. A failed or
    # exhausted subscription returns the job here and the queue's API steps answer.
    if row.capability not in ("transcription", "video", "image"):
        sub_steps = [st for st in queue.steps if st.provider in SUBSCRIPTION_PROVIDERS] if custom_queue else None
        if ordered:
            sub_steps = []  # Resolve only the subscription step we reach, after its preceding API block.
        proofs = await subscription_chain.queue_model_proofs(project, sub_steps) if sub_steps else {}
        models, budgets = (None, None) if sub_steps is None else subscription_chain.queue_subscription_routes(
            project, sub_steps, subscription_chain.tried_models(req) or frozenset(), proofs)
        if models or ordered:
            # A subscription hand-off can give the same job back to this worker.
            # Count from creation so waiting and earlier legs cannot reset the clock.
            subscription_deadline_s = queue.run_deadline_ms / 1000
            age = (datetime.now(UTC).replace(tzinfo=None) - row.created_at).total_seconds()
            deadline_at = time.monotonic() + subscription_deadline_s - max(age, 0)
            paid_until = deadline_at - queue.paid_grace_ms / 1000    # of the whole chain, not of one block
            if time.monotonic() >= deadline_at:
                await _finish_unserved(
                    row, project, req, queue, f"route queue {queue.name}: deadline elapsed",
                    {"route": _route_meta(queue, trace),
                     **({"error_class": subscription_only.UNAVAILABLE} if only else {})})
                return
        if ((not custom_queue or models) and not only
                and subscription_primary.wants_subscription(row.project_id, row.capability, req, models)
                and await subscription_primary.hand_off(row, project, req, skipped, models=models,
                                                        budgets=budgets, proofs=proofs,
                                                        queue_deadline_s=subscription_deadline_s,
                                                        full_step=custom_queue and queue.is_agent,
                                                        route=_route_meta(queue, trace) if queue is not None else None)):
            return
    if only:
        await _run_subscription_only(row, project, req, queue if custom_queue else None, trace)
        return
    if nightly:
        # Terminal on every refusal, even on the final retry and after both CLIs fail.
        await _finish(row.id, status="error", error_message="agent.office.nightly: subscriptions unavailable",
                      result_meta={"route": _route_meta(queue, trace)}, expect_started_at=row.started_at)
        return
    if video:
        # A skipped handoff normally falls through to the API. Here the default
        # is terminal, including a stale claim, unknown failures and policy changes.
        tried = req.get("subscription_tried") or {}
        permitted = (tried.get("model") == VIDEO_MODEL and subscription_primary.video_fallback(
            tried.get("outcome"), tried.get("error")))
        if not permitted and skipped not in (["quota_exhausted"], [f"{VIDEO_MODEL}: lane share full"]):
            await _finish(row.id, status="error", error_message="video.recognize: subscription refused",
                          result_meta={"route": _route_meta(queue, trace)},
                          expect_started_at=row.started_at)
            return
        if not permitted:
            trace.append({"provider": "codex-sub", "model": VIDEO_MODEL, "ms": 0,
                          "outcome": "quota" if skipped == ["quota_exhausted"] else "unavailable"})
    no_paid = req.get("no_paid") is True
    key_tier = "free" if video or no_paid else normalize_key_tier(req.get("key_tier"))
    # key_tier "paid" is paid-only from the first attempt (run_chat), "free" never escalates.
    paid_only = (not custom_queue and key_tier == "auto" and row.retry_count >= _MAX_RETRIES - 1
                 and has_paid_tail(row.capability))
    if paid_only:
        log.info("final retry — paid tail only, job %d%s", row.id, tag)
    try:
        # One request id for every dispatcher retry of this job (job-<id>), so the
        # whole fallback + retry trail groups under the id the client was given.
        with request_scope(job_request_id(row.id)), queued_job() as walk:
            if row.capability == "transcription":
                outcome = await _run_transcription_job(
                    project, req, last_attempt=row.retry_count >= _MAX_RETRIES)
            elif row.capability == "video":
                outcome = await _run_video_job(project, req, dispatch)
            elif row.capability == "image":
                outcome = await _run_image_job(project, req)
            else:
                chat = {
                    "project": project, "capability": row.capability,
                    "messages": req["messages"], "model": req.get("model"),
                    "max_tokens": req["max_tokens"], "temperature": req["temperature"],
                    "response_format": req.get("response_format"),
                    "workflow": req.get("workflow"),
                    "paid_only": paid_only,
                    "tools": req.get("tools"), "tool_choice": req.get("tool_choice"),
                    "should_stop": lambda: cancel_flag(row.id),
                    "key_tier": key_tier,
                    **({"wall_at": _wall_at(row)} if custom_queue else {}),
                    **({"no_paid": True} if no_paid else {}),
                    **({"paid_until": paid_until} if paid_until is not None else {}),
                }
                if ordered:
                    outcome = await _walk_ordered(row, queue, req, trace, skipped, deadline_at, **chat)
                    if outcome is _HANDED_OFF:
                        return
                else:
                    outcome = await _walk_on_queue(queue, trace, deadline_at=deadline_at, **chat)
    except ProjectDisabled:
        await _end_disabled(row, call_sent=walk.call_sent)
        return
    except MediaUnknown as e:
        if not await project_enabled(row.project_id):
            await _end_disabled(row)     # the receipt decides: unsent ends, sent waits
            return
        if not await media_quarantine(row.id, row.started_at):
            await _requeue_or_fail(row.id, row.retry_count, str(e),
                                   expect_started_at=row.started_at, max_retries=VIDEO_MAX_RETRIES)
        return
    except ImagePaidTimeout as e:
        log.warning("job %d (%s) paid call timed out, outcome unknown, hold %s kept: %s%s",
                    row.id, row.capability, e.reservation_id, e, tag)
        # A shutdown waits for this write: the released claim must not be run again.
        write = asyncio.ensure_future(end_unknown_image(row.id, row.started_at, e))
        try:
            await asyncio.shield(write)
        except asyncio.CancelledError:
            await write
            raise
        return
    except UnknownModel as e:
        # The pin is not in the catalog (queued before a registry change): no retry
        # can fix it — fail the job with the suggestions instead of burning 8 runs.
        log.warning("job %d (%s) pinned an unknown model: %s%s", row.id, row.capability, e, tag)
        await _finish(row.id, status="error", error_message=str(e),
                      expect_started_at=row.started_at)
        return
    except Exception as e:  # noqa: BLE001 — a job must always reach a terminal/requeued state
        log.warning("job %d (%s) errored: %s%s", row.id, row.capability, e, tag)
        if isinstance(e, _DETERMINISTIC_ERRORS):
            await _finish(row.id, status="error",
                           error_message=f"invalid job ({type(e).__name__}): {e}",
                           expect_started_at=row.started_at)
            return
        if await _ended_after_send(row, walk):
            return
        await _requeue_or_fail(
            row.id, row.retry_count, f"run failed: {e}", expect_started_at=row.started_at,
            max_retries=_max_retries_for(row.capability))
        return
    if outcome is CANCELLED:
        await _finish(row.id, status="cancelled", expect_started_at=row.started_at)
        return
    if isinstance(outcome, _BudgetExhausted):
        # A project/global daily or monthly cap is spent — more retries can't create budget,
        # so give up immediately with an honest message (not "no provider
        # available"). Alert the owner once per day so a silently-capped project
        # is visible, not just invisibly stalled until 00:00 UTC.
        no_paid = free_only(project, outcome.window)
        await _finish(row.id, status="error",
                       error_message=cap_message(outcome.window, free_only=no_paid),
                       result_meta={"error_class": "budget_exhausted",
                                    **({"route": _route_meta(queue, trace)} if custom_queue else {})},
                       expect_started_at=row.started_at)
        await alert(f"budget:{row.project_id}",
                    f"project <b>{project.name}</b>: paid models are not allowed "
                    f"({outcome.window} cap is $0) and no free model answered — job failed"
                    if no_paid else
                    f"project <b>{project.name}</b> hit its {outcome.window} budget cap — "
                    + ("jobs paused until 00:00 UTC" if outcome.window == "daily"
                       else "jobs paused until the 1st of next month, 00:00 UTC"),
                    throttle_min=24 * 60)
        return
    if isinstance(outcome, RequestRejected):
        # The provider refused the request itself (schema / payload): no retry can
        # change that, so the job fails now with the provider's own words.
        log.warning("job %d (%s) rejected by %s: %s%s", row.id, row.capability,
                    outcome.provider, outcome.message, tag)
        await _finish(row.id, status="error",
                      error_message=f"provider {outcome.provider} rejected the request "
                                    f"(HTTP 400): {outcome.message}",
                      result_meta={"route": _route_meta(queue, trace)} if custom_queue else None,
                      expect_started_at=row.started_at)
        return
    if (outcome is None or outcome is CONTENT_FAILED) and await _ended_after_send(row, walk):
        return
    if outcome is CONTENT_FAILED:
        await _requeue_or_fail(
            row.id, row.retry_count,
            "all providers returned empty/invalid JSON for this prompt",
            expect_started_at=row.started_at, max_retries=_MAX_CONTENT_RETRIES)
        return
    if outcome is None and custom_queue and (
            ordered or video or queue.deadline_ms <= _QUEUE_NO_RETRY_DEADLINE_MS
            or (paid_until is not None and time.monotonic() >= paid_until)):
        await _finish_unserved(
            row, project, req, queue,
            f"route queue {queue.name}: no step answered within {queue.run_deadline_ms} ms",
            {"route": _route_meta(queue, trace)})
        return
    if outcome is None:
        # No provider available right now — retry as capacity frees up.
        await _retry_unserved(row, project, req, queue if custom_queue else None,
                              f"no provider available for {row.capability}"
                              + (f" with a {key_tier} key (key_tier={key_tier})"
                                 if key_tier != "auto" else ""))
        return
    await _finish_answered(row, req, outcome, skipped, queue, trace)


async def _finish_answered(row: DeepJobRow, req: dict[str, Any], outcome: Any, skipped: list[str],
                           queue: QueueVersion | None, trace: list[dict[str, Any]]) -> None:
    # getattr-with-default: a TranscribeOutcome carries no token/cache counters
    # (there is nothing to count for audio), so the shared shape stays uniform
    # for pollers instead of the transcription branch needing its own writer.
    await _finish(
        row.id, status="done", result_text=outcome.text,
        result_meta={
            "provider": outcome.provider, "model": outcome.model,
            # The exact model that answered, when it is more than the routing
            # name says (providers/model_identity.py). Clients read it as
            # `model_served`; None keeps the old shape for everything else.
            "model_served": getattr(outcome, "model_served", None),
            "tokens_in": getattr(outcome, "tokens_in", 0),
            "tokens_out": getattr(outcome, "tokens_out", 0),
            "cost_usd": outcome.cost_usd, "latency_ms": outcome.latency_ms,
            "key_label": outcome.key_label, "request_id": outcome.request_id,
            "cache_read_tokens": getattr(outcome, "cache_read_tokens", 0),
            "cache_write_tokens": getattr(outcome, "cache_write_tokens", 0),
            "tool_calls": getattr(outcome, "tool_calls", None),
            "finish_reason": getattr(outcome, "finish_reason", None),
            "refusal": getattr(outcome, "refusal", None),
            # Video only: what `result_text` (base64) decodes to, and its length.
            "mime_type": getattr(outcome, "mime_type", None),
            "video_s": getattr(outcome, "video_s", None),
            "key_tier": getattr(outcome, "key_tier", None),
            # Why the API answered a subscription-first job (None for every other job).
            "routing": routing_meta(req, skipped),
            "route": (video_route_meta(req.get(VIDEO_ROUTE_FIELD), outcome)
                      if row.capability == "video"
                      else _route_meta(queue, trace, outcome)
                      if row.capability not in ("transcription", "image") else None),
        },
        expect_started_at=row.started_at,
    )


async def _execute_early(row: DeepJobRow) -> None:
    """One extra walk of a chat job in backoff, over free API keys only (services/early_retry.py).
    Anything but an answer or a cancel puts the job back on its regular schedule: the verdicts of a
    free-only walk (budget, content, rejection) say nothing about the paid steps still ahead."""
    async with get_session() as s:
        project = await s.get(ProjectRow, row.project_id)
    if is_disabled(project):
        await _end_disabled(row)
        return
    req = row.request
    trace: list[dict[str, Any]] = []
    outcome: Any = None
    queue: QueueVersion | None = None
    log.info("job %d running early: a free key came back%s", row.id, log_tag(row.trace_id, row.labels))
    with request_scope(job_request_id(row.id)), queued_job() as walk:
        try:
            queue, error = await _job_queue_version(row, req)
            if error is None:
                if queue is not None and not queue.legacy:
                    queue = replace(queue, steps=tuple(
                        st for st in queue.steps if st.provider not in SUBSCRIPTION_PROVIDERS))
                outcome = await _walk_on_queue(
                    queue, trace, wall_at=_wall_at(row), project=project, capability=row.capability, messages=req["messages"],
                    model=req.get("model"), max_tokens=req["max_tokens"], temperature=req["temperature"],
                    response_format=req.get("response_format"), workflow=req.get("workflow"),
                    tools=req.get("tools"), tool_choice=req.get("tool_choice"),
                    should_stop=lambda: cancel_flag(row.id), paid_only=False, key_tier="free", no_paid=True)
        except ProjectDisabled:
            await _end_disabled(row, call_sent=walk.call_sent)
            return
        except Exception as e:  # noqa: BLE001 — the regular attempt decides what an error means
            log.warning("job %d early attempt failed: %s", row.id, e)
    if outcome is CANCELLED:
        await _finish(row.id, status="cancelled", expect_started_at=row.started_at)
    elif isinstance(outcome, ChatOutcome):
        await _finish_answered(row, req, outcome, [], queue, trace)
    elif not await _ended_after_send(row, walk):
        await _requeue_or_fail(row.id, row.retry_count, "early attempt: no free key answered",
                               expect_started_at=row.started_at)


async def _run_claimed(row: DeepJobRow) -> None:
    if early_retry.due(row.id) is None:
        await _execute(row)
        return
    try:
        await _execute_early(row)
    except Exception:
        early_retry.finished(row.id)
        raise
    early_retry.finished(row.id)    # not on a cancel: _release_claim still needs the schedule


async def _execute_guarded(row: DeepJobRow) -> None:  # pragma: no cover
    """_execute, but a failure of its own bookkeeping (_finish/_requeue during a
    DB blip) is logged here instead of escaping as an unretrieved task
    exception. The row stays `running` and _requeue_stale_running reclaims it -
    the same recovery as a dead worker, so nothing is lost."""
    _CLAIMED[row.id] = row.started_at
    _PAID_CALLS[row.id] = mark = PaidCall()
    paid_call.set(mark)    # this task's context only: one task per claimed job
    try:
        await _run_claimed(row)
    except asyncio.CancelledError:
        # Keep the _CLAIMED entry: shutdown returns this job to the queue. A paid
        # call that succeeded but whose _finish did not commit is re-run (the outcome
        # lives only in this cancelled task); _PAID_CALLS bounds how often.
        raise
    except Exception:  # noqa: BLE001
        log.exception("job %d: could not record its outcome - left for stale-running "
                      "reclaim", row.id)
    _CLAIMED.pop(row.id, None)
    _PAID_CALLS.pop(row.id, None)


async def purge_finished_jobs() -> int:  # pragma: no cover — Postgres-only DELETE, covered by test_job_queue.py's Postgres test
    """Delete terminal jobs older than the retention window. Returns how many
    went. Batched (see _JOB_RETENTION_BATCH) so a large first sweep can't hold
    a long lock; the next tick continues where this one stopped.

    Only `done`/`error`/`cancelled` rows are eligible — never `pending`/`running`, so an
    in-flight job (or one waiting on backoff) is untouchable regardless of age.
    Idempotent and safe to run on every tick."""
    async with get_session() as s:
        deleted = (await s.execute(
            text(
                "DELETE FROM deep_jobs WHERE id IN ("
                "  SELECT id FROM deep_jobs "
                "  WHERE status IN ('done', 'error', 'cancelled') "
                "    AND (capability <> 'speech' OR created_at < now() - interval '25 hours') "
                "    AND (capability = 'speech' OR NOT EXISTS (SELECT 1 FROM media_dispatch m "
                "      WHERE m.job_id=deep_jobs.id AND m.phase IN ('submitting','submitted','unknown'))) "
                "    AND completed_at IS NOT NULL "
                "    AND completed_at < now() - make_interval(days => :days) "
                "  LIMIT :batch"
                ")"
            ),
            {"days": JOB_RETENTION_DAYS, "batch": _JOB_RETENTION_BATCH},
        )).rowcount or 0
    if deleted:
        log.info("job retention: deleted %d finished jobs older than %dd",
                 deleted, JOB_RETENTION_DAYS)
    return deleted


async def purge_old_logs() -> dict[str, int]:  # pragma: no cover — Postgres-only DELETE (make_interval), integration job
    """Retention for usage_log and audit_log — the deep_jobs sweep's twin.
    Three windows: usage rows past _USAGE_RETENTION_DAYS, audit `cap_block`
    rows past _AUDIT_CAPBLOCK_RETENTION_DAYS, every other audit row past
    _AUDIT_RETENTION_DAYS. Batched like purge_finished_jobs; idempotent."""
    sweeps = (
        ("usage_log",
         "DELETE FROM usage_log WHERE id IN (SELECT id FROM usage_log "
         " WHERE created_at < now() - make_interval(days => :days) LIMIT :batch)",
         _USAGE_RETENTION_DAYS),
        ("audit_log:cap_block",
         "DELETE FROM audit_log WHERE id IN (SELECT id FROM audit_log "
         " WHERE action = 'cap_block' "
         "   AND created_at < now() - make_interval(days => :days) LIMIT :batch)",
         _AUDIT_CAPBLOCK_RETENTION_DAYS),
        ("audit_log",
         "DELETE FROM audit_log WHERE id IN (SELECT id FROM audit_log "
         " WHERE created_at < now() - make_interval(days => :days) LIMIT :batch)",
         _AUDIT_RETENTION_DAYS),
    )
    deleted: dict[str, int] = {}
    async with get_session() as s:
        for name, sql, days in sweeps:
            n = (await s.execute(
                text(sql), {"days": days, "batch": _JOB_RETENTION_BATCH},
            )).rowcount or 0
            if n:
                deleted[name] = n
    if deleted:
        log.info("log retention: %s", deleted)
    return deleted


async def drain_once(limit: int = _MAX_CONCURRENCY) -> int:  # pragma: no cover
    """One dispatch pass: re-queue stale, claim up to `limit`, run them all to
    completion. Returns how many were claimed. Used directly by tests (awaits
    every job, deterministic) and by the forever loop. Postgres-only (its claim
    uses SKIP LOCKED) — exercised by test_job_queue.py's Postgres tests and the
    async submit→drain→poll integration tests (all skipif ON_SQLITE)."""
    await _requeue_stale_running()
    await _sweep_subscription_first()
    await _sweep_quota_failover()
    await _sweep_disabled_agent_runs()
    # The early job starts before the claim: a failed claim must not leave it running with no executor.
    tasks = [asyncio.create_task(_run_claimed(r)) for r in await _claim_early()]
    try:
        tasks += [asyncio.create_task(_run_claimed(r)) for r in await _claim_batch(limit - len(tasks))]
    finally:
        await asyncio.gather(*tasks, return_exceptions=True)
    return len(tasks)


def _listen_dsn(database_url: str) -> str:
    """SQLAlchemy URL → plain asyncpg DSN: strip the '+asyncpg' driver suffix
    ('postgresql+asyncpg://…' → 'postgresql://…') — asyncpg.connect doesn't
    understand SQLAlchemy driver qualifiers."""
    scheme, sep, rest = database_url.partition("://")
    return f"{scheme.partition('+')[0]}{sep}{rest}"


async def _dialect_name() -> str:
    async with get_session() as s:
        return s.bind.dialect.name


async def _wait_stop_or_wake(stop: asyncio.Event, wake: asyncio.Event,
                             timeout: float) -> None:
    """Sleep until shutdown, a NOTIFY wake-up, or the poll-fallback timeout —
    whichever comes first."""
    waiters = [asyncio.create_task(stop.wait()), asyncio.create_task(wake.wait())]
    try:
        await asyncio.wait(waiters, timeout=timeout,
                           return_when=asyncio.FIRST_COMPLETED)
    finally:
        for w in waiters:
            w.cancel()
        await asyncio.gather(*waiters, return_exceptions=True)


async def _listen_for_jobs(wake: asyncio.Event, stop: asyncio.Event) -> None:  # pragma: no cover — needs a live Postgres
    """Dedicated LISTEN connection that sets `wake` on every submit_job NOTIFY.

    Raw asyncpg (not the SQLAlchemy engine): add_listener needs a connection
    held open outside the pool, which `engine.raw_connection()` can't provide
    cleanly. Reconnects with backoff on loss; while it's down the dispatcher's
    timed poll keeps draining (fail-open), so a dead listener only costs
    latency, never jobs."""
    # direct_database_url: LISTEN must bypass PgBouncer (transaction pooling
    # detaches the server backend between transactions, dropping the
    # subscription silently — the poll fallback would mask it as latency).
    dsn = _listen_dsn(get_settings().direct_database_url)
    backoff = 1.0
    while not stop.is_set():
        try:
            conn = await asyncpg.connect(dsn)
            try:
                await conn.add_listener(JOBS_CHANNEL, lambda *_: wake.set())
                backoff = 1.0
                # A dropped connection goes silent (no error surfaces here),
                # so is_closed() is re-checked on a slow cadence.
                while not stop.is_set() and not conn.is_closed():
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(stop.wait(),
                                               timeout=_LISTEN_RECONNECT_MAX_S)
            finally:
                with contextlib.suppress(Exception):
                    await conn.close()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — the listener must outlive any connection error
            log.warning("job NOTIFY listener down (%s) — poll fallback active, "
                        "reconnect in %.0fs", e, backoff)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=backoff)
            backoff = min(backoff * 2, _LISTEN_RECONNECT_MAX_S)


async def dispatcher_loop(stop: asyncio.Event) -> None:  # pragma: no cover — loop harness
    """Run the dispatch loop; on the way out (stop, or cancellation) give the
    in-flight jobs a short grace, cancel the rest and requeue what is unfinished."""
    inflight: set[asyncio.Task[Any]] = set()
    try:
        await _dispatch(stop, inflight)
    finally:
        # main.py bounds this with wait_for, which CANCELS us on timeout. The
        # release runs as its own shielded task and is awaited to the end even
        # then, so a timeout can never abort it half-way.
        work = asyncio.ensure_future(_shutdown_inflight(inflight))
        try:
            await asyncio.shield(work)
        except asyncio.CancelledError:
            await work
            raise
        log.info("job dispatcher stopped")


async def _shutdown_inflight(inflight: set[asyncio.Task[Any]],
                             grace_s: float | None = None) -> None:
    """Wait up to the grace for in-flight jobs, cancel stragglers, then return
    every job this process still holds to `pending`."""
    if inflight:
        _, pending = await asyncio.wait(
            inflight, timeout=_SHUTDOWN_GRACE_S if grace_s is None else grace_s)
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    await release_claimed_jobs()


async def _run_sweep(name: str, sweep: Callable[[], Awaitable[object]],
                     failures: _TickFailures) -> float:
    """Run one maintenance sweep on its own: a failure never stops claiming or
    another sweep. Returns 0.0, or the backoff before this sweep is worth retrying."""
    try:
        await sweep()
    except Exception as e:  # noqa: BLE001 - a bad sweep must not kill the loop
        wait, full = failures.failed()
        if full:
            log.exception("%s sweep failed (%d in a row): %s", name, failures.consecutive, e)
        else:
            log.warning("%s sweep failed (%d in a row): %s", name, failures.consecutive, e)
        return wait
    failures.ok()
    return 0.0


async def _dispatch(stop: asyncio.Event,
                    inflight: set[asyncio.Task[Any]]) -> None:  # pragma: no cover — loop harness
    """Forever: keep up to `_MAX_CONCURRENCY` jobs in flight, filling free slots
    each tick. Runs one instance per web worker (lifespan). Never lets one slow
    job (nemotron minutes) block claiming others — each runs as its own task.

    Hybrid wake-up (2026-07-12): on Postgres a LISTEN connection sets `wake`
    the instant submit_job NOTIFYs, killing the old up-to-1s claim-latency
    floor; the timed wait stays as a fallback (`_IDLE_POLL_INTERVAL_S`) so a
    missed NOTIFY can never stall jobs. On SQLite (tests) no listener starts
    and the loop degrades to the plain `_POLL_INTERVAL_S` poll, as before."""
    wake = asyncio.Event()

    def start(row: DeepJobRow) -> None:
        t = asyncio.create_task(_execute_guarded(row))
        inflight.add(t)
        t.add_done_callback(inflight.discard)
        # A finished job frees a slot: wake the loop now instead
        # of waiting for the next NOTIFY / idle poll.
        t.add_done_callback(lambda _t: wake.set())

    listener: asyncio.Task[None] | None = None
    # Retention runs on a slow counter rather than every tick: it is pure
    # housekeeping and the tick fires up to once a second. Both workers running
    # it is harmless — the DELETE is idempotent and batched.
    ticks_until_purge = 0
    last_requeue = float("-inf")   # first tick (startup) always sweeps
    last_sub_sweep = float("-inf")
    if await _dialect_name() == "postgresql":
        listener = asyncio.create_task(_listen_for_jobs(wake, stop))
    idle_timeout = _IDLE_POLL_INTERVAL_S if listener is not None else _POLL_INTERVAL_S
    log.info("job dispatcher started (concurrency=%d, idle poll=%.1fs, notify=%s)",
             _MAX_CONCURRENCY, idle_timeout, listener is not None)
    failures = _TickFailures()
    requeue_failures, purge_failures = _TickFailures(), _TickFailures()
    while not stop.is_set():
        # Clear BEFORE claiming: a NOTIFY landing mid-pass re-sets it, so the
        # wait below returns immediately instead of losing that wake-up.
        wake.clear()
        claimed = 0
        extra_wait = 0.0
        # Maintenance runs outside the claim's try: see _run_sweep.
        if time.monotonic() - last_requeue >= _REQUEUE_STALE_EVERY_S:
            wait = await _run_sweep("stale requeue", _requeue_stale_running, requeue_failures)
            # After a failure the next run is due in `wait`, not a full period.
            last_requeue = time.monotonic() - (_REQUEUE_STALE_EVERY_S - wait if wait else 0.0)
        if time.monotonic() - last_sub_sweep >= _SUBSCRIPTION_SWEEP_EVERY_S:
            await _sweep_subscription_first()   # never raises
            await _sweep_quota_failover()       # never raises
            await _sweep_disabled_agent_runs()  # never raises
            last_sub_sweep = time.monotonic()
        if listener is not None:          # Postgres-only (make_interval)
            ticks_until_purge -= 1
            if ticks_until_purge <= 0:
                ticks_until_purge = _PURGE_EVERY_TICKS
                for name, purge in (("job retention", purge_finished_jobs),
                                    ("speech audio", speech_jobs._purge_speech_audio),
                                    ("log retention", purge_old_logs)):
                    await _run_sweep(name, purge, purge_failures)
        try:
            free = _MAX_CONCURRENCY - len(inflight)
            if free > 0:
                # Started before the claim: a failed claim must not leave it without an executor.
                for row in await _claim_early():
                    claimed += 1
                    start(row)
                for row in await _claim_batch(free - claimed):
                    claimed += 1
                    start(row)
            failures.ok()
        except Exception as e:  # noqa: BLE001 — a bad tick must not kill the loop
            extra_wait, full = failures.failed()
            if full:
                log.exception("dispatcher tick failed (%d in a row): %s",
                              failures.consecutive, e)
            else:
                log.warning("dispatcher tick failed (%d in a row, backing off %.0fs): %s",
                            failures.consecutive, extra_wait, e)
        if listener is not None and claimed:
            continue  # queue still hot — keep draining without waiting
        await _wait_stop_or_wake(stop, wake, idle_timeout + extra_wait)
    if listener is not None:
        listener.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await listener
