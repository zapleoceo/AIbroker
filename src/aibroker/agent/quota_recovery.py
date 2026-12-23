"""Tells a usage limit that is over from one that still holds.

A limit message names a reset days ahead, but the provider may give the quota back earlier. The
login's worker measures the real usage every few minutes, so a measurement taken after the message
that shows the same window clearly below its limit ends the pause. docs/agent-runs.md.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import select

from aibroker.agent.account_choices import CAPABILITY_PROVIDER
from aibroker.agent.quota_reading import QuotaReading, current_reading
from aibroker.db.models import AgentLoginStatusRow

Window = Literal["5h", "week"]
# Above this the pause stays: the account would run into the limit again within a few runs.
RECOVERED_BELOW_PERCENT = 95.0

# Claude Code's wording for the two account-wide windows. A limit of one model ("hit your opus
# limit", "Opus weekly limit reached") is not an account window, so it names none.
_WINDOW = re.compile(r"\bhit your (weekly|session|5-hour) limit\b(?!\s+for\b)|"
                     r"(?:^|[.:]\s*)(weekly|5-hour) limit reached\b", re.I)


def limit_window(wording: str) -> Window | None:
    """The account window a CLI limit message names, or None when it names none."""
    found = _WINDOW.search(wording)
    if found is None:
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
        if reading is None or window is None or reading.measured_at <= reported_at:
            return False
        return any(_below_limit(measured, window, self.now) for measured in reading.windows)


def _below_limit(measured: dict[str, Any], window: Window, now: datetime) -> bool:
    return (measured["window"] == window and measured["percent_used"] < RECOVERED_BELOW_PERCENT
            and datetime.fromisoformat(measured["resets_at"]) > now.replace(tzinfo=UTC))


async def current_readings(s: Any, accounts: list[str], capability: str, now: datetime) -> Readings:
    """The fresh measurements of these logins."""
    rows = (await s.scalars(select(AgentLoginStatusRow).where(
        AgentLoginStatusRow.provider == CAPABILITY_PROVIDER.get(capability),
        AgentLoginStatusRow.account_id.in_(accounts),
        AgentLoginStatusRow.logged_in.is_(True)))).all()
    found = {row.account_id: reading for row in rows
             if (reading := current_reading(row, now)) is not None}
    return Readings(found, now)
