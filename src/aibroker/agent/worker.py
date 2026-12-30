"""Dedicated agent worker lane: claims only `agent:*` rows, with its own per-capability
concurrency (default 1) that never shares slots with the LLM job dispatcher."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

from sqlalchemy import func, select, update

from aibroker.agent import events as ev
from aibroker.agent import quick_checks
from aibroker.agent.claude_executor import (
    claude_executor_open,
    fail_reserved_runs,
    is_claude_executor_worker,
)
from aibroker.agent.constants import AGENT_CAPABILITIES, SUBSCRIPTION_CAPABILITIES
from aibroker.agent.deploy_gate import deploy_waiting, executor_runs_among
from aibroker.agent.executor import ExecConfig, exec_config_from_settings, execute_run
from aibroker.agent.executor_profile import (
    claude_executor_project,
    executor_profile_config,
    uses_agent_git,
)
from aibroker.agent.git_client import confirm_push
from aibroker.agent.lock import expired_owner_leases, lock_pool_admission, owner_key
from aibroker.agent.login_gate import login_pending
from aibroker.agent.quota_wait import estimate_text
from aibroker.agent.real_cli import register_real_adapters
from aibroker.agent.run_workspace import confirm_lost_publish, holds_workspace
from aibroker.agent.runs import RunConflict, append_event
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AgentRunEventRow, AgentRunRow, DeepJobRow
from aibroker.services.deep_jobs import PRIORITY_INTERACTIVE

log = logging.getLogger(__name__)

STALE_GRACE_S = 300.0
# How long another worker leaves a run with an unknown push to the one that has the deploy keys.
LOST_PUBLISH_WAIT_S = 900.0
# Questions to the remote about a lost push, by run id: they can take a minute, the claim loop cannot.
_CONFIRMING: dict[int, asyncio.Task[None]] = {}
# Questions that got no answer at all (agent-git away). After this many sweeps the run fails without one.
CONFIRM_TRIES = 20
_UNANSWERED: dict[int, int] = {}
# Housekeeping (stale / overdue-waiting / unclaimed sweeps) deals in minutes-to-hours
# deadlines, so it runs on this cadence; only the claim runs on every tick.
HOUSEKEEPING_EVERY_S = 30.0


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


WORKER_MARKER = "/etc/aibroker-agent-worker"


REQUIRED_HOME = {"agent:claude": "CLAUDE_CONFIG_DIR", "agent:codex": "CODEX_HOME"}


def worker_capabilities() -> tuple[str, ...]:
    """The capabilities this worker claims (AGENT_WORKER_CAPABILITIES, known ones only)."""
    wanted = {c.strip() for c in get_settings().AGENT_WORKER_CAPABILITIES.split(",")}
    return tuple(c for c in AGENT_CAPABILITIES if c in wanted)


def worker_image_problem(env: Mapping[str, str] | None = None, marker: str = WORKER_MARKER,
                         capabilities: Iterable[str] = ("agent:claude",),
                         account_id: str | None = None) -> str | None:
    """The agent lane may only run inside the worker image (CLI + auth volume + minimal
    privileges); anywhere else it refuses to start. `account_id` (the worker's
    AGENT_ACCOUNT_ID) is checked only when given: a Claude worker must name its account, or it
    would claim runs of every login."""
    e = os.environ if env is None else env
    if account_id is not None and "agent:claude" in capabilities and not account_id.strip():
        return "AGENT_ACCOUNT_ID is not set (a Claude worker must name its account)"
    for cap in capabilities:
        home = REQUIRED_HOME.get(cap)
        if home and not e.get(home):
            return f"{home} is not set"
    if not Path(marker).exists():
        return f"{marker} is missing - not the agent-worker image"
    return None


def concurrency_for(capability: str) -> int:
    s = get_settings()
    n = s.AGENT_CONCURRENCY_CODEX if capability == "agent:codex" else s.AGENT_CONCURRENCY_CLAUDE
    return max(0, n)


def effective_interactive_reserve(reserve: int, concurrency: int) -> int:
    """Slots kept for priority-0 (interactive) runs: AGENT_INTERACTIVE_RESERVE, capped at
    concurrency - 1 so a lane never reserves itself out of batch work (concurrency 1 -> 0)."""
    return max(0, min(reserve, concurrency - 1))


def _memory_limit(limit: int, starting: int) -> int:
    """One fresh host sample. Only this tick's unstarted claims are absent from MemAvailable."""
    reading = quick_checks.read_capacity()
    if reading is None or not 0 <= time.monotonic() - reading.taken_at <= quick_checks.READING_MAX_AGE_S:
        return limit
    room = (reading.available_mb - quick_checks.MIN_FREE_MB) // quick_checks.RUN_MEMORY_MB
    return max(0, min(limit, int(room) - starting))


