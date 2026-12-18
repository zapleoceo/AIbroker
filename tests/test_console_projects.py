"""Console project settings, one-time project keys and removal. No live providers."""
import hashlib
import secrets

import httpx
import pytest
from sqlalchemy import select

from aibroker.auth import hash_project_key
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AuditLogRow, ProjectRow
from aibroker.main import app

PATH = "/management/projects"


@pytest.fixture
async def console(writable_audit_log, monkeypatch):
    key = secrets.token_hex(32)
    settings = get_settings()
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_KEY_SHA256", hashlib.sha256(key.encode()).hexdigest())
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_SCOPES", "projects:read,projects:write")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test",
                                 headers={"X-Console-Key": key}) as client:
        yield client


def _new(**kw):
    return {"name": "Atlas", "allowed_scopes": ["llm:chat"], "daily_cost_cap_usd": 0} | kw


async def _events() -> list[AuditLogRow]:
    async with get_session() as db:
        return list(await db.scalars(select(AuditLogRow).order_by(AuditLogRow.id)))


async def test_write_scope_is_separate(console, monkeypatch):
    monkeypatch.setattr(get_settings(), "CONSOLE_MANAGEMENT_SCOPES", "projects:read")
    assert (await console.post(PATH, json=_new())).status_code == 403
    assert (await console.get("/management/settings")).status_code == 200
    monkeypatch.setattr(get_settings(), "CONSOLE_MANAGEMENT_SCOPES", "projects:write")
    assert (await console.get("/management/settings")).status_code == 403


async def test_create_shows_the_key_once(console):
    reply = await console.post(PATH, json=_new(owner_email="a@b.co", total_request_cap=5))
    assert reply.status_code == 201 and reply.headers["cache-control"] == "no-store"
    body = reply.json()
    key, project = body["key"], body["project"]
    assert key.startswith("aib_prj_")
    assert (project["name"], project["allowed_scopes"], project["daily_cost_cap_usd"],
            project["total_request_cap"], project["owner_email"]) == ("Atlas", ["llm:chat"], 0, 5, "a@b.co")
    detail = await console.get(f"{PATH}/{project['id']}")
    listed = await console.get(PATH)
    for text in (detail.text, listed.text):
        assert key not in text and key[:12] not in text and hash_project_key(key) not in text
    assert detail.json() == project
    async with get_session() as db:
        row = await db.get(ProjectRow, project["id"])
        assert row.project_key_hash == hash_project_key(key)
    [event] = await _events()
    assert (event.actor, event.action) == ("console:owner", "project.create")
    assert key not in repr(event.metadata_)
    assert (await console.post(PATH, json=_new())).status_code == 409


@pytest.mark.parametrize("body", [
    _new(daily_cost_cap_usd=None), _new(allowed_scopes=[]), _new(allowed_scopes=["admin"]),
    _new(name=""), _new(owner_email="nope"), _new(daily_cost_cap_usd=-1), _new(extra=1),
    {"name": "Atlas", "allowed_scopes": ["llm:chat"]},
])
async def test_create_validation(console, body):
    assert (await console.post(PATH, json=body)).status_code == 422


async def test_edit_rotate_and_delete_need_the_current_version(console):
    created = (await console.post(PATH, json=_new())).json()
    first_key, project = created["key"], created["project"]
    url = f"{PATH}/{project['id']}"
    assert (await console.patch(url, json={"version": project["version"]})).status_code == 422
    edited = (await console.patch(url, json={"version": project["version"], "name": "Atlas 2",
                                             "allowed_scopes": ["llm:chat", "llm:agent"]})).json()
    assert (edited["name"], edited["allowed_scopes"]) == ("Atlas 2", ["llm:chat", "llm:agent"])
    assert edited["version"] != project["version"]
    stale = {"version": project["version"]}
    assert (await console.patch(url, json={**stale, "name": "x"})).status_code == 409
    assert (await console.post(url + "/rotate-key", params=stale)).status_code == 409
    assert (await console.delete(url, params=stale)).status_code == 409
    rotated = (await console.post(url + "/rotate-key", params={"version": edited["version"]})).json()
    assert rotated["key"] != first_key and rotated["project"]["version"] != edited["version"]
    async with get_session() as db:
        assert (await db.get(ProjectRow, project["id"])).project_key_hash == hash_project_key(rotated["key"])
    assert (await console.delete(url, params={"version": rotated["project"]["version"]})).status_code == 204
    assert (await console.get(url)).status_code == 404
    actions = [e.action for e in await _events()]
    assert actions == ["project.create", "project.edit", "project.rotate_token", "project.delete"]
    assert all(first_key not in repr(e.metadata_) and rotated["key"] not in repr(e.metadata_)
               for e in await _events())


async def test_settings_page_facts(console):
    body = (await console.get("/management/settings")).json()
    assert set(body) == {"version", "public_host", "global_daily_cap_usd", "usage_retention_days",
                         "project_scopes"}
    assert "llm:chat" in body["project_scopes"] and "llm:agent" in body["project_scopes"]
