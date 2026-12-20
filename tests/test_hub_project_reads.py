"""Two synthetic projects exercise real management routes on SQLite and PostgreSQL."""
import hashlib
import secrets
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import func, select

from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import DeepJobRow, ProjectRow, UsageLogRow
from aibroker.db.queue_models import RouteQueueRow, RouteQueueVersionRow
from aibroker.main import app

BASE = "/management"
Q = "agent.sample"


@pytest.fixture
async def pair(monkeypatch):
    settings = get_settings()
    keys = {}
    for role in ("CONSOLE", "HUB"):
        secret = secrets.token_hex(32)
        keys[role] = {"X-Console-Key": secret}
        monkeypatch.setattr(settings, role + "_MANAGEMENT_KEY_SHA256", hashlib.sha256(secret.encode()).hexdigest())
        monkeypatch.setattr(settings, role + "_MANAGEMENT_SCOPES", "usage:read,queues:read")
    now = datetime.now(UTC).replace(tzinfo=None)
    async with get_session() as db:
        for i, name in ((2, "vera"), (3, "second")):
            db.add(ProjectRow(id=i, name=name, project_key_hash="fake-" + name, project_key_prefix="test"))
        await db.flush()
        for queue, pid in ((Q, 2), ("agent.other", 3), ("agent.shared", None)):
            db.add(RouteQueueRow(name=queue, kind="agent", active_version=1, owner_project_id=pid))
            await db.flush()
            db.add(RouteQueueVersionRow(name=queue, version=1, status="active", capability="chat:fast",
                                        steps=[{"provider": "groq", "timeout_ms": 3000}],
                                        deadline_ms=15000, note="operator-only", created_by="private-actor"))
        for i, pid, cost in [(1, 2, 0.25), (2, 3, 19.0), (3, None, 37.0)]:
            label = "local" if pid == 2 else "foreign"
            db.add(UsageLogRow(id=i, project_id=pid, provider=label, capability="image",
                               status="ok", tokens_in=10, tokens_out=1, request_id="same",
                               created_at=now, cost_usd=cost))
        # A second project has older history. Both used the same route name.
        db.add(UsageLogRow(id=4, project_id=3, provider="foreign", capability="image", status="ok",
                           created_at=now - timedelta(days=30), cost_usd=1))
        for i, pid, label, uid in [(1, 2, "local", 1), (2, 3, "foreign", 2), (3, 2, "local", 2)]:
            meta = {"route": {"queue": Q, "chosen": {"usage_id": uid, "provider": label},
                              "steps": [{"provider": label, "outcome": "ok"}]}, "model_served": label}
            db.add(DeepJobRow(id=i, project_id=pid, capability="agent:codex", status="done", request={},
                              result_meta=meta, created_at=now - timedelta(minutes=10 if pid == 2 else 3),
                              completed_at=now - timedelta(minutes=10 if pid == 2 else 3)))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test",
                                 headers=keys["HUB"]) as client:
        yield client, keys["CONSOLE"]


async def test_usage_is_scoped_before_aggregation_and_coverage(pair):
    client, console = pair
    # Include both sides of UTC midnight.
    today = datetime.now(UTC).date()
    window = {"from": str(today - timedelta(days=2)), "to": str(today + timedelta(days=1))}
    url = BASE + "/usage"
    owner = (await client.get(url, params=window, headers=console)).json()
    assert owner["scope"] == "owner" and owner["total"]["cost_usd"] == 56.25
    result = await client.get(url, params=window)
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
    data = result.json()
    assert [p["project"] for p in data["by_project"]] == ["vera"]
    assert data["scope"] == "project" and data["total"]["cost_usd"] == 0.25
    assert data["total"]["subscription_runs"] == 2
    assert data["total"]["calls"] == 1 and data["total"]["tokens_in"] == 10
    for dim in ("by_project", "by_day", "by_capability"):
        assert sum(v["cost_usd"] for v in data[dim]) == 0.25
        assert sum(v["jobs"] for v in data[dim]) == 2
    for source in ("api", "jobs", "subscriptions"):
        bounds = data["coverage"][source]
        assert bounds["first"] and bounds["first"] == bounds["last"]
    assert data["coverage"]["api"]["first"] != owner["coverage"]["api"]["first"]


