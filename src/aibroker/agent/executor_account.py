"""The subscription login behind one agent-executor capability, for the capacity answer: account
id, plan, a fingerprint of the real subscription and the quota windows its worker measured or a limit
message proved. Never the mailbox, the provider's account id or a credential."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import func, select

from aibroker.agent.account_choices import ACCOUNT_CHOICES, CAPABILITY_PROVIDER, OPENCODE
from aibroker.agent.accounts import ConfirmedLimit, confirmed_limits
from aibroker.agent.executor_profile import CLAUDE_EXECUTOR_ACCOUNT, ExecutorProfileConfig
from aibroker.agent.login_status import STALE_AFTER
from aibroker.agent.quota_reading import QuotaReading, last_reading
from aibroker.agent.quota_recovery import Window, limit_window
from aibroker.agent.subscription_identity import account_fingerprint
from aibroker.db import get_session
from aibroker.db.models import AgentLoginStatusRow, AgentRunEventRow, AgentRunRow

# Why quota_windows is empty; shown to the owner by Office.
QuotaUnknown = Literal["login_unconfirmed", "not_measured", "provider_no_data"]


@dataclass(frozen=True)
class QuotaWindow:
    window: Window
    percent_used: float
    resets_at: str
    measured_at: str


@dataclass(frozen=True)
class AbsentWindow:
    """The provider's own answer says this login has no such window."""
    window: Window
    measured_at: str
    not_applicable: bool = True


@dataclass(frozen=True)
class ExecutorAccount:
    account_id: str
    plan: str | None
    quota_windows: list[QuotaWindow | AbsentWindow]
    quota_unknown: QuotaUnknown | None = None
    #: equal for two logins of one real subscription; None = not known, and the API omits the field
    account_fingerprint: str | None = None

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if self.account_fingerprint is None:
            del data["account_fingerprint"]
        return data


def executor_account_id(capability: str) -> str | None:
    """The one login the executor worker of this capability is signed in with."""
    if capability == "agent:claude":
        return CLAUDE_EXECUTOR_ACCOUNT
    if capability == "agent:opencode":
        return OPENCODE.account_id
    provider = CAPABILITY_PROVIDER.get(capability)
    ids = [choice.account_id for choice in ACCOUNT_CHOICES if choice.provider == provider]
    return ids[0] if len(ids) == 1 else None


def public_plan(plan: str | None) -> str | None:
    """The plan word only. Claude's stored plan is "<plan> · <organization>", and a personal
    organization is named after the mailbox."""
    word = (plan or "").split("·", 1)[0].strip()
    return word if word and "@" not in word else None


def _iso(at: datetime) -> str:
    return at.replace(tzinfo=UTC).isoformat()


def spent_windows(limits: list[ConfirmedLimit], since: datetime) -> list[QuotaWindow]:
    """One entry per window whose limit was hit after `since`, from its newest message:
    a limit message says that the window is spent, so the value is always 100."""
    newest: dict[Window, ConfirmedLimit] = {}
    for limit in limits:
        # an adopted pause repeats another run's message later: it is not a new measurement
        window = None if limit.adopted else limit_window(limit.wording)
        if window is not None and limit.reported_at > since and (
                window not in newest or limit.reported_at > newest[window].reported_at):
            newest[window] = limit
    return [QuotaWindow(window, 100.0, _iso(limit.resets_at), _iso(limit.reported_at))
            for window, limit in sorted(newest.items())]


def measured_windows(reading: QuotaReading | None,
                     now: datetime) -> list[QuotaWindow | AbsentWindow]:
    """The measured windows that have not reset since: past the reset the share is unknown.
    A window the plan does not have is named only next to such a measurement."""
    if reading is None:
        return []
    at = _iso(reading.measured_at)
    windows = [QuotaWindow(w["window"], w["percent_used"], w["resets_at"], at)
               for w in reading.windows if not w.get("not_applicable")]
    live = [w for w in windows if datetime.fromisoformat(w.resets_at) > now.replace(tzinfo=UTC)]
    absent = [AbsentWindow(w["window"], at) for w in reading.windows if w.get("not_applicable")]
    return sorted([*live, *absent], key=lambda w: w.window) if live else []


def newest_windows(
        windows: list[QuotaWindow | AbsentWindow]) -> list[QuotaWindow | AbsentWindow]:
    """One entry per window, the one measured last."""
    newest: dict[Window, QuotaWindow | AbsentWindow] = {}
    for w in windows:
        old = newest.get(w.window)
        if old is None or (datetime.fromisoformat(w.measured_at)
                           > datetime.fromisoformat(old.measured_at)):
            newest[w.window] = w
    return [newest[name] for name in sorted(newest)]


def _account(account_id: str, plan: str | None, windows: list[QuotaWindow | AbsentWindow],
             reading: QuotaReading | None) -> ExecutorAccount:
    known = reading.subject if reading is not None else None
    fingerprint = account_fingerprint(known) if known else None
    if windows:
        return ExecutorAccount(account_id, plan, windows, None, fingerprint)
    empty = reading is not None and not reading.windows
    return ExecutorAccount(account_id, plan, [], "provider_no_data" if empty else "not_measured",
                           fingerprint)


async def executor_account(cfg: ExecutorProfileConfig, capability: str, project_id: int,
                           now: datetime | None = None) -> ExecutorAccount | None:
    """None unless the executor serves this capability for a repo of THIS project. Plan and
    windows need a login its worker confirmed within STALE_AFTER; a window also has to be newer
    than that login. A limit message counts next to the measurement (the later one wins) unless a
    run completed after it (a run that worked disproves it)."""
    account_id = executor_account_id(capability)
    if (account_id is None or not cfg.enabled_for(capability)
            or not any(cfg.serves(capability, key) for key in cfg.keys_of(project_id))):
        return None
    now = now or datetime.now(UTC).replace(tzinfo=None)
    async with get_session() as s:
        provider = OPENCODE.provider if capability == "agent:opencode" else CAPABILITY_PROVIDER[capability]
        row = await s.get(AgentLoginStatusRow, (provider, account_id))
        if row is None or not row.logged_in or now - row.checked_at > STALE_AFTER:
            return ExecutorAccount(account_id, None, [], "login_unconfirmed")
        plan, since = public_plan(row.plan), row.changed_at
        reading = last_reading(row)      # an old one goes with its `measured_at`: the reader judges
        measured = measured_windows(reading, now)
        if capability != "agent:claude":   # Codex's limit message never says which window it is
            return _account(account_id, plan, measured, reading)
        worked = (await s.execute(
            select(func.max(AgentRunEventRow.ts))
            .join(AgentRunRow, AgentRunRow.run_id == AgentRunEventRow.run_id)
            .where(AgentRunRow.account_id == account_id, AgentRunRow.capability == capability,
                   AgentRunEventRow.type == "run.completed",
                   AgentRunEventRow.ts > since))).scalar_one_or_none()
    limits = await confirmed_limits(account_id, capability, now)
    return _account(account_id, plan, newest_windows(
        measured + spent_windows(limits, worked or since)), reading)