async def claim_agent_runs(capability: str, limit: int, *,
                           interactive_only: bool = False, starting: int = 0) -> list[int]:
    """Atomically move up to `limit` eligible pending runs of ONE capability to running,
    interactive (priority 0) before batch, oldest first within a priority.
    `interactive_only` skips batch runs (the reserved slots). Claims nothing while a re-login
    of this worker's login is writing credentials (login_gate.py), and no executor run while a
    deploy waits to replace the workers (deploy_gate.py)."""
    executor_only = capability == "agent:claude" and is_claude_executor_worker()
    if limit <= 0 or (executor_only and not claude_executor_open()) or await login_pending(capability):
        return []
    now = _now()
    stmt = select(DeepJobRow).where(
        DeepJobRow.capability == capability, DeepJobRow.status == "pending",
        (DeepJobRow.run_after.is_(None)) | (DeepJobRow.run_after < now))
    if interactive_only:
        stmt = stmt.where(DeepJobRow.priority == PRIORITY_INTERACTIVE)
    if account := get_settings().AGENT_ACCOUNT_ID.strip():
        # One worker = one subscription login: claim only that account's runs. An IN-subquery on
        # the agent_runs primary key (no join, so FOR UPDATE still locks only deep_jobs rows and
        # the ix_deep_jobs_claim_order scan narrows first).
        stmt = stmt.where(DeepJobRow.id.in_(
            select(AgentRunRow.run_id).where(AgentRunRow.account_id == account)))
    if executor_only:        # no ordinary run ever starts in the container that holds a project
        stmt = stmt.where(DeepJobRow.id.in_(select(AgentRunRow.run_id).where(
            AgentRunRow.executor_project_key == claude_executor_project())))
    if await deploy_waiting():
        stmt = stmt.where(DeepJobRow.id.in_(
            select(AgentRunRow.run_id).where(AgentRunRow.executor_project_key.is_(None))))
    async with get_session() as s:
        settings = get_settings()
        if pool := getattr(settings, "AGENT_POOL_SLOTS", 0):
            # One admission transaction across Claude, Codex and the API's OpenCode lanes.
            # READ COMMITTED: count in a separate statement after the previous claim commits.
            await lock_pool_admission(s)
            used = await s.scalar(select(func.count()).select_from(DeepJobRow).where(
                DeepJobRow.capability.in_(SUBSCRIPTION_CAPABILITIES), DeepJobRow.status == "running"))
            free = pool - used
            if free <= 0:
                return []
            batch_room = free - effective_interactive_reserve(settings.AGENT_INTERACTIVE_RESERVE, pool)
            if not interactive_only and batch_room <= 0:
                stmt = stmt.where(DeepJobRow.priority == PRIORITY_INTERACTIVE)
            limit = min(limit, free if interactive_only or batch_room <= 0 else batch_room)
        admitted = _memory_limit(limit, starting)
        rows = (await s.execute(
            stmt.order_by(DeepJobRow.priority, DeepJobRow.created_at).limit(limit).with_for_update(skip_locked=True)
        )).scalars().all()
        # Mark only due rows of this worker under the same locks used for claiming.
        # No event, retry increment, or change to the absolute job deadline.
        for r in rows[admitted:]:
            if (r.result_meta or {}).get("pending_reason") != "waiting_memory":
                r.result_meta = {**(r.result_meta or {}), "pending_reason": "waiting_memory"}
        rows = rows[:admitted]
        for r in rows:
            if (r.result_meta or {}).get("pending_reason") == "waiting_memory":
                r.result_meta = {k: v for k, v in r.result_meta.items() if k != "pending_reason"}
            r.status = "running"
            r.started_at = now
        ids = [r.id for r in rows]
    # Asked again AFTER the claim committed: a re-login that started in between either counted
    # these rows as running or is seen here.
    if ids and await login_pending(capability):
        await _unclaim(ids)
        return []
    if ids and await deploy_waiting() and (held := await executor_runs_among(ids)):   # the same race
        await _unclaim(held)
        return [i for i in ids if i not in held]
    return ids


