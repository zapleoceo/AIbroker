"""No live credentials, limits or providers. PostgreSQL also exercises row locking."""
import asyncio
import hashlib
import os
import secrets

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError

from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AuditLogRow, ProjectRow
from aibroker.main import app
from aibroker.services import project_limits

PATH = "/management/projects"
EDIT = PATH + "/1/limits"


@pytest.fixture
async def console(writable_audit_log, monkeypatch):
    async with get_session() as db:
        db.add(ProjectRow(id=1, name="Atlas", project_key_hash="private", project_key_prefix="private",
                          notes="private", daily_cost_cap_usd=10, monthly_cost_cap_usd=30,
                          total_request_cap=80, total_requests_used=12))
    key = secrets.token_hex(32)
    settings = get_settings()
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_KEY_SHA256", hashlib.sha256(key.encode()).hexdigest())
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_SCOPES", "projects:read,limits:write")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test",
                                 headers={"X-Console-Key": key}) as client:
        yield client


async def test_separate_access_and_default_denial(console, monkeypatch):
    response = await console.get(PATH)
    assert response.status_code == 200 and "private" not in response.text
    assert response.headers["cache-control"] == "no-store"
    row = response.json()[0]
    assert set(row) == {"id", "name", "is_active", "daily_cost_cap_usd", "monthly_cost_cap_usd",
                        "total_request_cap", "total_requests_used", "version"}
    change = {"version": row["version"], "daily_cost_cap_usd": 0}
    settings = get_settings()
    raw = console.headers.pop("X-Console-Key")
    for headers in ({}, {"X-Admin-Key": settings.ADMIN_KEY}, {"X-Project-Key": raw},
                    {"X-Console-Key": secrets.token_hex(32)}):
        assert (await console.get(PATH, headers=headers)).status_code == 401
        assert (await console.patch(EDIT, headers=headers, json=change)).status_code == 401
    console.headers["X-Console-Key"] = raw
    assert (await console.get("/admin/projects")).status_code in (401, 403)
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_SCOPES", "projects:read")
    assert (await console.patch(EDIT, json=change)).status_code == 403
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_SCOPES", "limits:write")
    assert (await console.get(PATH)).status_code == 403
    for digest, scopes in (("", "projects:read,limits:write"), ("x", ""), ("a" * 64, "admin")):
        monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_KEY_SHA256", digest)
        monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_SCOPES", scopes)
        assert (await console.get(PATH)).status_code == 503
        assert (await console.patch(EDIT, json=change)).status_code == 503


async def test_atomic_edit_and_validation(console):
    row = (await console.get(PATH)).json()[0]
    version = {"version": row["version"]}
    for body in ({}, {"name": "other"}, {"daily_cost_cap_usd": -1}, {"total_request_cap": True},
                 {"monthly_cost_cap_usd": None}, {"total_request_cap": 2**31}, {"total_requests_used": 0}):
        assert (await console.patch(EDIT, json={**version, **body})).status_code == 422
    assert (await console.patch(EDIT, json={**version, "daily_cost_cap_usd": 10})).json() == row
    body = {**version, "daily_cost_cap_usd": 0}
    assert (await console.patch(PATH + "/99/limits", json=body)).status_code == 404
    changed = (await console.patch(EDIT, json=body)).json()
    assert changed["version"] != row["version"]
    assert changed == {**row, "version": changed["version"], "daily_cost_cap_usd": 0}
    assert (await console.patch(EDIT, json=body)).status_code == 409
    async with get_session() as db:
        event = (await db.scalars(select(AuditLogRow))).one()
        assert (event.actor, event.action, event.target) == ("console:owner", "project.edit", "project:1")
        assert event.metadata_ == {"limits": {"daily_cost_cap_usd": [10, 0]}}
    clear = {"version": changed["version"], "total_request_cap": None, "confirm_clear": True}
    saved = (await console.patch(EDIT, json=clear)).json()
    assert saved["total_request_cap"] is None and saved["total_requests_used"] == 12


async def test_no_update_when_audit_fails(console, monkeypatch):
    row = (await console.get(PATH)).json()[0]
    async with get_session() as db:
        cls = type(db)
    flush = cls.flush

    async def reject_audit(self, *args, **kwargs):
        if any(isinstance(item, AuditLogRow) for item in self.new):
            raise SQLAlchemyError("private")
        return await flush(self, *args, **kwargs)

    monkeypatch.setattr(cls, "flush", reject_audit)
    reply = await console.patch(EDIT, json={"version": row["version"], "daily_cost_cap_usd": 2})
    assert reply.status_code == 503 and "private" not in reply.text
    assert (await console.get(PATH)).json() == [row]
    async with get_session() as db:
        assert await db.scalar(select(AuditLogRow)) is None

    def unavailable():
        raise SQLAlchemyError("private")

    monkeypatch.setattr(project_limits, "get_session", unavailable)
    assert (await console.get(PATH)).status_code == 503


@pytest.mark.skipif(not os.environ["TEST_DATABASE_URL"].startswith("postgres"), reason="PostgreSQL locks")
async def test_one_winner_and_one_audit_row(console):
    version = (await console.get(PATH)).json()[0]["version"]
    async with get_session() as db:
        await db.execute(text("SELECT id FROM projects WHERE id=1 FOR UPDATE"))
        writes = [asyncio.create_task(console.patch(EDIT, json={"version": version, "daily_cost_cap_usd": n}))
                  for n in (2, 3)]
        await asyncio.sleep(0.05)
    replies = await asyncio.gather(*writes)
    assert sorted(r.status_code for r in replies) == [200, 409]
    async with get_session() as db:
        assert len((await db.scalars(select(AuditLogRow))).all()) == 1


