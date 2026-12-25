"""Account selection for NEW subscription runs submitted through /v1/jobs.

Several logins (accounts) can serve one provider, each behind its own worker container
(AGENT_ACCOUNT_ID). A new run goes to the least-loaded account the project policy lists that is
not parked on a usage limit (fewest unfinished runs; ties keep the policy order), so a second
login shares the work instead of idling as a cold spare; when every candidate is parked, to the
one that resets first (the job then waits honestly). The choice is made ONCE at creation: a started run never changes account
(executor._wait_for_quota retries on the same one)."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, case, func, or_, select

from aibroker.agent.executor_profile import reserved_accounts
from aibroker.agent.job_status import STATUS_ERROR, error_code
from aibroker.agent.quota_recovery import current_readings
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AgentRunEventRow, AgentRunRow, DeepJobRow

_UNFINISHED = ("pending", "queued", "running")

# A run parked on a confirmed reset waits until reset + this margin (`run.waiting_quota`
# not_before); `reported_reset` subtracts it again so a run that adopts another run's pause
# lands on the same instant instead of adding a second margin on top (#263 review).
QUOTA_RESET_MARGIN_S = 5.0

# A pause taken over from another run's message is worded `account X usage limit until <reset> (CLI: <text>)`
# (executor._known_account_pause): this marker tells it from a limit the CLI reported itself.
ADOPTED_CLI = " (CLI: "

# Bounds the scan of the event log. A session limit resets within hours, but a WEEKLY limit
# (run.failed quota_exhausted / run.waiting_quota with its reset days ahead) must still pause
# the account days later, so the window is longer than the longest reset (7 days) plus slack.
QUOTA_LOOKBACK = timedelta(days=8)

# A failure that says the LOGIN cannot serve at all (not a usage limit): the organization turned off
# subscription access for Claude Code. Every new run on that account fails at once, so selection
# skips it for AGENT_ACCOUNT_DISABLED_PAUSE_S after the failure; the next run after the pause probes
# it again (prod 2026-10-21: 198 runs failed on `owner` while `claude-2` sat idle). A failed OAuth
# refresh counts the same way: every run on that login fails in seconds until it is fixed (prod
# 2026-10-27..28, owner: job 588602 and others).
ACCOUNT_DOWN_CODES = frozenset({"subscription_disabled", "auth_refresh_failed"})


def excluded_accounts() -> frozenset[str]:
    """Accounts the operator took out of new-run selection (AGENT_CLAUDE_EXCLUDED_ACCOUNTS,
    comma-separated; empty = none), and the login reserved for the Claude executor."""
    raw = get_settings().AGENT_CLAUDE_EXCLUDED_ACCOUNTS
    return frozenset(a.strip() for a in raw.split(",") if a.strip()) | reserved_accounts()


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _naive_utc(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


def _reset_of(event_type: str, payload: dict[str, Any],
              ts: datetime | None = None) -> datetime | None:
    """When the pause signalled by this event ends, or None if it pauses nothing: a quota signal
    carries its own reset; an account-down failure at `ts` pauses for AGENT_ACCOUNT_DISABLED_PAUSE_S."""
    if event_type == "run.waiting_quota":
        return _naive_utc(payload.get("not_before"))
    if event_type != "run.failed":
        return None
    if payload.get("error_class") == "quota_exhausted":
        return _naive_utc(payload.get("reset_at"))
    code = error_code(STATUS_ERROR, payload.get("error_class"), payload.get("message"))
    if ts is not None and code in ACCOUNT_DOWN_CODES:
        return ts + timedelta(seconds=get_settings().AGENT_ACCOUNT_DISABLED_PAUSE_S)
    return None


async def quota_resets(accounts: list[str], capability: str,
                       now: datetime | None = None, *, down: set[str] | None = None) -> dict[str, datetime]:
    """{account: when its CURRENT pause ends}; accounts without an active pause are absent.
    One query: the run.waiting_quota / run.failed events of the last QUOTA_LOOKBACK for these
    accounts. Every signal whose reset (`_reset_of`: quota reset, or account-down failure + pause)
    is still in the future counts; the account stays paused until the latest of those resets.
    A signal stamped with its pool (pool_account_id, pool_capability) counts for exactly that
    pool, whatever the run row says now (a run that failed over keeps its old pool's pause
    there); an unstamped (older) one is judged by the run row. A usage limit that a later quota
    measurement disproves (quota_recovery), or a wait without a confirmed reset that an answered
    run ended (`run.quota_recovered`), pauses nothing. Every run.failed is stamped
    (runs.append_event), account-down failures included."""
    now = now or _now()
    stamped_account = AgentRunEventRow.payload["pool_account_id"].as_string()
    stamped_capability = AgentRunEventRow.payload["pool_capability"].as_string()
    paused: dict[str, datetime] = {}
    guesses: list[tuple[str, datetime, datetime]] = []      # (account, seen at, ends at)
    recovered: dict[str, datetime] = {}
    async with get_session() as s:
        # A busy pool can have thousands of signals. Never pass all those JSONB
        # payloads through asyncpg's JSON decoder on a worker's event loop.
        def field(name: str):
            value = AgentRunEventRow.payload[name]
            if s.get_bind().dialect.name == "postgresql":
                # ->> would turn a numeric date into a valid ISO date string.
                return case((func.jsonb_typeof(value) == "string", value.as_string()))
            return value.as_string()  # SQLite json_extract preserves numeric values

        query = (
            select(stamped_account, AgentRunRow.account_id, AgentRunEventRow.type,
                   AgentRunEventRow.ts, field("not_before"), field("reset_at"),
                   field("error_class"), field("message"), field("reason"),
                   AgentRunEventRow.payload["reset_reported"].as_boolean())
            .join(AgentRunEventRow, AgentRunEventRow.run_id == AgentRunRow.run_id)
            .where(or_(and_(stamped_account.in_(accounts), stamped_capability == capability),
                       and_(stamped_account.is_(None), AgentRunRow.account_id.in_(accounts),
                            AgentRunRow.capability == capability)),
                   AgentRunEventRow.ts >= now - QUOTA_LOOKBACK,
                   AgentRunEventRow.type.in_(("run.waiting_quota", "run.failed",
                                              "run.quota_recovered")))
            .execution_options(yield_per=256)
        )
        readings = await current_readings(s, accounts, capability, now)
        result = await s.stream(query)
        async for batch in result.partitions(256):
            for (stamped, row_account, event_type, ts, before, at, failure, message, reason,
                 confirmed) in batch:
                account = stamped or row_account
                if event_type == "run.quota_recovered":
                    recovered[account] = max(ts, recovered.get(account, ts))
                    continue
                reset = _reset_of(event_type, {"not_before": before, "reset_at": at,
                                               "error_class": failure, "message": message}, ts)
                limit = event_type == "run.waiting_quota" or failure == "quota_exhausted"
                if limit and readings.disprove(account, reason or message, ts):
                    continue
                if (down is not None and reset is not None and reset > now
                        and event_type == "run.failed" and failure != "quota_exhausted"):
                    down.add(account)
                if reset is None or reset <= now:
                    continue
                if event_type == "run.waiting_quota" and not confirmed:
                    guesses.append((account, ts, reset))
                else:
                    paused[account] = max(reset, paused.get(account, reset))
            await asyncio.sleep(0)
    for account, seen, reset in guesses:
        if account not in recovered or seen > recovered[account]:
            paused[account] = max(reset, paused.get(account, reset))
    return paused


async def stamp_pool(s: Any, run: AgentRunRow) -> None:
    """Pin the run's older quota / failure events (written before events carried their pool) to
    the pool they happened on, before the row moves to another one (agent/accounts.quota_resets
    reads the stamp). Called by every move of a run row to another pool: the subscription-first
    rotation (services/subscription_primary._fresh_run) and the quota failover (agent/failover._move)."""
    events = (await s.scalars(
        select(AgentRunEventRow).where(
            AgentRunEventRow.run_id == run.run_id,
            AgentRunEventRow.type.in_(("run.waiting_quota", "run.failed"))))).all()
    for event in events:
        payload = event.payload or {}
        if not (payload.get("pool_account_id") or payload.get("pool_capability")):
            event.payload = {**payload, "pool_account_id": run.account_id,
                             "pool_capability": run.capability}


@dataclass(frozen=True)
class ConfirmedLimit:
    """A usage limit whose reset the CLI named; naive UTC, `resets_at` is the CLI's own instant."""
    reported_at: datetime
    resets_at: datetime
    wording: str

    @property
    def adopted(self) -> bool:
        return ADOPTED_CLI in self.wording