async def _unclaim(ids: list[int]) -> None:
    async with get_session() as s:
        await s.execute(update(DeepJobRow).where(
            DeepJobRow.id.in_(ids), DeepJobRow.status == "running")
            .values(status="pending", started_at=None))


async def claim_for_lane(capability: str, free: int, concurrency: int) -> list[int]:
    """One tick's claims for a lane with `free` open slots: up to `free - reserve` runs of any
    priority (interactive first), then the remaining slots (at most `reserve`) interactive-only,
    so a batch backlog can never fill the reserved slot(s)."""
    reserve = effective_interactive_reserve(get_settings().AGENT_INTERACTIVE_RESERVE, concurrency)
    ids: list[int] = []
    if (any_priority := free - reserve) > 0:
        ids += await claim_agent_runs(capability, any_priority)
    if (left := free - len(ids)) > 0:
        # The first pass starts only after this function returns.
        ids += await claim_agent_runs(capability, left, interactive_only=True, starting=len(ids))
    return ids


async def fail_stale_agent_runs() -> int:
    """A `running` run whose worker died is FAILED (worker_lost), never re-run: a CLI run
    has side effects. Either its ownership lease expired, or it is past its deadline
    (started_at + its wall timeout + grace) and no executor holds a live lease on it."""
    abandoned = await fail_abandoned_runs()
    now = _now()
    async with get_session() as s:
        # Only the columns the deadline needs: never the whole row with its request JSON.
        rows = (await s.execute(
            select(DeepJobRow.id, DeepJobRow.started_at,
                   DeepJobRow.request["wall_timeout_s"], AgentRunRow.account_id)
            .join(AgentRunRow, AgentRunRow.run_id == DeepJobRow.id)
            .where(DeepJobRow.status == "running", DeepJobRow.capability.like("agent:%"))
        )).all()
    failed = 0
    for run_id, started_at, wall, account in rows:
        if started_at is None or now <= started_at + timedelta(
                seconds=float(1800 if wall is None else wall) + STALE_GRACE_S):
            continue
        message = "worker died or overran its deadline"
        failed += await _fail_unowned(account, owner_key(run_id, started_at), run_id, message)
    return abandoned + failed


async def fail_abandoned_runs() -> int:
    """Fail the `running` runs whose executor is provably gone: its ownership lease expired (it
    renews every heartbeat, and stops its CLI if it cannot)."""
    failed = 0
    for account, key, run_id in await expired_owner_leases():
        failed += await _fail_unowned(account, key, run_id, "the process running it stopped")
    return failed


async def _record_lost_publish(publishing: Mapping[str, Any], run: AgentRunRow, account_id: str,
                               key: str) -> None:
    published = await (confirm_push(run.run_id) if uses_agent_git(run.capability)
                       else confirm_lost_publish(publishing, run.project_id))
    await append_event(run.run_id, published, only_if_unowned=(account_id, key))


