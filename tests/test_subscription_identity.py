"""One real subscription behind two logins gets one fingerprint, and nothing tells whose it is."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from aibroker.agent import quota_reading
from aibroker.agent.executor_account import ExecutorAccount, _account
from aibroker.agent.login_identity import LoginReport
from aibroker.agent.login_status import record_status
from aibroker.agent.quota_reading import QuotaReading, stored_reading
from aibroker.agent.subscription_identity import account_fingerprint, read_subject
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AgentLoginStatusRow

ACCOUNT, ORG, OTHER = (f"{n}2345678-1234-4234-8234-123456789abc" for n in (1, 2, 3))
NIL = "00000000-0000-0000-0000-000000000000"
WINDOWS = [{"window": "week", "percent_used": 81.0, "resets_at": "2027-01-01T00:00:00+00:00"}]


def _claude(home: Path, account: Any = ACCOUNT, org: Any = ORG) -> dict[str, str]:
    home.mkdir(exist_ok=True)
    (home / ".claude.json").write_text(json.dumps({"oauthAccount": {
        "accountUuid": account, "organizationUuid": org, "emailAddress": "a@b.c"}}))
    return {"CLAUDE_CONFIG_DIR": str(home)}


def _codex(home: Path, account: Any = ACCOUNT) -> dict[str, str]:
    home.mkdir(exist_ok=True)
    (home / "auth.json").write_text(json.dumps({"tokens": {
        "account_id": account, "access_token": "CANARY"}}))
    return {"CODEX_HOME": str(home)}


def test_two_logins_of_one_subscription_match_and_others_do_not(tmp_path) -> None:
    owner = read_subject("claude-sub", _claude(tmp_path / "owner"))
    assert owner is not None
    assert owner == read_subject("claude-sub", _claude(tmp_path / "second", ACCOUNT.upper()))
    codex = read_subject("codex-sub", _codex(tmp_path / "codex"))
    others = {read_subject("claude-sub", _claude(tmp_path / "a", OTHER)),
              read_subject("claude-sub", _claude(tmp_path / "b", ACCOUNT, OTHER)), codex}
    assert len(others | {owner}) == 4 and None not in others


@pytest.mark.parametrize("bad", [None, "", 7, "someone@example.com", NIL])
def test_an_id_that_is_no_uuid_gives_nothing(tmp_path, bad) -> None:
    assert read_subject("claude-sub", _claude(tmp_path / "a", bad)) is None
    assert read_subject("claude-sub", _claude(tmp_path / "b", ACCOUNT, bad)) is None
    assert read_subject("codex-sub", _codex(tmp_path / "c", bad)) is None


@pytest.mark.parametrize("text", [None, "", "{", "[]", "{}", '{"oauthAccount": 5}', b"\xff\xfe"])
def test_a_missing_or_unreadable_file_gives_nothing(tmp_path, text) -> None:
    if text is not None:
        (tmp_path / ".claude.json").write_bytes(text if isinstance(text, bytes) else text.encode())
    assert read_subject("claude-sub", {"CLAUDE_CONFIG_DIR": str(tmp_path)}) is None
    assert read_subject("claude-sub", {}) is None
    assert read_subject("other", {"CLAUDE_CONFIG_DIR": str(tmp_path)}) is None


def test_the_fingerprint_is_short_keyed_and_not_the_stored_digest(tmp_path, monkeypatch) -> None:
    subject = read_subject("claude-sub", _claude(tmp_path))
    assert subject is not None
    shown = account_fingerprint(subject)
    assert len(shown) == 16 and int(shown, 16) >= 0 and shown not in subject
    monkeypatch.setattr(get_settings(), "TOKEN_SECRET", "another-secret-of-the-server")
    assert account_fingerprint(subject) != shown


def test_the_answer_omits_an_unknown_fingerprint() -> None:
    now = datetime(2026, 12, 24)
    known = _account("owner", "max", [], QuotaReading(now, [], "ab" * 32)).as_dict()
    assert known["account_fingerprint"] == account_fingerprint("ab" * 32)
    for reading in (None, QuotaReading(now, [])):
        assert "account_fingerprint" not in _account("owner", "max", [], reading).as_dict()
    assert "account_fingerprint" not in ExecutorAccount("owner", None, []).as_dict()


async def _measure(monkeypatch, *, meanwhile: Any = None) -> AgentLoginStatusRow:
    async def probe(provider: str) -> list[dict[str, Any]]:
        if meanwhile is not None:
            meanwhile()
        return WINDOWS

    monkeypatch.setattr(quota_reading, "probe_quota", probe)
    await record_status("claude-sub", "claude-2", LoginReport(True, "a@b.c", "max"))
    await quota_reading.refresh_quota("claude-sub", "claude-2")
    async with get_session() as s:
        row = await s.get(AgentLoginStatusRow, ("claude-sub", "claude-2"))
        assert row is not None
        return row


async def test_the_measurement_keeps_the_digest_and_no_id(monkeypatch, tmp_path, caplog) -> None:
    env = _claude(tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    row = await _measure(monkeypatch)
    reading = stored_reading(row)
    assert reading is not None and reading.subject == read_subject("claude-sub", env)
    assert reading.measured_at - datetime.now(UTC).replace(tzinfo=None) < timedelta(minutes=1)
    for secret in (ACCOUNT, ORG):
        assert secret not in json.dumps(row.quota_reading) and secret not in caplog.text


async def test_a_login_swapped_during_the_measurement_is_unknown(monkeypatch, tmp_path) -> None:
    _claude(tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    row = await _measure(monkeypatch, meanwhile=lambda: _claude(tmp_path, OTHER))
    assert row.quota_reading is not None and "subject" not in row.quota_reading