async def reported_reset(account: str, capability: str,
                         now: datetime | None = None) -> datetime | None:
    """When this pool's confirmed usage limit ends (see `reported_pause`), or None."""
    pause = await reported_pause(account, capability, now)
    return pause[0] if pause else None


async def reported_pause(account: str, capability: str,
                         now: datetime | None = None) -> tuple[datetime, str] | None:
    """(reset, the CLI's limit wording) of the `confirmed_limits` entry that resets last, or None.
    A limit that a later quota measurement disproves (quota_recovery) is left out."""
    now = now or _now()
    limits = await confirmed_limits(account, capability, now)
    if limits:
        async with get_session() as s:
            readings = await current_readings(s, [account], capability, now)
        limits = [limit for limit in limits
                  if not readings.disprove(account, limit.wording, limit.reported_at)]
    if not limits:
        return None
    last = max(limits, key=lambda limit: limit.resets_at)
    return last.resets_at, last.wording


async def exhausted_until(account: str, capability: str,
                          now: datetime | None = None) -> datetime | None:
    """When a pool that is out of quota can really serve again (naive UTC), or None when unknown.
    A pause without a confirmed reset is only a short backoff (`_wait_for_quota`), so its end is
    never reported: the login's own measurement of a used up window tells the reset instead."""
    now = now or _now()
    async with get_session() as s:
        measured = (await current_readings(s, [account], capability, now)).exhausted_until(account)
    known = [at for at in (measured, await reported_reset(account, capability, now)) if at is not None]
    return max(known, default=None)