def _can_confirm(run: AgentRunRow) -> bool:
    """This worker can have the remote asked about a push of this run."""
    return (run.capability in worker_capabilities()
            and executor_profile_config().enabled_for(run.capability)
            and (run.capability != "agent:claude" or is_claude_executor_worker()))


def _confirmed(run_id: int, task: asyncio.Task[None]) -> None:
    _CONFIRMING.pop(run_id, None)
    if task.cancelled():
        return
    if (exc := task.exception()) is None:
        _UNANSWERED.pop(run_id, None)
    else:
        _UNANSWERED[run_id] = _UNANSWERED.get(run_id, 0) + 1
        log.error("could not record the lost push of run %d, the next sweep tries again: %s",
                  run_id, type(exc).__name__)


async def stop_confirmations() -> None:
    """Worker shutdown: end the questions in flight; the next worker asks again."""
    tasks = list(_CONFIRMING.values())
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def _settle_lost_publish(account_id: str, key: str, run_id: int) -> bool:
    """An executor run that stopped around its push gets the real result before it is failed.
    False = not yet: only the worker with the deploy keys can ask the remote, and it does so in the
    background; a later sweep finds the stored result."""
    async with get_session() as s:
        run = await s.get(AgentRunRow, run_id)
        last = (await s.execute(
            select(AgentRunEventRow).where(
                AgentRunEventRow.run_id == run_id,
                AgentRunEventRow.type.in_(("workspace.publishing", "workspace.published")))
            .order_by(AgentRunEventRow.seq.desc()).limit(1))).scalar_one_or_none()
    if (run is None or run.outcome is not None or last is None
            or last.type != "workspace.publishing"):
        return True
    if _UNANSWERED.get(run_id, 0) >= CONFIRM_TRIES:
        del _UNANSWERED[run_id]
        return True
    if not _can_confirm(run):
        return _now() - last.ts > timedelta(seconds=LOST_PUBLISH_WAIT_S)
    # This process lost the lease but may still be ending its own push: an answer now could say "not
    # there" and the branch would appear a moment later.
    if not holds_workspace(run_id) and run_id not in _CONFIRMING:
        task = asyncio.create_task(_record_lost_publish(last.payload, run, account_id, key))
        _CONFIRMING[run_id] = task
        task.add_done_callback(partial(_confirmed, run_id))
    return False


async def _fail_unowned(account_id: str, key: str, run_id: int, message: str) -> int:
    if not await _settle_lost_publish(account_id, key, run_id):
        return 0
    seq = await append_event(run_id, ev.RunFailed(error_class="worker_lost", message=message),
                             only_if_unowned=(account_id, key))
    return int(seq > 0)


async def _drain(runs: dict[asyncio.Task[None], int], drain_s: float | None) -> None:
    """Shutdown: give the runs in flight `drain_s` to finish, then cancel them, which stops their
    CLIs. Nothing terminal is written here: their ownership leases expire after this process is
    gone and fail_abandoned_runs fails them then. None waits for all of them (the in-process
    lane: its owner decides when to cancel)."""
    if not runs:
        return
    if drain_s is None:
        await asyncio.gather(*runs, return_exceptions=True)
        return
    log.info("agent worker draining %d run(s), at most %.0fs", len(runs), drain_s)
    _done, left = await asyncio.wait(list(runs), timeout=drain_s)
    if not left:
        return
    stopped = sorted(runs[task] for task in left if task in runs)
    for task in left:
        task.cancel()
    await asyncio.gather(*left, return_exceptions=True)
    log.warning("stopped runs that did not finish in time: %s", stopped)


