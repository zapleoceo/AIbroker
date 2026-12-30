"""The `account` field of the executor capacity answer: which login, its plan, the quota windows
the broker has evidence for, and what is never returned."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert

from aibroker.agent.constants import AGENT_SCOPE
from aibroker.agent.executor_account import (
    AbsentWindow,
    ExecutorAccount,
    QuotaWindow,
    executor_account,
    executor_account_id,
    limit_window,
    public_plan,
)
from aibroker.agent.executor_profile import executor_profile_config
from aibroker.agent.runs import create_run
from aibroker.auth import generate_project_key, hash_project_key
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AgentLoginStatusRow, AgentRunEventRow, ProjectRow
from aibroker.main import app
from aibroker.routes import agent as agent_routes

NOW = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
WEEKLY = "You've hit your weekly limit · resets Oct 15, 8pm (UTC)"
SESSION = "You've hit your session limit · resets 8pm (UTC)"
BOTH, CODEX_ONLY, UNBOUND = 7, 8, 9


@pytest.fixture
def profile(monkeypatch):
    s = get_settings()
    for name, value in {
            "AGENT_EXECUTOR_ALLOW_FILE_REMOTES": True, "AGENT_EXECUTOR_SLOTS": 1,
            "AGENT_EXECUTOR_CLAUDE_PROJECT": "muai",
            "AGENT_EXECUTOR_REPOS": json.dumps({
                "muai": {"url": "file:///o/muai.git", "project_ids": [BOTH]},
                "aibroker": {"url": "file:///o/aibroker.git", "project_ids": [BOTH, CODEX_ONLY]}}),
    }.items():
        monkeypatch.setattr(s, name, value)
    return s


async def _project(pid: int) -> str:
    key = generate_project_key()
    async with get_session() as s:
        await s.execute(insert(ProjectRow).values(
            id=pid, name=f"ea_{pid}", project_key_hash=hash_project_key(key),
            project_key_prefix=key[:12], allowed_scopes=[AGENT_SCOPE], is_active=True, notes=""))
    return key


async def _login(provider: str = "claude-sub", account: str = "claude-2", **over) -> None:
    values = {"logged_in": True, "email": "someone@example.com", "detail": None,
              "plan": "max · someone@example.com's Organization",
              "checked_at": NOW, "changed_at": NOW - timedelta(days=30)} | over
    async with get_session() as s:
        s.add(AgentLoginStatusRow(provider=provider, account_id=account, **values))


async def _events(*events: tuple[str, timedelta, dict], capability: str = "agent:claude",
                  account: str = "claude-2") -> None:
    """One run of this pool with the given (type, age, payload) events."""
    await _project(BOTH)
    rid, _ = await create_run(
        project=SimpleNamespace(id=BOTH, total_request_cap=None), capability=capability, prompt="p",
        task_id="T", account_id=account, session_id=None, idempotency_key=None, wall_timeout_s=30,
        idle_timeout_s=30, allowed_tools=[])
    pool = {"pool_account_id": account, "pool_capability": capability}
    async with get_session() as s:
        for seq, (kind, age, payload) in enumerate(events, start=100):
            s.add(AgentRunEventRow(run_id=rid, seq=seq, ts=NOW - age, type=kind,
                                   payload=pool | payload))


def _failed(message: str, resets_in: timedelta) -> dict:
    return {"error_class": "quota_exhausted", "message": message,
            "reset_at": (NOW + resets_in).replace(tzinfo=UTC).isoformat()}


def _parked(message: str, resets_in: timedelta, reported: bool = True) -> dict:
    not_before = NOW + resets_in + timedelta(seconds=5)      # reset + the broker's own margin
    return {"not_before": not_before.replace(tzinfo=UTC).isoformat(), "attempt": 1,
            "reset_reported": reported, "reason": message}


def _iso(delta: timedelta) -> str:
    return (NOW + delta).replace(tzinfo=UTC).isoformat()


async def _account(capability: str = "agent:claude", project: int = BOTH) -> ExecutorAccount | None:
    return await executor_account(executor_profile_config(), capability, project, NOW)


# --- pure parts -----------------------------------------------------------------------


@pytest.mark.parametrize("stored, shown", [
    ("max · someone@example.com's Organization", "max"), ("pro", "pro"), ("max · Acme", "max"),
    ("someone@example.com", None), ("", None), (None, None)])
def test_the_plan_never_carries_the_organization_or_a_mailbox(stored, shown):
    assert public_plan(stored) == shown


@pytest.mark.parametrize("wording, window", [
    (WEEKLY, "week"), (SESSION, "5h"), ("5-hour limit reached ∙ resets 3pm (Europe/Kyiv)", "5h"),
    ("error: weekly limit reached", "week"),
    ("You've hit your opus limit · resets 8pm (UTC)", None),
    ("Opus weekly limit reached ∙ resets 8pm (UTC)", None),
    ("You've hit your weekly limit for Opus", None), ("Weekly limit reached for Opus", None),
    ("Opus: weekly limit reached", None), ("weekly limit reached (Opus)", None),
    ("You've hit your usage limit. Try again at Dec 23rd, 2026 10:40 AM.", None), ("", None)])
def test_only_wording_that_names_an_account_window_counts(wording, window):
    assert limit_window(wording) == window


def test_each_capability_has_its_one_login():
    assert executor_account_id("agent:claude") == "claude-2"
    assert executor_account_id("agent:codex") == "owner"
    assert executor_account_id("chat:fast") is None


# --- what the stored evidence says -------------------------------------------------------


async def test_a_limit_the_cli_reported_is_a_spent_window(profile):
    await _login()
    await _events(
        ("run.failed", timedelta(hours=9), _failed(WEEKLY, timedelta(days=3))),
        ("run.waiting_quota", timedelta(hours=1), _parked(SESSION, timedelta(hours=2))))
    assert await _account() == ExecutorAccount("claude-2", "max", [
        QuotaWindow("5h", 100.0, _iso(timedelta(hours=2)), _iso(-timedelta(hours=1))),
        QuotaWindow("week", 100.0, _iso(timedelta(days=3)), _iso(-timedelta(hours=9)))])


async def test_an_adopted_pause_is_not_a_new_measurement(profile):
    await _login()
    adopted = f"account claude-2 usage limit until x (CLI: {WEEKLY})"
    await _events(("run.failed", timedelta(hours=9), _failed(WEEKLY, timedelta(days=3))),
                  ("run.waiting_quota", timedelta(hours=1), _parked(adopted, timedelta(days=3))))
    account = await _account()
    assert [w.measured_at for w in account.quota_windows] == [_iso(-timedelta(hours=9))]


@pytest.mark.parametrize("event", [
    ("run.failed", timedelta(hours=9), _failed(WEEKLY, -timedelta(minutes=1))),     # reset passed
    ("run.waiting_quota", timedelta(hours=1), _parked(WEEKLY, timedelta(days=1), False)),  # a guess
    ("run.failed", timedelta(hours=1), _failed("usage limit reached", timedelta(hours=1))),
    ("run.failed", timedelta(days=5), _failed(WEEKLY, timedelta(days=1)))])        # an older login
async def test_no_window_without_current_evidence(profile, event):
    await _login(changed_at=NOW - timedelta(days=4))
    await _events(event)
    assert await _account() == ExecutorAccount("claude-2", "max", [], "not_measured")


async def test_a_run_completed_after_the_limit_disproves_it(profile):
    await _login()
    await _events(("run.failed", timedelta(hours=9), _failed(WEEKLY, timedelta(days=3))),
                  ("run.completed", timedelta(hours=1), {}))
    assert (await _account()).quota_windows == []


@pytest.mark.parametrize("login_age, shown", [(timedelta(days=30), True), (timedelta(hours=2), False)])
async def test_an_old_measurement_of_this_login_is_shown_with_its_time(profile, login_age, shown):
    at = NOW - timedelta(hours=5)
    await _login("codex-sub", "owner", plan="pro", changed_at=NOW - login_age, quota_reading={
        "measured_at": at.isoformat(),
        "windows": [{"window": "week", "percent_used": 47.0, "resets_at": _iso(timedelta(days=3))}]})
    assert (await _account("agent:codex")).quota_windows == (
        [QuotaWindow("week", 47.0, _iso(timedelta(days=3)), _iso(-timedelta(hours=5)))] if shown else [])


async def test_another_logins_limit_is_not_shown(profile):
    await _login()
    await _events(("run.failed", timedelta(hours=1), _failed(WEEKLY, timedelta(days=3))),
                  account="owner")
    assert (await _account()).quota_windows == []


@pytest.mark.parametrize("login", [
    None, {"logged_in": False}, {"checked_at": NOW - timedelta(minutes=21)}])
async def test_an_unconfirmed_login_shows_only_its_id(profile, login):
    if login is not None:
        await _login(**login)
    await _events(("run.failed", timedelta(hours=1), _failed(WEEKLY, timedelta(days=3))))
    assert await _account() == ExecutorAccount("claude-2", None, [], "login_unconfirmed")


async def test_a_codex_limit_message_names_no_window(profile):
    await _login("codex-sub", "owner", plan="plus")
    await _events(("run.failed", timedelta(hours=1), _failed(
        "You've hit your usage limit. Try again at Dec 23rd, 2026 10:40 AM.", timedelta(days=1))),
        capability="agent:codex", account="owner")
    assert await _account("agent:codex") == ExecutorAccount("owner", "plus", [], "not_measured")


def _measured(age: timedelta, *windows: tuple[str, float, timedelta]) -> dict:
    return {"measured_at": (NOW - age).isoformat(), "windows": [
        {"window": name, "percent_used": used, "resets_at": _iso(resets)}
        for name, used, resets in windows]}


async def test_the_measured_share_is_shown_for_both_clis(profile):
    reading = _measured(timedelta(minutes=9), ("5h", 37.0, timedelta(hours=2)),
                        ("week", 81.0, timedelta(days=3)))
    shown = [QuotaWindow("5h", 37.0, _iso(timedelta(hours=2)), _iso(-timedelta(minutes=9))),
             QuotaWindow("week", 81.0, _iso(timedelta(days=3)), _iso(-timedelta(minutes=9)))]
    await _login(quota_reading=reading)
    await _login("codex-sub", "owner", plan="pro", quota_reading=reading)
    await _project(BOTH)
    assert await _account() == ExecutorAccount("claude-2", "max", shown)
    assert await _account("agent:codex") == ExecutorAccount("owner", "pro", shown)


async def test_a_window_the_plan_does_not_have_is_said_so(profile):
    reading = _measured(timedelta(minutes=9), ("week", 75.0, timedelta(days=3)))
    reading["windows"].insert(0, {"window": "5h", "not_applicable": True})
    await _login("codex-sub", "owner", plan="pro", quota_reading=reading)
    await _project(BOTH)
    at = _iso(-timedelta(minutes=9))
    assert (await _account("agent:codex")).quota_windows == [
        AbsentWindow("5h", at), QuotaWindow("week", 75.0, _iso(timedelta(days=3)), at)]


async def test_an_absent_window_is_not_shown_alone(profile):
    reading = _measured(timedelta(minutes=9), ("week", 75.0, -timedelta(minutes=1)))
    reading["windows"].insert(0, {"window": "5h", "not_applicable": True})
    await _login(quota_reading=reading)
    assert await _account() == ExecutorAccount("claude-2", "max", [], "not_measured")


@pytest.mark.parametrize("reading, reason", [
    (None, "not_measured"), ({"windows": "x"}, "not_measured"),
    (_measured(timedelta(minutes=9), ("5h", 5.0, -timedelta(minutes=1))), "not_measured"),  # reset
    (_measured(timedelta(minutes=9)), "provider_no_data")])
async def test_an_empty_answer_says_why(profile, reading, reason):
    await _login(quota_reading=reading)
    assert await _account() == ExecutorAccount("claude-2", "max", [], reason)


async def test_a_measurement_of_the_previous_login_is_not_shown(profile):
    await _login(changed_at=NOW - timedelta(minutes=5), quota_reading=_measured(
        timedelta(minutes=9), ("week", 5.0, timedelta(days=3))))
    assert (await _account()).quota_unknown == "not_measured"


@pytest.mark.parametrize("hit_ago, share", [(5, 100.0), (30, 40.0)])
async def test_the_later_of_measurement_and_limit_message_wins(profile, hit_ago, share):
    await _login(quota_reading=_measured(timedelta(minutes=9), ("week", 40.0, timedelta(days=3))))
    await _events(("run.failed", timedelta(minutes=hit_ago), _failed(WEEKLY, timedelta(days=3))))
    assert [w.percent_used for w in (await _account()).quota_windows] == [share]


# --- who sees it -------------------------------------------------------------------------


async def test_a_project_sees_only_the_login_that_serves_its_repo(profile, monkeypatch):
    await _login()
    assert await _account("agent:claude", CODEX_ONLY) is None
    assert (await _account("agent:codex", CODEX_ONLY)).account_id == "owner"
    assert await _account("agent:codex", UNBOUND) is None
    monkeypatch.setattr(profile, "AGENT_EXECUTOR_CLAUDE_PROJECT", "")
    assert await _account("agent:claude") is None                      # the Claude executor is off


async def test_the_api_adds_the_account_without_the_mailbox(profile, monkeypatch):
    async def not_ready():
        return False

    monkeypatch.setattr(agent_routes, "claude_executor_ready", not_ready)
    await _login(checked_at=datetime.now(UTC).replace(tzinfo=None))
    keys = {pid: await _project(pid) for pid in (BOTH, CODEX_ONLY, UNBOUND)}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        async def get(pid):
            return await c.get("/v1/agent/executor/capacity", params={"capability": "agent:claude"},
                               headers={"X-Project-Key": keys[pid]})

        both = await get(BOTH)
        assert both.json() == {
            "profile": "agent-executor", "capability": "agent:claude", "enabled": False, "slots": 1,
            "in_flight": 0, "waiting_quota": 0, "free": 0, "projects": ["muai"],
            "account": {"account_id": "claude-2", "plan": "max", "quota_windows": [],
                        "quota_unknown": "not_measured"}}
        assert "@" not in both.text
        assert (await get(CODEX_ONLY)).json()["account"] is None
        assert (await get(UNBOUND)).status_code == 403
