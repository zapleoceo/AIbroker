"""Read-only OpenCode Go quota and Broker journal for the provider console."""
from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import case, distinct, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from aibroker.agent.account_choices import OPENCODE
from aibroker.agent.model_runs import RUN_PROOF_WINDOW
from aibroker.agent.quota_reading import QUOTA_STALE_AFTER, QuotaReading, stored_reading
from aibroker.db import get_session
from aibroker.db.models import AgentLoginStatusRow, AgentRunEventRow, AgentRunRow
from aibroker.providers.subscriptions import PROVIDERS

WindowName = Literal["5h", "week", "month"]
WindowState = Literal["unavailable", "stale", "available", "limited"]


class GoWindow(BaseModel):
    window: WindowName
    state: WindowState = "unavailable"
    percent_used: float | None = None
    percent_remaining: float | None = None
    resets_at: datetime | None = None


class GoUsageRow(BaseModel):
    model: str | None
    runs: int
    calls: int | None
    input_tokens: int | None
    output_tokens: int | None
    cache_read_tokens: int | None
    runs_with_usage: int


class GoUsagePeriod(BaseModel):
    hours: int
    since: datetime
    models: list[GoUsageRow]


class OpenCodeGoStats(BaseModel):
    last_success_at: datetime | None
    windows: list[GoWindow]
    periods: list[GoUsagePeriod]
    subscription_cost_usd: float | None = None
    overage_cost_usd: float | None = None
    estimated_token_cost_usd: float | None = None


def _quota_view(reading: QuotaReading | None, now: datetime, window: WindowName) -> GoWindow:
    if reading is None:
        return GoWindow(window=window)
    meter = next((item for item in reading.windows if isinstance(item, dict) and item.get("window") == window), {})
    used, stamp = meter.get("percent_used"), meter.get("resets_at")
    if type(used) not in (float, int) or not math.isfinite(used) or not 0 <= used <= 100:
        return GoWindow(window=window)
    try:
        reset = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return GoWindow(window=window)
    if reset.tzinfo is None:
        return GoWindow(window=window)
    state: WindowState
    if now - reading.measured_at > QUOTA_STALE_AFTER or now.replace(tzinfo=UTC) >= reset:
        state = "stale"
    elif meter.get("limited") is True or used >= 100:
        state = "limited"
    elif meter.get("limited") is False:
        state = "available"
    else:
        state = "unavailable"
    return GoWindow(window=window, state=state, percent_used=used, percent_remaining=100 - used, resets_at=reset)


async def _usage(db: AsyncSession, since: datetime) -> list[GoUsageRow]:
    run, event = AgentRunRow, AgentRunEventRow
    recent = (select(run.run_id).where(run.capability == PROVIDERS[OPENCODE.provider],
              run.account_id == OPENCODE.account_id, run.billing_mode == "subscription",
              run.outcome.is_not(None), run.last_event_at >= since).subquery())
    start = (select(event.run_id, func.max(event.seq).label("seq")).join(recent, recent.c.run_id == event.run_id)
             .where(event.type == "run.started").group_by(event.run_id).subquery())
    named = event.payload["model"].as_string()
    # Only one observed response model can own the run's combined usage. Never use the requested ID.
    observed = (select(event.run_id, case((func.count(distinct(named)) == 1, func.min(named))).label("model"))
                .join(start, (start.c.run_id == event.run_id) & (start.c.seq < event.seq))
                .where(event.type == "model.observed", event.payload["kind"].as_string() == "response")
                .group_by(event.run_id).subquery())
    rows = await db.execute(select(
        observed.c.model, func.count(), func.sum(run.usage_turns), func.sum(run.usage_input_tokens),
        func.sum(run.usage_output_tokens), func.sum(run.usage_cache_read_tokens), func.count(run.usage_source),
    ).join(recent, recent.c.run_id == run.run_id).outerjoin(observed, observed.c.run_id == run.run_id)
        .select_from(run).group_by(observed.c.model).order_by(func.count().desc(), observed.c.model))
    return [GoUsageRow(model=model, runs=runs, calls=calls, input_tokens=tin, output_tokens=tout,
                       cache_read_tokens=cache, runs_with_usage=reported)
            for model, runs, calls, tin, tout, cache, reported in rows]


async def opencode_go_stats(now: datetime) -> OpenCodeGoStats:
    async with get_session() as db:
        account = await db.get(AgentLoginStatusRow, (OPENCODE.provider, OPENCODE.account_id))
        reading = None
        if account is not None and account.logged_in:
            measured = stored_reading(account)
            if measured is not None and measured.measured_at >= account.changed_at:
                reading = measured
        periods = []
        for hours in (24, int(RUN_PROOF_WINDOW.total_seconds() // 3600)):
            since = now - timedelta(hours=hours)
            periods.append(GoUsagePeriod(hours=hours, since=since.replace(tzinfo=UTC), models=await _usage(db, since)))
    windows: tuple[WindowName, ...] = ("5h", "week", "month")
    return OpenCodeGoStats(last_success_at=reading.measured_at.replace(tzinfo=UTC) if reading else None,
                           windows=[_quota_view(reading, now, window) for window in windows], periods=periods)