async def expire_overdue_waiting() -> int:
    """A memory wait expires at the original job deadline. A run waiting for quota
    past its overall deadline, or with no quota check left before it,
    ends `run.failed` (quota_exhausted) with the limit wording the CLI gave (kept on its last
    `run.waiting_quota` event)."""
    now = _now()
    async with get_session() as s:
        memory_wait = DeepJobRow.result_meta["pending_reason"].as_string() == "waiting_memory"
        rows = (await s.execute(
            select(DeepJobRow.id, DeepJobRow.created_at, DeepJobRow.request["deadline_s"],
                   DeepJobRow.run_after, memory_wait)
            .join(AgentRunRow, AgentRunRow.run_id == DeepJobRow.id).where(
                DeepJobRow.status == "pending", (AgentRunRow.quota_waits > 0) | memory_wait,
                AgentRunRow.outcome.is_(None))
        )).all()
        overdue = []
        for run_id, created_at, deadline, run_after, memory in rows:
            ends = created_at + timedelta(seconds=float(21600 if deadline is None else deadline))
            if now >= ends or (not memory and run_after is not None and run_after >= ends):
                overdue.append((run_id, memory))
    done = 0
    for run_id, memory in overdue:
        with contextlib.suppress(RunConflict):
            if memory:
                await append_event(run_id, ev.RunTimedOut(limit="deadline"), only_if_pending=True)
                done += 1
                continue
            async with get_session() as s:
                reason = (await s.execute(
                    select(AgentRunEventRow.payload).where(
                        AgentRunEventRow.run_id == run_id,
                        AgentRunEventRow.type == "run.waiting_quota")
                    .order_by(AgentRunEventRow.seq.desc()).limit(1))).scalar() or {}
            expected = (f"; {estimate_text(reason['reset_estimate'])}"
                        if reason.get("reset_estimate") else "")
            await append_event(run_id, ev.RunFailed(
                error_class="quota_exhausted",
                message=f"{reason.get('reason') or 'usage limit reached'} "
                        f"(quota wait is past the job deadline{expected})",
                # the stored reset keeps the account paused for new-run selection (accounts.py)
                reset_at=reason.get("not_before") if reason.get("reset_reported") else None,
                reset_estimate=reason.get("reset_estimate"),
                # the pool of the wait, not whatever the run row says now
                pool_account_id=reason.get("pool_account_id"),
                pool_capability=reason.get("pool_capability")), only_if_pending=True)
            done += 1
    return done


async def drain_agent_once(cfg: ExecConfig) -> int:
    """One pass: claim within each capability's free slots and run them to completion
    (deterministic; used by tests). Returns how many were claimed."""
    total = 0
    for cap in worker_capabilities():
        ids = await claim_agent_runs(cap, concurrency_for(cap))
        total += len(ids)
        await asyncio.gather(*(execute_run(i, cfg) for i in ids), return_exceptions=True)
    return total


async def _guarded(run_id: int, cfg: ExecConfig) -> None:  # pragma: no cover
    try:
        await execute_run(run_id, cfg)
    except Exception:  # noqa: BLE001 - left `running`; fail_stale_agent_runs closes it
        log.exception("agent run %d crashed", run_id)


async def fail_unclaimed_runs() -> int:
    """A run nobody claimed within AGENT_PENDING_MAX_S because NO worker is alive for its account
    ends `run.failed` account_unavailable instead of waiting forever. Only never-started runs
    (no events, no quota wait) are candidates, and only when the account has no `running` run and
    no run that started within the window (a run queued behind a long run on a live worker is
    never reaped). The failure is written atomically with a still-`pending` check."""
    limit = get_settings().AGENT_PENDING_MAX_S
    if limit <= 0 or await deploy_waiting():     # held back by a deploy, not left without a worker
        return 0
    cutoff = _now() - timedelta(seconds=limit)
    async with get_session() as s:
        rows = (await s.execute(
            select(DeepJobRow.id, AgentRunRow.account_id, DeepJobRow.capability)
            .join(AgentRunRow, AgentRunRow.run_id == DeepJobRow.id).where(
                DeepJobRow.status == "pending", DeepJobRow.capability.like("agent:%"),
                DeepJobRow.created_at < cutoff, AgentRunRow.last_seq == 0,
                AgentRunRow.quota_waits == 0, AgentRunRow.outcome.is_(None))
        )).all()
        live = set((await s.execute(
            select(AgentRunRow.account_id, DeepJobRow.capability)
            .join(DeepJobRow, DeepJobRow.id == AgentRunRow.run_id).where(
                DeepJobRow.capability.like("agent:%"),
                (DeepJobRow.status == "running") | (DeepJobRow.started_at >= cutoff)
                | ((DeepJobRow.status == "pending")
                   & (DeepJobRow.result_meta["pending_reason"].as_string() == "waiting_memory"))
                | (DeepJobRow.completed_at >= cutoff) | (AgentRunRow.last_event_at >= cutoff))
            .distinct())).all())
    done = 0
    for run_id, account, capability in rows:
        if (account, capability) in live:
            continue
        with contextlib.suppress(RunConflict):
            await append_event(run_id, ev.RunFailed(
                error_class="account_unavailable",
                message=f"no worker claimed this run for account {account} "
                        f"within {int(limit)}s"), only_if_pending=True, unless_memory_wait=True)
            done += 1
    return done