async def test_usage_report_scope_and_parity(console, monkeypatch):
    from tests import dash_seed
    window = {"from": "2026-11-01", "to": "2026-11-03"}
    got = await console.get("/management/usage", params=window)
    assert got.status_code == 403
    settings = get_settings()
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_SCOPES", "usage:read")
    got = await console.get("/management/usage", params=window)
    assert got.status_code == 200 and got.headers["cache-control"] == "no-store"
    assert (await console.get("/management/usage", params={**window, "to": "invalid"})).status_code == 422
    assert (await console.get("/management/usage", params={**window, "to": "2026-11-01"})).status_code == 422
    assert (await console.get("/management/projects")).status_code == 403
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test",
                                 cookies=dash_seed.cookies()) as owner:
        assert (await owner.get("/dashboard/usage", params=window)).json() == got.json()
    console.headers["X-Console-Key"] = secrets.token_hex(32)
    assert (await console.get("/management/usage")).status_code == 401


@pytest.fixture
async def hub_project(console):
    async with get_session() as db:
        db.add(ProjectRow(id=2, name="vera", project_key_hash="sample", project_key_prefix="test"))


@pytest.mark.usefixtures("hub_project")
async def test_hub_key_reads_only_its_own_scopes(console, monkeypatch):
    """Vera's MCP hub has its own key (T1 §18.2): it reads usage, never projects or limits, and
    a write scope or a reused console digest disables it instead of widening anything."""
    settings = get_settings()
    console_key = console.headers["X-Console-Key"]
    hub_key = secrets.token_hex(32)
    monkeypatch.setattr(settings, "HUB_MANAGEMENT_KEY_SHA256", hashlib.sha256(hub_key.encode()).hexdigest())
    monkeypatch.setattr(settings, "HUB_MANAGEMENT_SCOPES", "usage:read")
    hub = {"X-Console-Key": hub_key}
    window = {"from": "2026-11-01", "to": "2026-11-03"}
    assert (await console.get("/management/usage", params=window, headers=hub)).status_code == 200
    assert (await console.get(PATH, headers=hub)).status_code == 403
    row = (await console.get(PATH)).json()[0]
    change = {"version": row["version"], "daily_cost_cap_usd": 0}
    assert (await console.patch(EDIT, json=change, headers=hub)).status_code == 403
    # the console key keeps exactly its own grant
    assert (await console.get("/management/usage", params=window)).status_code == 403
    for scopes in ("usage:read,limits:write", "projects:read", "admin"):
        monkeypatch.setattr(settings, "HUB_MANAGEMENT_SCOPES", scopes)
        assert (await console.get("/management/usage", params=window, headers=hub)).status_code == 503
        assert (await console.get(PATH)).status_code == 200
    monkeypatch.setattr(settings, "HUB_MANAGEMENT_SCOPES", "usage:read")
    monkeypatch.setattr(settings, "HUB_MANAGEMENT_KEY_SHA256", settings.CONSOLE_MANAGEMENT_KEY_SHA256)
    assert (await console.get("/management/usage", params=window)).status_code == 403
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_KEY_SHA256", "")
    monkeypatch.setattr(settings, "HUB_MANAGEMENT_KEY_SHA256", hashlib.sha256(hub_key.encode()).hexdigest())
    assert (await console.get("/management/usage", params=window, headers=hub)).status_code == 200
    assert (await console.get(PATH, headers={"X-Console-Key": console_key})).status_code == 401
    monkeypatch.setattr(settings, "HUB_MANAGEMENT_SCOPES", "")
    assert (await console.get("/management/usage", params=window, headers=hub)).status_code == 503


@pytest.mark.usefixtures("hub_project")
async def test_hub_key_accepts_usage_with_queues_write(console, monkeypatch):
    """Accepted grant: queues:write is allowed for the hub key and does not disable it."""
    settings = get_settings()
    hub_key = secrets.token_hex(32)
    monkeypatch.setattr(settings, "HUB_MANAGEMENT_KEY_SHA256", hashlib.sha256(hub_key.encode()).hexdigest())
    monkeypatch.setattr(settings, "HUB_MANAGEMENT_SCOPES", "usage:read,queues:write")
    got = await console.get("/management/usage", params={"from": "2026-11-01", "to": "2026-11-03"},
                            headers={"X-Console-Key": hub_key})
    assert got.status_code == 200 and got.headers["cache-control"] == "no-store"
    assert (await console.get(PATH, headers={"X-Console-Key": hub_key})).status_code == 403


@pytest.mark.usefixtures("hub_project")
async def test_h1_read_only_grant_lists_queues_and_cannot_activate(console, monkeypatch):
    from aibroker.db.queue_models import RouteQueueRow

    settings = get_settings()
    hub_key = secrets.token_hex(32)
    monkeypatch.setattr(settings, "HUB_MANAGEMENT_KEY_SHA256", hashlib.sha256(hub_key.encode()).hexdigest())
    monkeypatch.setattr(settings, "HUB_MANAGEMENT_SCOPES", "usage:read,queues:read")

    async with get_session() as db:
        db.add(RouteQueueRow(name="agent.office", kind="agent", owner_project_id=2))
    headers = {"X-Console-Key": hub_key}
    response = await console.get("/management/queues", headers=headers)
    assert response.status_code == 200
    assert [q["name"] for q in response.json()] == ["agent.office"]
    assert (await console.post("/management/queues/agent.office/versions/1/activate",
                               headers=headers)).status_code == 403
    assert (await console.get(PATH)).status_code == 200
