"""A usage-limit pause ends when a later measurement shows the quota is back."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import insert

from aibroker.agent.accounts import quota_resets, reported_pause
from aibroker.agent.constants import AGENT_SCOPE
from aibroker.agent.runs import create_run
from aibroker.auth import generate_project_key, hash_project_key
from aibroker.db import get_session
from aibroker.db.models import AgentLoginStatusRow, AgentRunEventRow, ProjectRow

NOW = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
RESET = NOW + timedelta(days=2)
WEEKLY = "You've hit your weekly limit · resets Dec 24, 8pm (UTC)"
ADOPTED = f"account owner usage limit until 2026-12-24T20:00:00+00:00 (CLI: {WEEKLY})"
PROJECT = 9871


def _iso(at: datetime) -> str:
    return at.replace(tzinfo=UTC).isoformat()


async def _event(payload: dict, *, kind: str = "run.failed", capability: str = "agent:claude",
                 age: timedelta = timedelta(hours=9)) -> None:
    key = generate_project_key()
    async with get_session() as s:
        await s.execute(insert(ProjectRow).values(
            id=PROJECT, name="qr", project_key_hash=hash_project_key(key),
            project_key_prefix=key[:12], allowed_scopes=[AGENT_SCOPE], is_active=True, notes=""))
    rid, _ = await create_run(
        project=SimpleNamespace(id=PROJECT, total_request_cap=None), capability=capability,
        prompt="p", task_id="T", account_id="owner", session_id=None, idempotency_key=None,
        wall_timeout_s=30, idle_timeout_s=30, allowed_tools=[])
    async with get_session() as s:
        s.add(AgentRunEventRow(run_id=rid, seq=100, ts=NOW - age, type=kind, payload={
            "pool_account_id": "owner", "pool_capability": capability} | payload))


async def _reading(percent: float, *, age: timedelta = timedelta(minutes=5), window: str = "week",
                   provider: str = "claude-sub", **over) -> None:
    values = {"logged_in": True, "checked_at": NOW, "changed_at": NOW - timedelta(days=30)} | over
    async with get_session() as s:
        s.add(AgentLoginStatusRow(
            provider=provider, account_id="owner", quota_reading={
                "measured_at": (NOW - age).isoformat(),
                "windows": [{"window": window, "percent_used": percent, "resets_at": _iso(RESET)}]},
            **values))


def _failed(message: str) -> dict:
    return {"error_class": "quota_exhausted", "message": message, "reset_at": _iso(RESET)}


async def _paused(capability: str = "agent:claude") -> bool:
    in_selection = "owner" in await quota_resets(["owner"], capability, NOW)
    before_a_run = await reported_pause("owner", capability, NOW) is not None
    assert in_selection == before_a_run      # both readers must agree
    return in_selection


@pytest.mark.parametrize("message", [WEEKLY, ADOPTED])
async def test_quota_given_back_early_ends_the_pause(message):
    await _event(_failed(message))
    assert await _paused()
    await _reading(39.0)
    assert not await _paused()


async def test_a_parked_run_does_not_hold_the_account_either():
    await _event({"not_before": _iso(RESET + timedelta(seconds=5)), "reset_reported": True,
                  "reason": WEEKLY}, kind="run.waiting_quota")
    await _reading(39.0)
    assert not await _paused()


@pytest.mark.parametrize("message, reading", [
    (WEEKLY, {"percent": 100.0}),                                       # still spent
    (WEEKLY, {"percent": 95.0}),                                        # about to be spent
    (WEEKLY, {"percent": 39.0, "age": timedelta(hours=10)}),            # older than the message
    (WEEKLY, {"percent": 39.0, "window": "5h"}),                        # another window
    (WEEKLY, {"percent": 39.0, "logged_in": False}),                    # nobody is signed in
    ("You've hit your opus limit · resets 8pm (UTC)", {"percent": 39.0}),   # one model's limit
])
async def test_the_pause_stays_without_proof(message, reading):
    await _event(_failed(message))
    await _reading(**reading)
    assert await _paused()


async def test_a_stale_measurement_proves_nothing():
    await _event(_failed(WEEKLY), age=timedelta(hours=9))
    await _reading(39.0, age=timedelta(hours=2))
    assert await _paused()


async def test_a_codex_limit_names_no_window_and_stays():
    await _event(_failed("You've hit your usage limit. Try again later."), capability="agent:codex")
    await _reading(39.0, provider="codex-sub")
    assert await _paused("agent:codex")


async def test_another_accounts_measurement_does_not_count():
    await _event(_failed(WEEKLY))
    async with get_session() as s:
        s.add(AgentLoginStatusRow(
            provider="claude-sub", account_id="claude-2", logged_in=True, checked_at=NOW,
            changed_at=NOW - timedelta(days=30), quota_reading={
                "measured_at": NOW.isoformat(),
                "windows": [{"window": "week", "percent_used": 1.0, "resets_at": _iso(RESET)}]}))
    assert await _paused()


_GOOD = {"window": "week", "percent_used": 39.0, "resets_at": _iso(RESET)}


@pytest.mark.parametrize("stored", [
    {"measured_at": (NOW + timedelta(hours=1)).isoformat(), "windows": [_GOOD]},   # from the future
    {"measured_at": _iso(NOW), "windows": [_GOOD]},                                # not naive UTC
    {"measured_at": "yesterday", "windows": [_GOOD]},
    {"measured_at": NOW.isoformat(), "windows": "week"},
    {"measured_at": NOW.isoformat(), "windows": [None]},
    {"measured_at": NOW.isoformat(), "windows": [{"window": "week"}]},
    {"measured_at": NOW.isoformat(), "windows": [_GOOD | {"percent_used": None}]},
    {"measured_at": NOW.isoformat(), "windows": [_GOOD | {"percent_used": "39"}]},
    {"measured_at": NOW.isoformat(), "windows": [_GOOD | {"percent_used": -1}]},
    {"measured_at": NOW.isoformat(), "windows": [_GOOD | {"resets_at": "soon"}]},
    {"measured_at": NOW.isoformat(), "windows": [_GOOD | {"resets_at": RESET.isoformat()}]},
    {"measured_at": NOW.isoformat(), "windows": [_GOOD | {"resets_at": _iso(NOW - timedelta(hours=1))}]},
])
async def test_broken_measurements_keep_the_pause_and_raise_nothing(stored):
    await _event(_failed(WEEKLY))
    async with get_session() as s:
        s.add(AgentLoginStatusRow(provider="claude-sub", account_id="owner", logged_in=True,
                                  checked_at=NOW, changed_at=NOW - timedelta(days=30),
                                  quota_reading=stored))
    assert await _paused()
