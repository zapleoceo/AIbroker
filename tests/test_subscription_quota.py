"""How a subscription worker measures its quota windows: the CLI answers, and what is stored."""
from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from aibroker.agent import quota_probe, quota_reading
from aibroker.agent.lock import session_lock
from aibroker.agent.login_identity import LoginReport
from aibroker.agent.login_status import record_status
from aibroker.db import get_session
from aibroker.db.models import AgentLoginStatusRow

_REAL_EXEC = asyncio.create_subprocess_exec
RESET = 1_798_000_000
RESET_ISO = datetime.fromtimestamp(RESET, UTC).isoformat()
WINDOWS = [{"window": "week", "percent_used": 81.0, "resets_at": RESET_ISO}]
ABSENT = {"window": "5h", "not_applicable": True}


def _codex(primary: Any, secondary: Any = None) -> dict[str, Any]:
    return {"primary": primary, "secondary": secondary}


def _bucket(used: Any, minutes: Any, resets: Any = RESET) -> dict[str, Any]:
    return {"usedPercent": used, "windowDurationMins": minutes, "resetsAt": resets}


def test_codex_windows_are_told_apart_by_their_length() -> None:
    limits = _codex(_bucket(81, 10080), _bucket(12, 300))
    assert quota_probe.parse_codex_limits({"rateLimits": limits}) == [
        {"window": "5h", "percent_used": 12.0, "resets_at": RESET_ISO}, *WINDOWS]


def test_codex_prefers_its_own_limit_over_another_one() -> None:
    assert quota_probe.parse_codex_limits({
        "rateLimits": _codex(_bucket(3, 10080)),
        "rateLimitsByLimitId": {"other": _codex(_bucket(5, 10080)),
                                "codex": _codex(_bucket(81, 10080))}}) == [ABSENT, *WINDOWS]


@pytest.mark.parametrize("limits", [
    {"primary": _bucket(81, 10080)},                                   # no second key at all
    _codex(_bucket(81, 10080), _bucket(0, 300, None)),                 # a 5-hour window not started
    _codex(_bucket(81, 10080), _bucket(5, 60))])
def test_only_an_explicit_null_says_there_is_no_five_hour_window(limits) -> None:
    assert quota_probe.parse_codex_limits({"rateLimits": limits}) == WINDOWS


@pytest.mark.parametrize("bucket", [
    None, _bucket(5, 60), _bucket(5, None), _bucket("5", 300), _bucket(True, 300),
    _bucket(-1, 300), _bucket(5, 300, None), _bucket(5, 300, "soon")])
def test_an_unusable_codex_window_is_left_out(bucket) -> None:
    assert quota_probe.parse_codex_limits({"rateLimits": _codex(bucket)}) == []


def test_an_answer_without_limits_is_not_a_measurement() -> None:
    assert quota_probe.parse_codex_limits({}) is None
    assert quota_probe.parse_claude_usage({"rate_limits_available": True,
                                           "rate_limits": None}) is None
    assert quota_probe.parse_claude_usage({"rate_limits_available": False,
                                           "rate_limits": None}) == []


def test_claude_windows_without_a_reset_or_of_one_model_are_left_out() -> None:
    week = {"utilization": 81, "resets_at": RESET_ISO}
    assert quota_probe.parse_claude_usage({"rate_limits_available": True, "rate_limits": {
        "five_hour": {"utilization": 0, "resets_at": None}, "seven_day": week,
        "seven_day_opus": {"utilization": 99, "resets_at": RESET_ISO}}}) == WINDOWS


def _fake_exec(monkeypatch: pytest.MonkeyPatch, script: str) -> list[list[str]]:
    seen: list[list[str]] = []

    async def fake(*argv: str, **kw: Any) -> asyncio.subprocess.Process:
        seen.append(list(argv))
        kw.pop("start_new_session", None)
        kw["cwd"] = None
        return await _REAL_EXEC(sys.executable, "-c", script, *argv[1:], **kw)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake)
    return seen


