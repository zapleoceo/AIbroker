"""Keeps the last quota measurement of one subscription login in its own status row.

Written by that login's worker (refresh_quota), read by the executor capacity answer
(current_reading). docs/subscription-logins.md.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from aibroker.agent.lock import check_fence, session_lock
from aibroker.agent.login_gate import login_pending
from aibroker.agent.quota_probe import probe_quota
from aibroker.agent.subscription_identity import read_subject
from aibroker.db import get_session
from aibroker.db.models import AgentLoginStatusRow
from aibroker.providers.subscriptions import PROVIDERS

log = logging.getLogger(__name__)
# Below two login probes (300 s each), so the second one after a measurement takes a new one.
QUOTA_REFRESH = timedelta(minutes=9)
QUOTA_STALE_AFTER = timedelta(hours=1)


@dataclass(frozen=True)
class QuotaReading:
    """`measured_at` is naive UTC; `windows` as quota_probe.probe_quota returned them.
    `subject`: subscription_identity.read_subject at that moment; None = whose it is, is unknown."""
    measured_at: datetime
    windows: list[dict[str, Any]]
    subject: str | None = None


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def stored_reading(row: AgentLoginStatusRow) -> QuotaReading | None:
    raw = row.quota_reading
    if not isinstance(raw, dict) or not isinstance(raw.get("windows"), list):
        return None
    try:
        measured_at = datetime.fromisoformat(raw.get("measured_at") or "")
    except (TypeError, ValueError):
        return None
    subject = raw.get("subject")
    return QuotaReading(measured_at, raw["windows"], subject if isinstance(subject, str) else None)


def last_reading(row: AgentLoginStatusRow) -> QuotaReading | None:
    """The last measurement of the current sign-in, however old: its reader has `measured_at`."""
    reading = stored_reading(row)
    return None if reading is None or reading.measured_at < row.changed_at else reading


def current_reading(row: AgentLoginStatusRow, now: datetime) -> QuotaReading | None:
    """The stored measurement while it is recent and belongs to the current sign-in."""
    reading = last_reading(row)
    return None if reading is None or now - reading.measured_at > QUOTA_STALE_AFTER else reading


async def store_box_reading(provider: str, account_id: str, reply: dict[str, Any]) -> bool:
    """Store the timestamp measured by the OpenCode box, including when a busy box returns its cache."""
    windows, stamp = reply.get("windows"), reply.get("measured_at")
    if not isinstance(windows, list) or not windows or not isinstance(stamp, str):
        return False
    try:
        measured_at = datetime.fromisoformat(stamp)
        if measured_at.tzinfo is None:
            return False
        measured_at = measured_at.astimezone(UTC).replace(tzinfo=None)
    except (ValueError, OverflowError):
        return False
    if measured_at > _now():
        return False
    async with get_session() as db:
        login = await db.get(AgentLoginStatusRow, (provider, account_id), with_for_update=True)
        if login is None or not login.logged_in or measured_at < login.changed_at:
            return False
        current = stored_reading(login)
        if current and measured_at <= current.measured_at:
            return False
        login.quota_reading = {"measured_at": measured_at.isoformat(), "windows": windows}
        return True


async def refresh_quota(provider: str, account_id: str) -> bool:
    """Measure when the last measurement is older than QUOTA_REFRESH. A CLI that gives no answer
    changes nothing: the old measurement ages out by itself.
    -> False when somebody else holds the login lock: nothing was looked at, ask again soon."""
    # The keys of model discovery: Codex may rotate its credentials during any backend call.
    key = (("__codex_auth__", "refresh") if provider == "codex-sub" else
           ("__model_discovery__", f"{provider}:{account_id}"))
    async with session_lock(*key) as lease:
        if lease is None:
            return False
        if await login_pending(PROVIDERS[provider]):
            return True
        now = _now()
        async with get_session() as db:
            login = await db.get(AgentLoginStatusRow, (provider, account_id))
            if login is None or not login.logged_in:
                return True
            last = stored_reading(login)
            if last is not None and now - last.measured_at < QUOTA_REFRESH:
                return True
            identity = (login.changed_at, login.email)
        subject = read_subject(provider)
        windows = await probe_quota(provider)
        if windows is None:
            log.warning("no quota measurement for %s/%s", provider, account_id)
            return True
        if lease.lost.is_set():
            return True
        if read_subject(provider) != subject:  # signed in anew: whose windows are these?
            subject = None
        async with get_session() as db:
            await check_fence(db, lease)
            login = await db.get(AgentLoginStatusRow, (provider, account_id), with_for_update=True)
            if (login is not None and login.logged_in
                    and identity == (login.changed_at, login.email)):
                login.quota_reading = {"measured_at": now.isoformat(), "windows": windows,
                                       **({"subject": subject} if subject else {})}
    return True
