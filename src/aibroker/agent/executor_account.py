"""The subscription login behind one agent-executor capability, for the capacity answer: account
id, plan and the quota windows the broker has evidence for. Never the mailbox or a credential."""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import func, select

from aibroker.agent.account_choices import ACCOUNT_CHOICES, CAPABILITY_PROVIDER
from aibroker.agent.accounts import ConfirmedLimit, confirmed_limits
from aibroker.agent.executor_profile import CLAUDE_EXECUTOR_ACCOUNT, ExecutorProfileConfig
from aibroker.agent.login_status import STALE_AFTER
from aibroker.db import get_session
from aibroker.db.models import AgentLoginStatusRow, AgentRunEventRow, AgentRunRow

Window = Literal["5h", "week"]

# Claude Code's wording for the two account-wide windows. A limit of one model ("hit your opus
# limit", "Opus weekly limit reached") is not an account window, so it names none.
_WINDOW = re.compile(r"\bhit your (weekly|session|5-hour) limit\b(?!\s+for\b)|"
                     r"(?:^|[.:]\s*)(weekly|5-hour) limit reached\b", re.I)


@dataclass(frozen=True)
class QuotaWindow:
    window: Window
    percent_used: float
    resets_at: str
    measured_at: str


@dataclass(frozen=True)
class ExecutorAccount:
    account_id: str
    plan: str | None
    quota_windows: list[QuotaWindow]

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def executor_account_id(capability: str) -> str | None:
    """The one login the executor worker of this capability is signed in with."""
    if capability == "agent:claude":
        return CLAUDE_EXECUTOR_ACCOUNT
    provider = CAPABILITY_PROVIDER.get(capability)
    ids = [choice.account_id for choice in ACCOUNT_CHOICES if choice.provider == provider]
    return ids[0] if len(ids) == 1 else None


def public_plan(plan: str | None) -> str | None:
    """The plan word only. Claude's stored plan is "<plan> · <organization>", and a personal
    organization is named after the mailbox."""
    word = (plan or "").split("·", 1)[0].strip()
    return word if word and "@" not in word else None


def limit_window(wording: str) -> Window | None:
    """The account window a CLI limit message names, or None when it names none."""
    found = _WINDOW.search(wording)
    if found is None:
        return None
    return "week" if (found[1] or found[2]).lower() == "weekly" else "5h"


def _iso(at: datetime) -> str:
    return at.replace(tzinfo=UTC).isoformat()


def spent_windows(limits: list[ConfirmedLimit], since: datetime) -> list[QuotaWindow]:
    """One entry per window whose limit was hit after `since`, from its newest message. The CLIs
    report no percentage before the limit, so 100 is the only value known here."""
    newest: dict[Window, ConfirmedLimit] = {}
    for limit in limits:
        # an adopted pause repeats another run's message later: it is not a new measurement
        window = None if limit.adopted else limit_window(limit.wording)
        if window is not None and limit.reported_at > since and (
                window not in newest or limit.reported_at > newest[window].reported_at):
            newest[window] = limit
    return [QuotaWindow(window, 100.0, _iso(limit.resets_at), _iso(limit.reported_at))
            for window, limit in sorted(newest.items())]


async def executor_account(cfg: ExecutorProfileConfig, capability: str, project_id: int,
                           now: datetime | None = None) -> ExecutorAccount | None:
    """None unless the executor serves this capability for a repo of THIS project. Plan and
    windows need a login its worker confirmed within STALE_AFTER; a window also has to be newer
    than that login and than the last completed run on it (a run that worked disproves it)."""
    account_id = executor_account_id(capability)
    if (account_id is None or not cfg.enabled_for(capability)
            or not any(cfg.serves(capability, key) for key in cfg.keys_of(project_id))):
        return None
    now = now or datetime.now(UTC).replace(tzinfo=None)
    async with get_session() as s:
        row = await s.get(AgentLoginStatusRow, (CAPABILITY_PROVIDER[capability], account_id))
        if row is None or not row.logged_in or now - row.checked_at > STALE_AFTER:
            return ExecutorAccount(account_id, None, [])
        plan, since = public_plan(row.plan), row.changed_at
        if capability != "agent:claude":   # Codex's limit message never says which window it is
            return ExecutorAccount(account_id, plan, [])
        worked = (await s.execute(
            select(func.max(AgentRunEventRow.ts))
            .join(AgentRunRow, AgentRunRow.run_id == AgentRunEventRow.run_id)
            .where(AgentRunRow.account_id == account_id, AgentRunRow.capability == capability,
                   AgentRunEventRow.type == "run.completed",
                   AgentRunEventRow.ts > since))).scalar_one_or_none()
    limits = await confirmed_limits(account_id, capability, now)
    return ExecutorAccount(account_id, plan, spent_windows(limits, worked or since))