async def _wait_stop_or_wake(stop: asyncio.Event | None, wake: asyncio.Event,
                             timeout: float) -> None:  # pragma: no cover — loop harness
    """Sleep until a wake-up (RPC nudge or a finished run), shutdown, or the timeout."""
    waiters = [asyncio.create_task(wake.wait())]
    if stop is not None:
        waiters.append(asyncio.create_task(stop.wait()))
    try:
        await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for w in waiters:
            w.cancel()
        await asyncio.gather(*waiters, return_exceptions=True)


async def agent_worker_loop(stop: asyncio.Event, wake: asyncio.Event | None = None, *,
                            drain_s: float | None = None) -> None:  # pragma: no cover
    """Forever: keep up to concurrency_for(cap) runs in flight per capability.
    `drain_s`: how long shutdown waits for runs in flight before stopping them."""
    caps = worker_capabilities()
    problem = worker_image_problem(
        capabilities=caps, account_id=get_settings().AGENT_ACCOUNT_ID) if caps else "AGENT_WORKER_CAPABILITIES is empty"
    if problem:
        raise RuntimeError(f"agent lane refused to start: {problem}")
    register_real_adapters(caps)
    cfg = exec_config_from_settings()
    inflight: dict[str, set[asyncio.Task[None]]] = {c: set() for c in caps}
    log.info("agent worker started (workspace=%s)", cfg.workspace_root)
    runs: dict[asyncio.Task[None], int] = {}
    last_housekeeping = float("-inf")       # first tick (startup) always sweeps
    refill = wake if wake is not None else asyncio.Event()
    while not stop.is_set():
        refill.clear()
        try:
            housekeeping_due = time.monotonic() - last_housekeeping >= HOUSEKEEPING_EVERY_S
            if housekeeping_due:
                await fail_stale_agent_runs()
                await expire_overdue_waiting()
                await fail_reserved_runs()
            for cap in caps:
                free = concurrency_for(cap) - len(inflight[cap])
                for run_id in await claim_for_lane(cap, free, concurrency_for(cap)):
                    t = asyncio.create_task(_guarded(run_id, cfg))
                    inflight[cap].add(t)
                    runs[t] = run_id
                    t.add_done_callback(inflight[cap].discard)
                    t.add_done_callback(lambda done: runs.pop(done, None))
                    # a finished run frees its slot: refill it now, not at the next 1 s tick
                    t.add_done_callback(lambda _t: refill.set())
            if housekeeping_due:
                await fail_unclaimed_runs()     # after the claim: a free slot takes queued work first
                last_housekeeping = time.monotonic()
        except Exception:  # noqa: BLE001 - a bad tick must not kill the lane
            log.exception("agent worker tick failed")
        await _wait_stop_or_wake(stop if wake is None else None, refill, 1.0)
    await _drain(runs, drain_s)
    await stop_confirmations()
    log.info("agent worker stopped")
