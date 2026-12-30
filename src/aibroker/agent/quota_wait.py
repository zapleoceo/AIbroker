"""One retry per account for a usage limit whose reset time is only an estimate.

Codex prints the reset without a zone, so the time cannot be trusted as a pause and the quota often
comes back earlier. The account is therefore checked again and again, but by ONE run at a time, at
growing intervals; the other runs wait for its answer without starting a CLI. The state is read from
the run events, so it is shared by all workers and survives a restart. docs/agent-runs.md.
"""
from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import aliased

from aibroker.agent import events as ev
from aibroker.agent.accounts import QUOTA_LOOKBACK, QUOTA_RESET_MARGIN_S
from aibroker.agent.constants import DEFAULT_DEADLINE_S
from aibroker.agent.lock import Lease, StaleLease, acquire_lease, release_lease
from aibroker.agent.parsers import classify_failure
from aibroker.agent.quota_recovery import one_model_limit
from aibroker.agent.runs import append_event
from aibroker.db import get_session
from aibroker.db.models import AgentRunEventRow, AgentRunRow, DeepJobRow

log = logging.getLogger(__name__)

# The runs that did not make the last check wait this much longer than the one that did: they only
# step in when that run is gone (cancelled, moved, past its deadline).
BACKUP_DELAY = timedelta(seconds=60)
# How soon a run looks again while another run's check is in flight.
IN_FLIGHT_DELAY = timedelta(seconds=20)
# A check answers within seconds; the lease of a killed worker or of a long run lapses after this.
CHECK_LEASE_S = 180.0


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


@dataclass(frozen=True)
class Backoff:
    base_s: float
    cap_s: float

    def delay(self, refusals: int) -> timedelta:
        return timedelta(seconds=min(self.base_s * 2 ** min(refusals - 1, 16), self.cap_s))


@dataclass(frozen=True)
class Refusal:
    """The CLI refused the account at `at`; `next_check` is set when the reporting run was parked,
    `started` is when that attempt began (None: at the refusal)."""
    at: datetime
    estimate: str | None
    wording: str
    next_check: datetime | None = None
    started: datetime | None = None


@dataclass(frozen=True)
class PoolLimit:
    """An unlifted limit of one account and agent lane; naive UTC."""
    next_check: datetime
    last_started: datetime  # when the newest refused attempt began
    refusals: int           # failed checks in a row; refusals of runs already in flight do not count
    estimate: str | None
    wording: str
    in_flight: bool = False     # another run is checking right now

    def park_until(self, deadline: datetime) -> datetime:
        return self.next_check if self.in_flight else backup_at(self.next_check, deadline)


def backup_at(next_check: datetime, deadline: datetime) -> datetime:
    """When a waiting run steps in: BACKUP_DELAY after the check, but before its own deadline."""
    return next_check + max(min(BACKUP_DELAY, (deadline - next_check) / 2), timedelta(0))


def estimate_text(estimate: str) -> str:
    """The announced reset for people, without the UTC offset it is only stored with."""
    return (f"the reset is expected at {estimate[:16].replace('T', ' ')} "
            "(an estimate, the time zone is not confirmed)")


def refuses_account(failed: ev.RunFailed) -> bool:
    """A limit of the whole account with an estimated reset. A confirmed reset is a pause of its own
    (accounts.reported_pause); without any reset, or for one model, each run keeps its own backoff."""
    return (failed.error_class == "quota_exhausted" and not failed.reset_at
            and failed.reset_estimate is not None and not one_model_limit(failed.message))


