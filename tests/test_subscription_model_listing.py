"""How a subscription worker reads which models its login offers: no turn, no effect on routing."""
from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

from aibroker.agent import model_listing
from aibroker.agent.login_identity import LoginReport
from aibroker.agent.login_status import current_model_proof, record_status, stored_listing
from aibroker.db import get_session
from aibroker.db.models import AgentLoginStatusRow
from aibroker.providers.subscriptions import subscription_models, verified_subscription_ids

LOGIN = ("claude-sub", "claude-2")
# The entry shape Claude Code 2.1.322 answers with; it exits on anything that would start a turn.
_CLAUDE_CLI = """import sys, json
for raw in sys.stdin:
    m = json.loads(raw)
    if m['type'] != 'control_request' or m['request']['subtype'] != 'initialize': sys.exit(3)
    models = [{'value': 'default', 'resolvedModel': 'claude-opus-5-5'},
              {'value': 'opus', 'resolvedModel': 'claude-opus-5-5[1m]'},
              {'value': 'claude-haiku-4-5-20251001', 'resolvedModel': 'claude-haiku-4-5-20251001'}]
    print(json.dumps({'type': 'control_response', 'response': {'subtype': 'success',
          'request_id': m['request_id'], 'response': {'models': models}}}), flush=True)
"""


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def _row() -> AgentLoginStatusRow:
    async with get_session() as db:
        row = await db.get(AgentLoginStatusRow, LOGIN)
        assert row is not None
        return row


def _fake_cli(monkeypatch: pytest.MonkeyPatch, script: str) -> list[list[str]]:
    real, seen = asyncio.create_subprocess_exec, []

    async def fake(*argv: str, **kw: Any) -> asyncio.subprocess.Process:
        seen.append(list(argv))
        kw.pop("start_new_session", None)
        kw["cwd"] = None
        return await real(sys.executable, "-c", script, *argv[1:], **kw)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake)
    return seen


async def test_claude_lists_exact_models_without_a_prompt(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    seen = _fake_cli(monkeypatch, _CLAUDE_CLI)
    assert await model_listing.probe_models("claude-sub") == (
        "claude-haiku-4-5-20251001", "claude-opus-5-5")
    assert len(seen) == 1 and not any(arg.startswith("--model") for arg in seen[0])


@pytest.mark.parametrize("answer", [
    {}, {"models": None}, {"models": "claude-opus-5-5"}, {"models": [None, 7, {}]},
    {"models": [{"value": "opus"}, {"resolvedModel": 5}, {"resolvedModel": "opus"},
                {"resolvedModel": "claude-opus-5-5 \n"}, {"resolvedModel": "gpt-6-sol"}]}])
def test_an_alias_or_a_broken_entry_is_never_a_model(answer) -> None:
    assert model_listing.parse_claude_models(answer) == ()


async def test_a_cli_without_an_answer_gives_no_list(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(model_listing, "LISTING_TIMEOUT_S", 1.0)
    for script in ("import sys", "import time;time.sleep(30)"):
        _fake_cli(monkeypatch, script)
        assert await model_listing.probe_models("claude-sub") == ()
    monkeypatch.setattr(model_listing, "probe_codex_models", AsyncMock(return_value=None))
    assert await model_listing.probe_models("codex-sub") == ()


async def test_the_list_is_kept_with_its_date_and_never_touches_routing(monkeypatch) -> None:
    probe = AsyncMock(side_effect=[("claude-haiku-5-5", "claude-opus-5-6"), ()])
    monkeypatch.setattr(model_listing, "probe_models", probe)
    await model_listing.refresh_listing(*LOGIN)                     # no login row yet
    probe.assert_not_awaited()
    now = _now()
    await record_status(*LOGIN, LoginReport(True, "a@b.c", "max"), now - timedelta(minutes=1))
    proof = {"model": "claude-sub/claude-haiku-5-5", "kind": "response", "account": "claude-2",
             "billing": "subscription", "verified_at": now.isoformat()}
    async with get_session() as db:
        (await db.get(AgentLoginStatusRow, LOGIN)).model_discovery = {
            "candidates": ["claude-haiku-5-5"], "proof": proof}
    catalog = [m.id for m in subscription_models()], verified_subscription_ids()

    await model_listing.refresh_listing(*LOGIN)
    await model_listing.refresh_listing(*LOGIN)                     # still recent
    assert probe.await_count == 1
    row = await _row()
    listing = stored_listing(row)
    assert listing is not None and listing.models == ("claude-haiku-5-5", "claude-opus-5-6")
    assert row.model_discovery["candidates"] == ["claude-haiku-5-5"]
    assert current_model_proof(row, _now()) == proof["model"]
    assert ([m.id for m in subscription_models()], verified_subscription_ids()) == catalog

    monkeypatch.setattr(model_listing, "LISTING_REFRESH", timedelta(0))
    await model_listing.refresh_listing(*LOGIN)                     # a failed read
    assert probe.await_count == 2 and stored_listing(await _row()) == listing
    await record_status(*LOGIN, LoginReport(True, "c@d.e", "max"))  # another mailbox
    assert stored_listing(await _row()) is None


@pytest.mark.parametrize("raw", [
    None, [], {"models": "x"}, {"models": [1], "checked_at": "2026-12-23T10:00:00"}, {"models": []},
    {"models": [], "checked_at": "soon"}, {"models": [], "checked_at": 5},
    {"models": [], "checked_at": "2026-12-23T10:00:00+00:00"},
    {"models": [], "checked_at": "2026-12-22T10:00:00"}])
def test_an_unreadable_or_earlier_list_is_not_shown(raw) -> None:
    at = datetime(2026, 12, 23)
    row = AgentLoginStatusRow(provider="claude-sub", account_id="claude-2", logged_in=True,
                              checked_at=at, changed_at=at, model_discovery={"listing": raw})
    assert stored_listing(row) is None