_CODEX_CLI = f"""import sys, json
for raw in sys.stdin:
    m = json.loads(raw)
    if m['method'] == 'initialize': result = {{}}
    elif m['method'] == 'account/rateLimits/read':
        result = {{'rateLimits': {json.dumps(_codex(_bucket(81, 10080))).replace('null', 'None')}}}
    elif m['method'] == 'initialized': continue
    else: sys.exit(3)
    print(json.dumps({{'id': m['id'], 'result': result}}), flush=True)
"""
# exits with an error on anything that would start a turn
_CLAUDE_CLI = f"""import sys, json
for raw in sys.stdin:
    m = json.loads(raw)
    if m['type'] != 'control_request': sys.exit(3)
    answer = {{}}
    if m['request']['subtype'] == 'get_usage':
        answer = {{'rate_limits_available': True, 'rate_limits': {{'seven_day': {{
            'utilization': 81, 'resets_at': '{RESET_ISO}'}}}}}}
    print(json.dumps({{'type': 'system', 'subtype': 'init'}}), flush=True)
    print(json.dumps({{'type': 'control_response', 'response': {{'subtype': 'success',
          'request_id': m['request_id'], 'response': answer}}}}), flush=True)
"""


async def test_both_clis_are_asked_without_a_prompt(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    seen = _fake_exec(monkeypatch, _CODEX_CLI)
    assert await quota_probe.probe_quota("codex-sub") == [ABSENT, *WINDOWS]
    assert seen[0][:2] == ["codex", "app-server"]
    seen = _fake_exec(monkeypatch, _CLAUDE_CLI)
    assert await quota_probe.probe_quota("claude-sub") == WINDOWS
    assert seen[0][:2] == ["claude", "-p"]


async def test_a_silent_or_hanging_cli_is_no_measurement(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(quota_probe, "QUOTA_TIMEOUT_S", 1.0)
    for script in ("import sys", "import time;time.sleep(30)"):
        _fake_exec(monkeypatch, script)
        assert await quota_probe.probe_quota("codex-sub") is None
        assert await quota_probe.probe_quota("claude-sub") is None


async def _row() -> AgentLoginStatusRow:
    async with get_session() as s:
        row = await s.get(AgentLoginStatusRow, ("claude-sub", "claude-2"))
        assert row is not None
        return row


def _answers(monkeypatch, *answers: Any) -> list[str]:
    asked: list[str] = []
    left = list(answers)

    async def fake(provider: str) -> Any:
        asked.append(provider)
        return left.pop(0)

    monkeypatch.setattr(quota_reading, "probe_quota", fake)
    return asked


async def test_a_measurement_is_stored_and_not_repeated_at_once(monkeypatch) -> None:
    asked = _answers(monkeypatch, None, WINDOWS)
    await quota_reading.refresh_quota("claude-sub", "claude-2")          # no login row yet
    assert asked == []
    await record_status("claude-sub", "claude-2", LoginReport(True, "a@b.c", "max"))
    await quota_reading.refresh_quota("claude-sub", "claude-2")          # the CLI did not answer
    assert (await _row()).quota_reading is None
    await quota_reading.refresh_quota("claude-sub", "claude-2")
    await quota_reading.refresh_quota("claude-sub", "claude-2")          # still recent
    assert asked == ["claude-sub"] * 2
    row = await _row()
    now = datetime.now(UTC).replace(tzinfo=None)
    assert quota_reading.current_reading(row, now).windows == WINDOWS
    assert quota_reading.current_reading(row, now + timedelta(minutes=61)) is None


async def test_a_busy_login_lock_is_told_apart_from_a_finished_look(monkeypatch) -> None:
    asked = _answers(monkeypatch, WINDOWS)
    await record_status("codex-sub", "owner", LoginReport(True, "a@b.c", "pro"))
    async with session_lock("__codex_auth__", "refresh", 7) as run:
        assert run is not None
        assert await quota_reading.refresh_quota("codex-sub", "owner") is False
    assert asked == []
    assert await quota_reading.refresh_quota("codex-sub", "owner") is True
    assert await quota_reading.refresh_quota("codex-sub", "owner") is True    # still recent
    assert asked == ["codex-sub"]


async def test_another_mailbox_drops_the_measurement(monkeypatch) -> None:
    _answers(monkeypatch, WINDOWS)
    await record_status("claude-sub", "claude-2", LoginReport(True, "a@b.c", "max"))
    await quota_reading.refresh_quota("claude-sub", "claude-2")
    await record_status("claude-sub", "claude-2", LoginReport(True, "a@b.c", "max"))
    assert (await _row()).quota_reading is not None
    await record_status("claude-sub", "claude-2", LoginReport(True, "c@d.e", "max"))
    assert (await _row()).quota_reading is None
