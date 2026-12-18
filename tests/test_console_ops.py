"""Console subscription sign-ins, unknown holds and the audit log. No worker, no CLI."""
import hashlib
import secrets
from datetime import datetime
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select, update

from aibroker.agent import login_sessions as ls
from aibroker.agent.login_seal import new_key, public_pem
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AgentLoginSessionRow, AuditLogRow
from aibroker.main import app
from aibroker.services import console_ops
from aibroker.services.unknown_holds import CHECK_PROVIDER, Hold

SUBS = "/management/subscriptions"
CODE = "http://127.0.0.1:1455/auth/callback?code=very-secret-code"


@pytest.fixture
async def console(writable_audit_log, monkeypatch):
    key = secrets.token_hex(32)
    settings = get_settings()
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_KEY_SHA256", hashlib.sha256(key.encode()).hexdigest())
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_SCOPES",
                        "subscriptions:read,subscriptions:write,audit:read,runs:read")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test",
                                 headers={"X-Console-Key": key}) as client:
        yield client


async def test_scopes(console, monkeypatch):
    monkeypatch.setattr(get_settings(), "CONSOLE_MANAGEMENT_SCOPES", "subscriptions:read")
    assert (await console.get(SUBS)).status_code == 200
    assert (await console.post(SUBS + "/codex-sub/owner/login")).status_code == 403
    assert (await console.get("/management/audit")).status_code == 403
    assert (await console.get("/management/holds")).status_code == 403


async def test_sign_in_never_returns_the_code(console):
    accounts = (await console.get(SUBS)).json()
    assert {(a["provider"], a["account_id"]) for a in accounts} >= {("codex-sub", "owner")}
    assert all(a["session"] is None for a in accounts)
    assert (await console.post(SUBS + "/codex-sub/nobody/login")).status_code == 404
    started = (await console.post(SUBS + "/codex-sub/owner/login")).json()
    assert started["state"] == ls.REQUESTED and started["verify_url"] is None
    async with get_session() as db:
        await db.execute(update(AgentLoginSessionRow).where(AgentLoginSessionRow.id == started["id"])
                         .values(state=ls.AWAITING, public_key=public_pem(new_key()), user_code="ABCD",
                                 verify_url="https://auth.openai.com/authorize?x=1"))
    account = next(a for a in (await console.get(SUBS)).json() if a["provider"] == "codex-sub")
    assert account["session"]["wants_code"] and account["session"]["verify_url"].startswith("https://auth")
    assert "ABCD" not in str(account) and "public_key" not in account["session"]
    url = f"{SUBS}/login/{started['id']}"
    sent = await console.post(url + "/code", json={"code": CODE})
    assert sent.status_code == 200 and sent.json()["state"] == ls.CODE_SUBMITTED
    assert "very-secret-code" not in sent.text
    again = await console.post(url + "/code", json={"code": CODE})
    assert again.status_code == 409 and "very-secret-code" not in again.text
    assert (await console.post(url + "/cancel")).json()["state"] == ls.CANCELLED
    assert (await console.post(url + "/cancel")).status_code == 409
    async with get_session() as db:
        row = await db.get(AgentLoginSessionRow, started["id"])
        assert row.code_sealed is None
        events = list(await db.scalars(select(AuditLogRow).order_by(AuditLogRow.id)))
    assert [e.action for e in events] == ["subscription.relogin", "subscription.relogin.code",
                                          "subscription.relogin.code", "subscription.relogin.cancel",
                                          "subscription.relogin.cancel"]
    assert all("secret" not in repr((e.target, e.metadata_)) for e in events)
    log = (await console.get("/management/audit", params={"action": "subscription.relogin.c"})).json()
    assert len(log["entries"]) == 4 and log["next_before"] is None
    assert log["entries"][0]["actor"] == "console:owner" and log["entries"][0]["created_at"].endswith("Z")


async def test_holds_are_listed_read_only(console, monkeypatch):
    hold = Hold(ref="r-1", job_id=7, project_id=1, project="Atlas", kind="video", model="vivix/v1",
                amount=Decimal("0.4"), since=datetime(2026, 12, 1), provider_ref="vx-9", aged=True,
                guidance=CHECK_PROVIDER)

    async def fake():
        return [hold]

    monkeypatch.setattr(console_ops, "list_holds", fake)
    body = (await console.get("/management/holds")).json()
    assert body["total_usd"] == 0.4 and body["age_hours"] == 72
    assert body["holds"][0] | {"guidance": ""} == {
        "ref": "r-1", "job_id": "7", "project_id": 1, "project": "Atlas", "kind": "video",
        "model": "vivix/v1", "amount_usd": 0.4, "since": "2026-12-01T00:00:00Z", "provider_ref": "vx-9",
        "aged": True, "undetermined": False, "guidance": ""}
    assert body["holds"][0]["guidance"] == CHECK_PROVIDER[1]
