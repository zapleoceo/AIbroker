"""Owner console can administer projects without admin or provider credentials."""
from __future__ import annotations

import hashlib
import secrets

import httpx
import pytest
from sqlalchemy import select

from aibroker.agent.account_choices import ACCOUNT_ONLY, NO_ACCOUNTS
from aibroker.auth import hash_project_key
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AuditLogRow, ProjectRow
from aibroker.main import app

BASE = "/management/projects"
OPTIONS = "/management/project-options"


@pytest.fixture
async def owner(writable_audit_log, monkeypatch):
    key = secrets.token_hex(32)
    digest = hashlib.sha256(key.encode()).hexdigest()
    monkeypatch.setattr(get_settings(), "CONSOLE_MANAGEMENT_KEY_SHA256", digest)
    monkeypatch.setattr(get_settings(), "CONSOLE_MANAGEMENT_SCOPES", "projects:manage,projects:read,limits:write")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test") as client:
        client.headers["X-Console-Key"] = key
        yield client


async def test_project_lifecycle_has_two_one_time_receipts(owner):
    reply = await owner.post(BASE, json={"name": "Demo", "daily_cost_cap_usd": 0, "total_request_cap": 45})
    assert reply.status_code == 201
    created = reply.json()
    first = created.pop("project_key")
    url = f"{BASE}/{created['id']}"
    assert created["project_key_prefix"] == first[:12]
    detail = await owner.get(url)
    assert detail.headers["cache-control"] == "no-store"
    assert detail.json() == created and first not in detail.text
    assert first not in (await owner.get(BASE)).text
    assert (await owner.post(BASE, json={"name": "Demo", "daily_cost_cap_usd": 0})).status_code == 409

    edited = await owner.patch(url, json={"name": "Retitled", "owner_email": "owner@example.invalid",
                                          "allowed_scopes": ["llm:embed"], "is_active": False, "notes": "Owner note"})
    assert edited.json()["allowed_scopes"] == ["llm:embed"]
    assert edited.json()["total_request_cap"] == 45 and edited.json()["daily_cost_cap_usd"] == 0
    assert edited.json()["is_active"] is False
    assert (await owner.patch(url, json={"owner_email": None})).json()["owner_email"] is None
    assert (await owner.patch(url, json={"owner_email": None})).status_code == 200
    rotation = await owner.post(f"{url}/rotate-token")
    second = rotation.json()["project_key"]
    assert rotation.headers["cache-control"] == "no-store" and first != second
    async with get_session() as db:
        row = await db.get(ProjectRow, created["id"])
        assert row.project_key_hash == hash_project_key(second)
        events = list(await db.scalars(select(AuditLogRow).order_by(AuditLogRow.id)))
        assert [event.action for event in events] == [
            "project.create", "project.edit", "project.edit", "project.rotate_token",
        ]
        assert all(event.actor == "console:owner" and first not in repr(event.metadata_)
                   and second not in repr(event.metadata_) for event in events)
    deleted = await owner.delete(url)
    assert deleted.status_code == 204 and deleted.headers["cache-control"] == "no-store"
    assert (await owner.get(url)).status_code == 404


async def test_project_scope_and_validation(owner, monkeypatch):
    options = (await owner.get(OPTIONS)).json()
    assert "llm:chat" in options["scopes"] and options["account_choices"]
    for body in ({"name": "No cap"}, {"name": "Bad", "daily_cost_cap_usd": -1},
                 {"name": "Bad", "daily_cost_cap_usd": 0, "allowed_scopes": ["admin"]}):
        assert (await owner.post(BASE, json=body)).status_code == 422
    for body in ({}, {"is_active": None}, {"allowed_scopes": ["admin"]}):
        assert (await owner.patch(f"{BASE}/1", json=body)).status_code == 422
    assert (await owner.get(OPTIONS, headers={"X-Console-Key": ""})).status_code == 401
    monkeypatch.setattr(get_settings(), "CONSOLE_MANAGEMENT_SCOPES", "projects:read,limits:write")
    assert (await owner.get(BASE)).status_code == 200
    assert (await owner.get(OPTIONS)).status_code == 403
    assert (await owner.post(BASE, json={"name": "No access", "daily_cost_cap_usd": 0})).status_code == 403


async def test_agent_settings_preserve_revocation_and_legacy_confirmation(owner):
    project = (await owner.post(BASE, json={"name": "Agents", "daily_cost_cap_usd": 0})).json()
    url = f"{BASE}/{project['id']}/agent"
    legacy = {"enabled": True, "account_only": False, "models": ["*"], "accounts": ["owner"]}
    explicit = {"enabled": True, "account_only": True, "accounts": ["codex-sub/owner"]}
    assert (await owner.put(url, json=legacy)).json()["agent"] == legacy
    for invalid in ({**legacy, "models": ["unknown"]}, {**legacy, "models": []},
                    {**explicit, "models": ["*"]}, {**explicit, "accounts": ["invalid/account"]}):
        assert (await owner.put(url, json=invalid)).status_code == 422
    assert (await owner.put(url, json=explicit)).json()["agent"]["accounts"] == ["codex-sub/owner"]
    assert (await owner.put(url, json={**explicit, "enabled": False, "accounts": []})).json()["agent"] == {
        "enabled": False, "account_only": True, "models": [], "accounts": [],
    }
    assert (await owner.put(url, json=legacy)).status_code == 409
    async with get_session() as db:
        saved = await db.get(ProjectRow, project["id"])
        assert saved.agent_models == [ACCOUNT_ONLY] and saved.agent_accounts == [NO_ACCOUNTS]
