"""Catalog health for the single Codex subscription login."""
from __future__ import annotations

import asyncio
import logging
import time

from sqlalchemy import and_, not_, select
from sqlalchemy.exc import SQLAlchemyError

from aibroker.db import get_session
from aibroker.db.models import AgentRunEventRow, AgentRunRow

_AUTH_401 = "workspace routing discovery unauthorized (401)"
_CACHE_SECONDS = 30
_RECENT_RUNS = 128
_CODEX_POOL = ("agent:codex", "owner")
_cached_until = 0.0
_cached_value = True
_cache_lock = asyncio.Lock()
log = logging.getLogger(__name__)


async def codex_auth_available() -> bool:
    """Mark a confirmed upstream 401 unavailable until a later successful run."""
    global _cached_until, _cached_value
    now = time.monotonic()
    if now < _cached_until:
        return _cached_value
    async with _cache_lock:
        if time.monotonic() < _cached_until:
            return _cached_value
        try:
            async with get_session() as session:
                rows = await _latest_outcomes(session)
        except (SQLAlchemyError, OSError):
            log.warning("Codex auth health lookup failed; marking catalog unavailable")
            _cached_value = False
            _cached_until = time.monotonic() + _CACHE_SECONDS
            return False
        for event_type, error_class, message, _ts in rows:
            if event_type == "run.completed":
                _cached_value = True
                break
            if error_class == "cli_error" and _AUTH_401 in (message or "").casefold():
                _cached_value = False
                break
        else:
            _cached_value = True
        _cached_until = time.monotonic() + _CACHE_SECONDS
        return _cached_value


async def _latest_outcomes(session) -> list:
    """(type, error_class, message, ts) of the latest Codex terminal events, newest first: the
    final event of runs whose row is still the Codex login, plus failures stamped with that
    pool on runs whose row moved on (a subscription rotation Codex -> Claude keeps the run row
    and its event log, so the Codex 401 is no longer the row's last event)."""
    capability, account = _CODEX_POOL
    columns = (AgentRunEventRow.type, AgentRunEventRow.payload["error_class"].as_string(),
               AgentRunEventRow.payload["message"].as_string(), AgentRunEventRow.ts)
    codex_row = and_(AgentRunRow.capability == capability, AgentRunRow.account_id == account)
    rows = (await session.execute(
        select(*columns)
        .select_from(AgentRunRow)
        .join(AgentRunEventRow,
              (AgentRunRow.run_id == AgentRunEventRow.run_id)
              & (AgentRunRow.last_seq == AgentRunEventRow.seq))
        .where(codex_row, AgentRunRow.outcome.in_(("completed", "failed")),
               AgentRunEventRow.type.in_(("run.completed", "run.failed")))
        .order_by(AgentRunRow.last_event_at.desc(), AgentRunRow.run_id.desc())
        .limit(_RECENT_RUNS)
    )).all()
    moved = (select(AgentRunRow.run_id).where(not_(codex_row))
             .order_by(AgentRunRow.last_event_at.desc()).limit(_RECENT_RUNS).subquery())
    rows += (await session.execute(
        select(*columns)
        .join(moved, moved.c.run_id == AgentRunEventRow.run_id)
        .where(AgentRunEventRow.type == "run.failed",
               AgentRunEventRow.payload["pool_capability"].as_string() == capability,
               AgentRunEventRow.payload["pool_account_id"].as_string() == account)
    )).all()
    return sorted(rows, key=lambda r: r[3], reverse=True)