def _naive(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    return at.astimezone(UTC).replace(tzinfo=None) if at.tzinfo else at


def fold(refusals: Iterable[Refusal], backoff: Backoff) -> PoolLimit | None:
    """The state after these refusals (oldest first)."""
    limit: PoolLimit | None = None
    for seen in refusals:
        started = seen.started or seen.at
        if limit is not None and seen.at < limit.next_check:
            # was in flight already: not a check
            limit = replace(limit, last_started=max(started, limit.last_started))
            continue
        count = limit.refusals + 1 if limit else 1
        at = seen.next_check
        if at is None:
            at = seen.at + backoff.delay(count)
            reset = _naive(seen.estimate)
            if reset is not None and reset > seen.at:
                at = min(at, reset + timedelta(seconds=QUOTA_RESET_MARGIN_S))
        limit = PoolLimit(at, max(started, limit.last_started) if limit else started, count, seen.estimate, seen.wording)
    return limit


async def pool_limit(account: str, capability: str, backoff: Backoff,
                     report: Refusal | None = None) -> PoolLimit | None:
    """The account's limit that no answered run has lifted yet; `report` is a refusal not stored yet."""
    payload = AgentRunEventRow.payload
    start = aliased(AgentRunEventRow)
    started = select(func.max(start.ts)).where(
        start.run_id == AgentRunEventRow.run_id, start.type == "run.started",
        start.seq < AgentRunEventRow.seq).correlate(AgentRunEventRow).scalar_subquery()
    async with get_session() as s:
        rows = (await s.execute(
            select(AgentRunEventRow.type, AgentRunEventRow.ts, payload["reset_estimate"].as_string(),
                   payload["reason"].as_string(), payload["message"].as_string(),
                   payload["not_before"].as_string(), started)
            .where(payload["pool_account_id"].as_string() == account,
                   payload["pool_capability"].as_string() == capability,
                   AgentRunEventRow.ts >= _now() - QUOTA_LOOKBACK,
                   or_(AgentRunEventRow.type == "run.quota_recovered",
                       AgentRunEventRow.type.in_(("run.waiting_quota", "run.failed"))
                       & payload["account_refused"].as_boolean().is_(True)))
            .order_by(AgentRunEventRow.ts))).all()
    refusals: list[Refusal] = []
    for kind, ts, estimate, reason, message, not_before, began in rows:
        if kind == "run.quota_recovered":
            refusals.clear()
        else:
            refusals.append(Refusal(ts, estimate, reason or message or "", _naive(not_before),
                                    began))
    if report is not None:
        refusals.append(report)
    return fold(refusals, backoff)


@contextlib.asynccontextmanager
async def account_check(account: str, capability: str, run_id: int,
                        backoff: Backoff) -> AsyncIterator[PoolLimit | None]:
    """Yields None when the run may start (no limit, or it is the one to check it), else the limit
    it has to wait for. The refusal is stored before the lease is released, so the next holder
    reads it."""
    lease: Lease | None = None
    limit: PoolLimit | None = None
    try:
        limit = await pool_limit(account, capability, backoff)
        if limit is not None and _now() >= limit.next_check:
            lease = await acquire_lease(account, f"__quota_check__:{capability}", run_id,
                                        CHECK_LEASE_S)
            if lease is None:
                limit = replace(limit, next_check=_now() + IN_FLIGHT_DELAY, in_flight=True)
            else:       # the previous holder may have just stored its answer
                limit = await pool_limit(account, capability, backoff)
                if limit is not None and _now() >= limit.next_check:
                    limit = None
    except Exception:  # noqa: BLE001 - unreadable: the CLI itself will report the limit
        log.exception("agent run %d: account limit lookup failed", run_id)
        limit = None
    try:
        yield limit
    finally:
        if lease is not None:
            with contextlib.suppress(Exception):     # an unreleased row just expires
                await release_lease(lease)


async def _waiting(s: Any, account: str, capability: str) -> list[Any]:
    """The account's parked runs, locked: (id, run_after, created_at, deadline_s)."""
    parked = select(AgentRunRow.run_id).where(
        AgentRunRow.account_id == account, AgentRunRow.capability == capability,
        AgentRunRow.outcome.is_(None), AgentRunRow.quota_waits > 0)
    return list((await s.execute(
        select(DeepJobRow.id, DeepJobRow.run_after, DeepJobRow.created_at,
               DeepJobRow.request["deadline_s"])
        .where(DeepJobRow.status == "pending", DeepJobRow.id.in_(parked),
               DeepJobRow.run_after.is_not(None))
        .order_by(DeepJobRow.id).with_for_update(skip_locked=True, of=DeepJobRow))).all())


async def _move(s: Any, ids: list[int], at: datetime) -> None:
    if ids:
        await s.execute(update(DeepJobRow).where(DeepJobRow.id.in_(ids)).values(run_after=at)
                        .execution_options(synchronize_session=False))


async def postpone_waiting(account: str, capability: str, next_check: datetime) -> None:
    """After a refused check: the other waiting runs follow the new time without waking up."""
    async with get_session() as s:
        moves: dict[datetime, list[int]] = {}
        for run_id, run_after, created_at, deadline_s in await _waiting(s, account, capability):
            ends = created_at + timedelta(seconds=float(DEFAULT_DEADLINE_S if deadline_s is None else deadline_s))
            if run_after < (at := backup_at(next_check, ends)):
                moves.setdefault(at, []).append(run_id)
        for at, ids in moves.items():
            await _move(s, ids, at)


async def wake_if_lifted(account: str, capability: str, backoff: Backoff) -> None:
    """Called by a run that has just parked itself: the limit may have been lifted meanwhile."""
    if await pool_limit(account, capability, backoff) is None:
        await _wake(account, capability)


async def _wake(account: str, capability: str) -> None:
    now = _now()
    async with get_session() as s:
        await _move(s, [row[0] for row in await _waiting(s, account, capability) if row[1] > now], now)


def proves_quota(item: ev.AnyEvent) -> bool:
    """The model answered. Claude Code also prints its limit as an assistant text, and reports a
    usage of zero for it."""
    if isinstance(item, ev.MessageDelta):
        return classify_failure(item.text) != "quota_exhausted"
    if isinstance(item, ev.Usage):
        return bool(item.output_tokens)
    return isinstance(item, ev.ToolCall | ev.RunCompleted)


async def note_answer(run_id: int, account: str, capability: str, began: datetime,
                      backoff: Backoff, lease: Lease | None) -> None:
    """The run that began at `began` got an answer: lift the limit and wake every waiting run, unless
    a run that began later was refused."""
    try:
        limit = await pool_limit(account, capability, backoff)
        if limit is None or limit.last_started >= began:
            return
        await append_event(run_id, ev.RunQuotaRecovered(
            pool_account_id=account, pool_capability=capability), lease)
        await _wake(account, capability)
    except StaleLease:
        raise
    except Exception:  # noqa: BLE001 - the answered run goes on; the others check at their own time
        log.exception("agent run %d: could not lift the account limit", run_id)
