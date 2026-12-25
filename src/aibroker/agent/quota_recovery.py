"""Tells a usage limit that is over from one that still holds.

A limit message names a reset days ahead, but the provider may give the quota back earlier. The
login's worker measures the real usage every few minutes, so a measurement taken after the message
that shows the same window clearly below its limit ends the pause. docs/agent-runs.md.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import select

from aibroker.agent.account_choices import CAPABILITY_PROVIDER
from aibroker.agent.quota_reading import QuotaReading, current_reading
from aibroker.db.models import AgentLoginStatusRow

Window = Literal["5h", "week"]
# Above this the pause stays: the account would run into the limit again within a few runs.
RECOVERED_BELOW_PERCENT = 95.0
# Worker and API share one host clock; a measurement from further ahead is broken data, not proof.
CLOCK_SLACK = timedelta(minutes=1)

# Claude Code's wording for the two account-wide windows. A limit of one model ("hit your opus
# limit", "Opus weekly limit reached") is not an account window, so it names none.
_WINDOW = re.compile(r"\bhit your (weekly|session|5-hour) limit\b(?!\s+for\b)|"
                     r"(?:^|[.:]\s*)(weekly|5-hour) limit reached\b(?!\s+for\b)", re.I)
# Any mention of a model makes the message a one-model limit, wherever the name stands.
_ONE_MODEL = re.compile(r"\b(opus|sonnet|haiku|fable)\b", re.I)


_FOR_ONE = re.compile(r"\blimit\s+(?:reached\s+)?for\b", re.I)


def one_model_limit(wording: str) -> bool:
    """The limit covers one model ("usage limit for X"), not the whole account."""
    return bool(_ONE_MODEL.search(wording) or _FOR_ONE.search(wording))


def limit_window(wording: str) -> Window | None:
    """The account window a CLI limit message names, or None when it names none."""
    found = _WINDOW.search(wording)
    if found is None or _ONE_MODEL.search(wording):
        return None
    return "week" if (found[1] or found[2]).lower() == "weekly" else "5h"


@dataclass(frozen=True)
class Readings:
    """The current quota measurement per account; an account without one is absent."""
    by_account: dict[str, QuotaReading]
    now: datetime

    def disprove(self, account: str, wording: str | None, reported_at: datetime) -> bool:
        """Was the limit in this message lifted? Only a later measurement of the same window says so."""
        reading = self.by_account.get(account)
        window = limit_window(wording or "")
        if (reading is None or window is None
                or not reported_at < reading.measured_at <= self.now + CLOCK_SLACK):
            return False
        return any(_below_limit(measured, window, self.now) for measured in reading.windows)

    def exhausted_until(self, account: str) -> datetime | None:
        """The latest reset (naive UTC) among the windows this account has used up."""
        reading = self.by_account.get(account)
        resets = [at for measured in (reading.windows if reading else ())
                  if (at := _spent_until(measured, self.now)) is not None]
        return max(resets, default=None)


def _below_limit(measured: Any, window: Window, now: datetime) -> bool:
    """False for a stored value that cannot be read: broken data must not end a pause."""
    if not isinstance(measured, dict) or measured.get("window") != window:
        return False
    percent = measured.get("percent_used")
    if (isinstance(percent, bool) or not isinstance(percent, int | float)
            or not 0 <= percent < RECOVERED_BELOW_PERCENT):
        return False
    try:
        resets_at = datetime.fromisoformat(measured["resets_at"])
    except (KeyError, TypeError, ValueError):
        return False
    return resets_at.tzinfo is not None and resets_at > now.replace(tzinfo=UTC)


def _spent_until(measured: Any, now: datetime) -> datetime | None:
    if not isinstance(measured, dict):
        return None
    percent = measured.get("percent_used")
    if isinstance(percent, bool) or not isinstance(percent, int | float) or percent < 100:
        return None
    try:
        resets_at = datetime.fromisoformat(measured["resets_at"])
    except (KeyError, TypeError, ValueError):
        return None
    if resets_at.tzinfo is None:
        return None
    resets_at = resets_at.astimezone(UTC).replace(tzinfo=None)
    return resets_at if resets_at > now else None


async def current_readings(s: Any, accounts: list[str], capability: str, now: datetime) -> Readings:
    """The fresh measurements of these logins."""
    rows = (await s.scalars(select(AgentLoginStatusRow).where(
        AgentLoginStatusRow.provider == CAPABILITY_PROVIDER.get(capability),
        AgentLoginStatusRow.account_id.in_(accounts),
        AgentLoginStatusRow.logged_in.is_(True)))).all()
    found: dict[str, QuotaReading] = {}
    for row in rows:
        try:
            reading = current_reading(row, now)
        except TypeError:      # a stored time with a zone cannot be compared: no proof
            continue
        if reading is not None:
            found[row.account_id] = reading
    return Readings(found, now)