async def test_queue_visibility_and_cross_project_stats(pair):
    client, console = pair
    path = BASE + "/queues"
    owner = (await client.get(path, headers=console)).json()
    assert {Q, "agent.other", "agent.shared", "chat-fast"} <= {q["name"] for q in owner}
    rows = (await client.get(path)).json()
    assert [q["name"] for q in rows] == [Q]
    detail = await client.get(path + "/" + Q)
    assert detail.json() == rows[0] and detail.json()["editable"] is False
    assert "operator-only" not in detail.text and "private-actor" not in detail.text
    assert len(rows[0]["versions"]) == 1
    for name in ("agent.other", "agent.shared", "chat-fast", "absent"):
        for suffix in ("", "/stats"):
            assert (await client.get(f"{path}/{name}{suffix}")).status_code == 404


async def test_scoped_statistics_filters_jobs_and_ledger_independently(pair):
    client, console = pair
    url = f"{BASE}/queues/{Q}/stats"
    assert (await client.get(url, headers=console)).json()["jobs"] == 3
    result = await client.get(url)
    assert result.json()["jobs"] == 2 and result.json()["spend_usd"] == 0.25
    assert "foreign" not in result.text and result.json()["last_served_model"] == "local"


async def test_health_does_not_expose_shared_keys_or_other_traffic(pair):
    client, console = pair
    path = BASE + "/health"
    assert "foreign" in (await client.get(path, headers=console)).json()["providers"]
    providers = (await client.get(path)).json()["providers"]
    assert set(providers) == {"local"}
    assert providers["local"] == {"calls_1h": 1, "errors_1h": 0, "spend_today_usd": 0.25}


async def test_no_launch_write_or_owner_views(pair):
    client, _ = pair
    for path in ("projects", "overview", "requests", "usage?project_id=3", "queues?project=other"):
        assert (await client.get(f"{BASE}/{path}")).status_code == 403
    for suffix in ("save", "versions", "versions/1/activate", "rollback"):
        assert (await client.post(f"{BASE}/queues/{Q}/{suffix}", json={})).status_code == 403
    body = {"messages": [{"role": "user", "content": "synthetic"}]}
    key = client.headers["X-Console-Key"]
    for headers in ({}, {"X-Project-Key": key}):
        assert (await client.post("/v1/jobs?queue=" + Q, json=body, headers=headers)).status_code == 401
    async with get_session() as db:
        assert await db.scalar(select(func.count()).select_from(DeepJobRow)) == 3
        assert await db.scalar(select(func.count()).select_from(RouteQueueVersionRow)) == 3


async def test_duplicate_credential_never_selects_console_privileges(pair, monkeypatch):
    client, _ = pair
    settings = get_settings()
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_KEY_SHA256", settings.HUB_MANAGEMENT_KEY_SHA256)
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_SCOPES", "usage:read,queues:read,queues:write")
    assert (await client.get(BASE + "/usage")).status_code == 403
    assert (await client.get(BASE + "/queues")).status_code == 403
    assert (await client.post(f"{BASE}/queues/{Q}/versions/1/activate")).status_code == 403


async def test_binding_cannot_follow_a_rename_or_a_disabled_project(pair, monkeypatch):
    client, console = pair
    monkeypatch.setattr(get_settings(), "HUB_MANAGEMENT_SCOPES", "queues:write,queues:read,usage:read")
    for suffix in ("versions/1/check", "versions/1/activate", "rollback"):
        assert (await client.post(f"{BASE}/queues/{Q}/{suffix}", json={})).status_code == 403
    for name, active in (("renamed", True), ("vera", False)):
        async with get_session() as db:
            p = await db.get(ProjectRow, 2)
            p.name, p.is_active = name, active
        for path in ("queues", "usage", "health"):
            assert (await client.get(f"{BASE}/{path}")).status_code == 503
            assert (await client.get(f"{BASE}/{path}", headers=console)).status_code == 200
