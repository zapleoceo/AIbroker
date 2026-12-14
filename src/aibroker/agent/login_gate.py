"""Keeps a re-login's credential write apart from the runs that use the same login.

A running CLI keeps the old credentials in memory and may write them back at a token refresh,
over a new login. So the write waits until this worker's lane has no running run, and while it
waits and writes the worker claims none: queued runs stay pending. The re-login's flag is a
lease (agent/lock.py). Each side sets its own flag (lease / `running` row) before it reads the
other's, so a claim and a re-login can never both miss each other.
"""
from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator

from sqlalchemy import func, select

from aibroker.agent import login_sessions as ls
from aibroker.agent.lock import Lease, lease_live, session_lock
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AgentRunRow, DeepJobRow

LEASE_ACCOUNT = "__login__"
POLL_S = 1.0
# the longest wall timeout a run may ask for (routes/agent.py) plus the stale-run sweep's grace
WAIT_MAX_S = 7200.0 + 600.0
WAITING = "waiting for running jobs to finish before the login is replaced"
STILL_BUSY = "jobs were still running, the login was not replaced; start the sign-in again"


def _key(capability: str) -> tuple[str, str]:
    return LEASE_ACCOUNT, f"{capability}:{get_settings().AGENT_ACCOUNT_ID.strip()}"


async def login_pending(capability: str) -> bool:
    """True while a re-login of this worker's login wants (or is writing) the credentials."""
    return await lease_live(*_key(capability))


async def _running(capability: str) -> int:
    """Runs of this worker's lane whose CLI may be alive (the same filter as the claim)."""
    stmt = select(func.count()).select_from(DeepJobRow).where(
        DeepJobRow.capability == capability, DeepJobRow.status == "running")
    if account := get_settings().AGENT_ACCOUNT_ID.strip():
        stmt = stmt.where(DeepJobRow.id.in_(
            select(AgentRunRow.run_id).where(AgentRunRow.account_id == account)))
    async with get_session() as s:
        return int((await s.execute(stmt)).scalar_one())


async def _wait_idle(capability: str, session_id: int, lease: Lease,
                     deadline: float) -> str | None:
    """None once the lease is ours and nothing runs; else 'cancelled' or STILL_BUSY."""
    told = False
    while True:
        if await ls.is_over(session_id):
            return "cancelled"
        if not lease.lost.is_set() and not await _running(capability):
            return None
        if asyncio.get_running_loop().time() >= deadline:
            return STILL_BUSY
        if not told:
            told = await ls.advance(session_id, ls.ACTIVE, message=WAITING)
        await asyncio.sleep(POLL_S)


@contextlib.asynccontextmanager
async def runs_held_back(capability: str, session_id: int) -> AsyncIterator[str | None]:
    """Yields None when the credentials may be written (and keeps the runs away until the block
    ends); else why they must not be: 'cancelled' or STILL_BUSY."""
    deadline = asyncio.get_running_loop().time() + WAIT_MAX_S
    while True:
        async with session_lock(*_key(capability)) as lease:
            if lease is not None:
                yield await _wait_idle(capability, session_id, lease, deadline)
                return
        # a stopped worker's lease is still live: it expires by itself
        if await ls.is_over(session_id):
            yield "cancelled"
            return
        if asyncio.get_running_loop().time() >= deadline:
            yield STILL_BUSY
            return
        await asyncio.sleep(POLL_S)
