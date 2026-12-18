"""Console provider keys: the secret goes in and never comes out. No live providers."""
import hashlib
import secrets

import httpx
import pytest
from sqlalchemy import select

from aibroker.config import get_settings
from aibroker.crypto import decrypt
from aibroker.db import get_session
from aibroker.db.models import ApiKeyRow, AuditLogRow
from aibroker.main import app
from aibroker.services import provider_keys

KEYS = "/management/keys"
SECRET = "sk-test-" + "s3cr3t" * 4


@pytest.fixture
async def console(writable_audit_log, monkeypatch):
    key = secrets.token_hex(32)
    settings = get_settings()
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_KEY_SHA256", hashlib.sha256(key.encode()).hexdigest())
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_SCOPES", "keys:read,keys:write")
    monkeypatch.setattr(provider_keys, "discover_and_store", _noop)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test",
                                 headers={"X-Console-Key": key}) as client:
        yield client


async def _noop(*args, **kwargs):
    return None


def _new(**kw):
    return {"provider": "groq", "label": "main", "token": SECRET, "scopes": ["llm:chat"]} | kw


async def test_scopes_gate_the_key_routes(console, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_SCOPES", "keys:read")
    assert (await console.get(KEYS)).status_code == 200
    assert (await console.post(KEYS, json=_new())).status_code == 403
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_SCOPES", "projects:read")
    assert (await console.get(KEYS)).status_code == 403
    raw = console.headers.pop("X-Console-Key")
    assert (await console.get(KEYS)).status_code == 401
    console.headers["X-Console-Key"] = raw


async def test_catalogue_lists_routed_providers_and_vivix():
    entries = {e["provider"]: e for e in provider_keys.key_catalogue()}
    assert entries["groq"]["routed"] and "llm:chat" in entries["groq"]["scopes"]
    assert entries["vivix"] == {**entries["vivix"], "routed": False, "scopes": ["llm:video"],
                                "paid": True, "probe": True}
    assert "mistral" not in entries          # in no chain: a key could never be picked


async def test_create_never_echoes_the_secret(console):
    reply = await console.post(KEYS, json=_new(tier="paid", daily_cost_cap_usd=3))
    assert reply.status_code == 201
    assert SECRET not in reply.text and "token" not in reply.json()
    row = reply.json()
    assert (row["provider"], row["tier"], row["daily_cost_cap_usd"]) == ("groq", "paid", 3)
    listed = await console.get(KEYS)
    assert SECRET not in listed.text and listed.json() == [row]
    async with get_session() as db:
        stored = await db.get(ApiKeyRow, row["id"])
        assert decrypt(stored.token_encrypted) == SECRET
        event = await db.scalar(select(AuditLogRow))
        assert (event.actor, event.action) == ("console:owner", "key.added")
        assert SECRET not in repr(event.metadata_)
    assert (await console.post(KEYS, json=_new())).status_code == 409


@pytest.mark.parametrize("body", [
    _new(provider="mistral"), _new(provider="nope"), _new(scopes=["llm:video"]), _new(scopes=[]),
    _new(token="short"), _new(tier="gold"), _new(daily_cost_cap_usd=-1), _new(extra=1),
])
async def test_create_rejects_bad_input(console, body):
    reply = await console.post(KEYS, json=body)
    assert reply.status_code == 422 and SECRET not in reply.text


async def test_vivix_key_can_be_stored(console):
    reply = await console.post(KEYS, json=_new(provider="vivix", scopes=["llm:video"], tier="paid"))
    assert reply.status_code == 201 and reply.json()["scopes"] == ["llm:video"]


async def test_patch_rotates_disables_and_checks_version(console):
    row = (await console.post(KEYS, json=_new())).json()
    v = {"version": row["version"]}
    off = (await console.patch(f"{KEYS}/{row['id']}", json={**v, "is_active": False})).json()
    assert off["is_active"] is False and off["version"] != row["version"]
    assert (await console.patch(f"{KEYS}/{row['id']}", json={**v, "is_active": True})).status_code == 409
    new_secret = "sk-rotated-" + "x" * 20
    rotated = await console.patch(f"{KEYS}/{row['id']}", json={"version": off["version"], "token": new_secret})
    assert rotated.status_code == 200 and new_secret not in rotated.text
    assert rotated.json()["version"] != off["version"]
    async with get_session() as db:
        assert decrypt((await db.get(ApiKeyRow, row["id"])).token_encrypted) == new_secret
    cur = rotated.json()["version"]
    for body in ({}, {"daily_cost_cap_usd": None}, {"scopes": ["llm:video"]}, {"token": None}):
        reply = await console.patch(f"{KEYS}/{row['id']}", json={"version": cur, **body})
        assert reply.status_code == 422, body
    assert (await console.patch(f"{KEYS}/999", json={"version": cur, "is_active": True})).status_code == 404


async def test_delete_needs_the_current_version(console):
    row = (await console.post(KEYS, json=_new())).json()
    assert (await console.delete(f"{KEYS}/{row['id']}", params={"version": "0" * 64})).status_code == 409
    assert (await console.delete(f"{KEYS}/{row['id']}", params={"version": row["version"]})).status_code == 204
    assert (await console.get(KEYS)).json() == []


async def test_test_reports_a_verdict_without_the_secret(console, monkeypatch):
    row = (await console.post(KEYS, json=_new())).json()

    async def fake_probe(provider, token, account_id, billable=False):
        assert token == SECRET
        return "dead", 401, f"auth failed for {token}"
    monkeypatch.setattr(provider_keys, "probe", fake_probe)
    reply = await console.post(f"{KEYS}/{row['id']}/test")
    assert reply.status_code == 200 and SECRET not in reply.text
    assert reply.json()["verdict"] == "dead" and reply.json()["http_status"] == 401


async def test_vivix_test_reads_the_balance(console, monkeypatch):
    row = (await console.post(KEYS, json=_new(provider="vivix", scopes=["llm:video"]))).json()

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/balance"
        assert request.headers["authorization"] == f"Bearer {SECRET}"
        return httpx.Response(200, json={"code": 0, "data": {"workspace_id": "w", "balances": [
            {"scope": "W", "available": 12.5}, {"scope": "A", "available": "x"}]}})
    real = httpx.AsyncClient
    monkeypatch.setattr(provider_keys.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    out = (await console.post(f"{KEYS}/{row['id']}/test")).json()
    assert out["verdict"] == "alive" and out["balances"] == [{"scope": "W", "available": 12.5}]


async def test_price_table_read_and_edit(console):
    rows = (await console.get("/management/prices")).json()
    a1 = next(r for r in rows if r["model"] == "vivix-a1" and r["variant"] == "720p")
    assert a1["usd_per_unit"] is None and a1["note"] == "цена не задана" and a1["unit"] == "usd_per_second"
    path = "/management/prices/vivix/vivix-a1/720p"
    saved = await console.patch(path, json={"version": a1["version"], "usd_per_unit": 0.05,
                                            "source": "owner", "effective_date": "2026-12-18"})
    assert saved.status_code == 200 and saved.json()["usd_per_unit"] == 0.05
    assert (await console.patch(path, json={"version": a1["version"], "usd_per_unit": 1})).status_code == 409
    assert (await console.patch(path, json={"version": saved.json()["version"], "usd_per_unit": None})
            ).status_code == 422
    assert (await console.patch("/management/prices/x/y/z", json={"version": "0" * 64, "note": "n"})
            ).status_code == 404
    async with get_session() as db:
        event = await db.scalar(select(AuditLogRow).where(AuditLogRow.action == "price.edit"))
        assert event.actor == "console:owner" and event.target == "vivix/vivix-a1/720p"