async def confirmed_limits(account: str, capability: str,
                           now: datetime | None = None) -> list[ConfirmedLimit]:
    """This pool's usage limits with a CONFIRMED reset time (`run.waiting_quota` with
    reset_reported, or `run.failed` quota_exhausted carrying reset_at) that is still ahead, stamped
    with exactly this pool (pool_account_id, pool_capability: frozen when the event was written).
    The run row is not consulted: a run that failed over to another pool never carries its old
    pause along. A backoff guess or an unconfirmed estimate never counts.
    The reset is the CLI's own instant: a waiting run's not_before minus QUOTA_RESET_MARGIN_S."""
    now = now or _now()
    async with get_session() as s:
        rows = (await s.execute(
            select(AgentRunEventRow.type, AgentRunEventRow.payload, AgentRunEventRow.ts)
            .where(AgentRunEventRow.payload["pool_account_id"].as_string() == account,
                   AgentRunEventRow.payload["pool_capability"].as_string() == capability,
                   AgentRunEventRow.ts >= now - QUOTA_LOOKBACK,
                   AgentRunEventRow.type.in_(("run.waiting_quota", "run.failed")))
        )).all()
    limits: list[ConfirmedLimit] = []
    for event_type, payload, ts in rows:
        payload = payload or {}
        if event_type == "run.waiting_quota" and not payload.get("reset_reported"):
            continue
        if event_type == "run.failed" and payload.get("error_class") != "quota_exhausted":
            continue
        reset = _reset_of(event_type, payload)
        if reset is not None and event_type == "run.waiting_quota":
            reset -= timedelta(seconds=QUOTA_RESET_MARGIN_S)   # not_before = reset + margin
        if reset is not None and reset > now:
            limits.append(ConfirmedLimit(
                ts, reset, str(payload.get("reason") or payload.get("message") or "")))
    return limits


async def unfinished_runs(accounts: list[str], capability: str) -> dict[str, int]:
    """{account: runs of this capability not finished yet (pending, queued or running)}."""
    async with get_session() as s:
        rows = (await s.execute(
            select(AgentRunRow.account_id, func.count())
            .join(DeepJobRow, DeepJobRow.id == AgentRunRow.run_id)
            .where(AgentRunRow.account_id.in_(accounts), AgentRunRow.capability == capability,
                   DeepJobRow.status.in_(_UNFINISHED))
            .group_by(AgentRunRow.account_id))).all()
    return {account: int(n) for account, n in rows}


async def pick_account(candidates: tuple[str, ...], capability: str,
                       now: datetime | None = None) -> str | None:
    """The account for a NEW run: among candidates without an active quota pause, the one with
    the fewest unfinished runs (ties: policy order); else the candidate whose pause ends first.
    Excluded accounts (`excluded_accounts`) are never candidates. None when none are left."""
    excluded = excluded_accounts()
    candidates = tuple(a for a in candidates if a not in excluded)
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    paused = await quota_resets(list(candidates), capability, now)
    free = [a for a in candidates if a not in paused]
    if free:
        load = await unfinished_runs(free, capability)
        return min(free, key=lambda a: (load.get(a, 0), candidates.index(a)))
    return min(candidates, key=lambda a: (paused[a], candidates.index(a)))
