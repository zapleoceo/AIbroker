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
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass

from sqlalchemy import func, select

from aibroker.agent import login_sessions as ls
from aibroker.agent.lock import Lease, lease_live, renew_lease, session_lock
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AgentRunRow, DeepJobRow

log = logging.getLogger(__name__)
LEASE_ACCOUNT = "__login__"
POLL_S = 1.0
# the longest wall timeout a run may ask for (routes/agent.py) plus the stale-run sweep's grace
WAIT_MAX_S = 7200.0 + 600.0
WAITING = "waiting for running jobs to finish before the login is replaced"
STILL_BUSY = "jobs were still running, the login was not replaced; start the sign-in again"
LOST = "lost the hold on running jobs, the login was not replaced; start the sign-in again"


@dataclass
class Hold:
    """A re-login's hold on its lane."""
    capability: str
    session_id: int
    lease: Lease | None = None
    refused: str | None = None      # why the wait ended without the lane being ours

    async def _ours(self) -> bool:
        """Still the holder. Renews, so the lease cannot expire during the write that follows."""
        if self.lease is None or self.lease.lost.is_set():
            return False
        try:
            # an expired lease is lost even when nobody took it: runs were claimed again
            ours = await renew_lease(self.lease, only_live=True)
        except Exception:  # noqa: BLE001 - an unconfirmed hold is a lost one
            log.warning("could not confirm the re-login hold", exc_info=True)
            ours = False
        if not ours:
            self.lease.lost.set()
        return ours

    async def problem(self) -> str | None:
        """None while the credentials may be written, else why not."""
        if self.refused:
            return self.refused
        if not await self._ours():
            return "cancelled" if await ls.is_over(self.session_id) else LOST
        return "cancelled" if await ls.is_over(self.session_id) else None

    async def may_roll_back(self) -> bool:
        """Undoing a CLI's own write is a write too: without the hold only while no run is alive."""
        if await self._ours():
            return True
        try:
            return not await _running(self.capability)
        except Exception:  # noqa: BLE001 - without a database nothing can be claimed either
            return True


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


async def _wait_idle(hold: Hold, deadline: float) -> str | None:
    """None once nothing runs; else 'cancelled', LOST or STILL_BUSY."""
    told = False
    while True:
        if problem := await hold.problem():
            return problem
        if not await _running(hold.capability):
            return None
        if asyncio.get_running_loop().time() >= deadline:
            return STILL_BUSY
        if not told:
            told = await ls.advance(hold.session_id, ls.ACTIVE, message=WAITING)
        await asyncio.sleep(POLL_S)


@contextlib.asynccontextmanager
async def runs_held_back(capability: str, session_id: int) -> AsyncIterator[Hold]:
    """Waits until this worker's lane is idle and keeps runs away until the block ends.
    `await hold.problem()` must be None immediately before anything is written."""
    deadline = asyncio.get_running_loop().time() + WAIT_MAX_S
    while True:
        async with session_lock(*_key(capability)) as lease:
            if lease is not None:
                hold = Hold(capability, session_id, lease)
                hold.refused = await _wait_idle(hold, deadline)
                yield hold
                return
        # a stopped worker's lease is still live: it expires by itself
        if await ls.is_over(session_id):
            yield Hold(capability, session_id, refused="cancelled")
            return
        if asyncio.get_running_loop().time() >= deadline:
            yield Hold(capability, session_id, refused=STILL_BUSY)
            return
        await asyncio.sleep(POLL_S)
