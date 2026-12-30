from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import select

from aibroker.db import get_session
from aibroker.db.model_models import BrokerModelRow
from aibroker.db.models import ApiKeyRow, AuditLogRow
from aibroker.services import model_admin
from aibroker.services import nightly_catalog as catalog


def test_three_ict_crosses_midnight():
    assert catalog.schedule_slot(datetime(2026, 12, 28, 19, 59, tzinfo=UTC), 3) == "2026-12-28"
    assert catalog.schedule_slot(datetime(2026, 12, 28, 20, tzinfo=UTC), 3) == "2026-12-29"


async def test_manual_retry_and_replay(writable_audit_log, monkeypatch):
    async with get_session() as db:
        db.add(ApiKeyRow(provider="openrouter", label="test", token_encrypted="unused"))
    model = {"id": "test/model:free", "context_length": 1000,
             "pricing": {"prompt": "0", "completion": "0"},
             "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]}}
    answers = [[], [model]]

    async def get(client, url):
        assert url == catalog.SOURCE
        return httpx.Response(200, json={"data": answers.pop(0)}, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    assert (await catalog.run(manual=True))["status"] == "warning"
    assert (await catalog.status())["last_success"] is None
    good = await catalog.run(manual=True)
    mid = "openrouter/test/model:free"
    assert good["added"] == [mid]
    assert await catalog.run(manual=True) == good
    async with get_session() as db:
        row = await db.get(BrokerModelRow, mid)
        assert not row.enabled and not row.verified
        assert len(list(await db.scalars(select(AuditLogRow)))) == 2


def test_explicit_expiry_and_paid_excluded():
    today = datetime.now(UTC).date()
    model = {"id": "test/model:free", "expiration_date": today.isoformat()}
    assert catalog.free_pins({"data": [model, {"id": "test/paid"}]}, today) == {}
    with pytest.raises(ValueError):
        catalog.free_pins({"data": [model, model]}, today)


async def test_removed_model_preserves_row_and_owner_choice(writable_audit_log, monkeypatch):
    async with get_session() as db:
        db.add(ApiKeyRow(provider="openrouter", label="test", token_encrypted="unused"))
        for short, source in [("catalog", "catalog"), ("owner", "owner")]:
            db.add(BrokerModelRow(id=f"openrouter/test/{short}:free", provider="openrouter",
                                  source=source, pricing="free", capabilities=["chat:code"],
                                  enabled=True, verified=True))

    async def get(client, url):
        expired = [{"id": f"test/{short}:free", "expiration_date": "2020-01-01"}
                   for short in ("catalog", "owner")]
        return httpx.Response(200, json={"data": expired}, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    receipt = await catalog.run(manual=True)
    assert receipt["disabled"] == ["openrouter/test/catalog:free"]
    assert len(receipt["catalog_version"]) == 64
    async with get_session() as db:
        assert not (await db.get(BrokerModelRow, receipt["disabled"][0])).verified
        assert (await db.get(BrokerModelRow, "openrouter/test/owner:free")).verified
    with pytest.raises(HTTPException) as refused:
        await model_admin.probe_model("openrouter/test/catalog:free", None)
    assert refused.value.status_code == 409


async def test_unavailable_source_keeps_confirmed_state(writable_audit_log, monkeypatch):
    async with get_session() as db:
        db.add(ApiKeyRow(provider="openrouter", label="test", token_encrypted="unused"))
        db.add(BrokerModelRow(id="openrouter/test/live:free", provider="openrouter",
                              source="catalog", pricing="free", capabilities=["chat:code"],
                              enabled=True, verified=True))

    async def get(client, url):
        raise httpx.ReadTimeout("upstream not responding")

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    receipt = await catalog.run(manual=True)
    assert receipt["status"] == "warning" and receipt["error"] == "ReadTimeout"
    async with get_session() as db:
        row = await db.get(BrokerModelRow, "openrouter/test/live:free")
        assert row.verified and row.enabled


async def test_disabled_scheduler_makes_no_receipt(writable_audit_log, monkeypatch):
    monkeypatch.delenv("CATALOG_REFRESH_HOUR_ICT", raising=False)
    assert await catalog.run() == {"status": "disabled"}
    assert (await catalog.status())["latest"] is None


async def test_new_free_pin_requires_all_scoped_keys(writable_audit_log, monkeypatch):
    from aibroker.crypto import encrypt
    from aibroker.routing.chains import scope_for

    async with get_session() as db:
        for label in ("one", "two"):
            db.add(ApiKeyRow(provider="openrouter", label=label, tier="free",
                             scopes=[scope_for("chat:code")], token_encrypted=encrypt(label)))
    architecture = {"input_modalities": ["text"], "output_modalities": ["text"]}
    models = [{"id": f"test/{short}:free", "context_length": 1000,
               "pricing": {"prompt": "0", "completion": "0"}, "architecture": architecture}
              for short in ("both", "just-one")]

    async def get(client, url, headers=None):
        listed = models
        if url.endswith("/user") and headers["Authorization"] == "Bearer two":
            listed = models[:1]
        return httpx.Response(200, json={"data": listed}, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    receipt = await catalog.run(manual=True)
    assert receipt["eligible_free_pins"] == 1
    async with get_session() as db:
        assert (await db.get(BrokerModelRow, "openrouter/test/both:free")).verified
        assert not (await db.get(BrokerModelRow, "openrouter/test/just-one:free")).enabled
    assert (await catalog.rollback_activations("stale"))["status"] == "version_conflict"
    rolled_back = await catalog.rollback_activations(receipt["catalog_version"])
    assert rolled_back["disabled"] == ["openrouter/test/both:free"]
    assert await catalog.rollback_activations(receipt["catalog_version"]) == rolled_back
    assert (await catalog.status())["rollback"] == rolled_back
    async with get_session() as db:
        assert not (await db.get(BrokerModelRow, "openrouter/test/both:free")).enabled


async def test_account_source_failure_keeps_last_confirmation(writable_audit_log, monkeypatch):
    from aibroker.crypto import encrypt

    async with get_session() as db:
        db.add(ApiKeyRow(provider="groq", label="test", token_encrypted=encrypt("test")))
    async def get(client, url, headers):
        assert url == catalog.ACCOUNT_CATALOGS["groq"]
        return httpx.Response(200, json={"data": [{"id": "test/model"}]}, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    receipt = await catalog.run(manual=True)
    confirmed = receipt["account_catalogs"]["groq"]["confirmed"]
    assert confirmed["ids"] == ["test/model"]
    assert receipt["status"] == "partial"
    assert (await catalog.status())["last_success"] == receipt["at"]
    async with get_session() as db:
        row = await db.scalar(select(AuditLogRow))
        row.target = "previous-day"

    async def down(client, url, headers):
        raise httpx.ReadTimeout("unavailable")

    monkeypatch.setattr(httpx.AsyncClient, "get", down)
    retry = await catalog.run(manual=True)
    assert retry["status"] == "warning"
    assert retry["account_catalogs"]["groq"]["confirmed"] == confirmed
    assert (await catalog.status())["last_success"] == receipt["at"]


async def test_dead_key_does_not_spoil_the_catalog(writable_audit_log, monkeypatch):
    from aibroker.crypto import encrypt

    async with get_session() as db:
        db.add(ApiKeyRow(provider="groq", label="live", token_encrypted=encrypt("live")))
        db.add(ApiKeyRow(provider="groq", label="dead", token_encrypted=encrypt("dead"), is_alive=False))

    async def get(client, url, headers):
        assert "live" in str(headers)
        return httpx.Response(200, json={"data": [{"id": "test/model"}]}, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    receipt = await catalog.run(manual=True)
    assert receipt["status"] == "partial"
    assert receipt["account_catalogs"]["groq"]["confirmed"]["ids"] == ["test/model"]
    async with get_session() as db:
        for key in await db.scalars(select(ApiKeyRow)):
            key.is_alive = False
    # Without a live key nothing is confirmed anew.
    async with get_session() as db:
        entry = (await catalog.account_catalogs(db, ["groq"], receipt["account_catalogs"]))["groq"]
    assert (entry["status"], entry["confirmed"]["ids"]) == ("warning", ["test/model"])


def test_kimi_id_from_opencode_go_only():
    from aibroker.agent.opencode_runner import read_models

    model = {"id": "kimi-k3.2-flash", "providerID": "opencode-go",
             "capabilities": {"output": ["text"]}, "limit": {"context": 1048576}}
    assert read_models({"data": [model, {**model, "id": "paid", "providerID": "opencode"}]}) == [
        {"id": "kimi-k3.2-flash", "context_tokens": 1048576}]


async def test_scheduled_run_waits_then_commits_once(writable_audit_log, monkeypatch):
    class Clock(datetime):
        hour_utc = 19

        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 28, cls.hour_utc, 30, tzinfo=tz)

    monkeypatch.setattr(catalog, "datetime", Clock)
    monkeypatch.setenv("CATALOG_REFRESH_HOUR_ICT", "3")
    assert await catalog.run() == {"status": "waiting"}
    Clock.hour_utc = 20
    receipt = await catalog.run()
    assert receipt["slot"] == "2026-12-29"
    assert receipt["status"] == "ok"
    assert await catalog.run() == receipt


async def test_paginated_gemini_catalog_keeps_key_on_fixed_host(monkeypatch):
    from aibroker.crypto import encrypt

    async def get(client, url, headers, params=None):
        assert url == catalog.ACCOUNT_CATALOGS["gemini"]
        assert headers["x-goog-api-key"] == "test-key"
        payload = ({"models": [{"name": "models/one"}], "nextPageToken": "more"} if not params
                   else {"models": [{"name": "models/two"}]})
        assert params in (None, {"pageToken": "more"})
        return httpx.Response(200, json=payload, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    async with httpx.AsyncClient() as client:
        assert await catalog.account_ids(client, "gemini", encrypt("test-key")) == {"one", "two"}


async def test_cloudflare_catalog_reads_until_an_empty_page(monkeypatch):
    from aibroker.crypto import encrypt

    async def get(client, url, headers, params=None):
        page = int((params or {}).get("page", 1))
        return httpx.Response(200, request=httpx.Request("GET", url), json={
            "success": True, "result": [{"name": f"@cf/test/{page}"}] if page < 3 else [],
            "result_info": {"page": page, "per_page": 100, "total_count": 351}})

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    async with httpx.AsyncClient() as client:
        names = await catalog.account_ids(client, "cloudflare", encrypt("test-key"), "a" * 32)
    assert names == {"@cf/test/1", "@cf/test/2"}


async def test_two_postgres_workers_share_the_manual_lock(writable_audit_log, monkeypatch):
    async with get_session() as db:
        if db.get_bind().dialect.name != "postgresql":
            pytest.skip("requires PostgreSQL transaction advisory locks")
        db.add(ApiKeyRow(provider="openrouter", label="test", token_encrypted="unused"))
    entered, finish = asyncio.Event(), asyncio.Event()

    async def get(client, url):
        entered.set()
        await finish.wait()
        return httpx.Response(200, json={"data": [{"id": "test/paid"}]}, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    first = asyncio.create_task(catalog.run(manual=True))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert await asyncio.wait_for(catalog.run(manual=True), 5) == {"status": "busy"}
    finally:
        finish.set()
        await asyncio.wait_for(first, 5)
    assert (await catalog.run(manual=True))["status"] == "ok"
    async with get_session() as db:
        assert len(list(await db.scalars(select(AuditLogRow).where(AuditLogRow.action == catalog.ACTION)))) == 1


async def test_opencode_receipt_and_catalog_follow_same_login(writable_audit_log):
    from datetime import timedelta

    from aibroker.db.models import AgentLoginStatusRow
    from aibroker.services.model_refresh import sync_offered

    at = datetime(2026, 12, 28, 20)
    login = AgentLoginStatusRow(provider="opencode-sub", account_id="owner", logged_in=True,
                                checked_at=at, changed_at=at)
    async with get_session() as db:
        db.add(login)
    model = "kimi-k3.2-flash"
    assert await sync_offered("opencode-sub", {model: 1048576}, observed_login=(login, at))
    assert not await sync_offered("opencode-sub", {"stale": None}, observed_login=(login, at))
    receipt = await catalog.run(manual=True)
    assert receipt["subscriptions"] == [{"provider": "opencode-sub", "account": "owner",
                                        "models": [model], "checked_at": at.isoformat()}]
    async with get_session() as db:
        current = await db.get(AgentLoginStatusRow, ("opencode-sub", "owner"))
        current.changed_at = at + timedelta(minutes=1)
    assert not await sync_offered("opencode-sub", {"other": None},
                                  observed_login=(login, at + timedelta(minutes=2)))
    async with get_session() as db:
        assert (await db.get(BrokerModelRow, f"opencode-sub/{model}")).verified
        assert await db.get(BrokerModelRow, "opencode-sub/stale") is None


async def test_document_source_does_not_send_credentials(writable_audit_log, monkeypatch):
    async with get_session() as db:
        db.add(ApiKeyRow(provider="vivix", label="test", token_encrypted="never-read"))

    async def get(client, url, headers):
        assert url == catalog.DOCUMENT_CATALOGS["vivix"]
        assert set(headers) == {"Accept"}
        return httpx.Response(200, text="Official catalog fixture", request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    receipt = await catalog.run(manual=True)
    entry = receipt["account_catalogs"]["vivix"]
    assert entry["status"] == "document_only" and len(entry["confirmed"]["document_sha256"]) == 64
    assert receipt["status"] == "partial" and receipt["added"] == []


async def test_opencode_driver_publishes_kimi_readback(writable_audit_log, monkeypatch):
    from aibroker.agent import opencode_login
    from aibroker.config import get_settings
    from aibroker.db.models import AgentLoginStatusRow

    settings = get_settings()
    monkeypatch.setattr(settings, "AGENT_OPENCODE_ENABLED", True)
    monkeypatch.setattr(settings, "AGENT_OPENCODE_RUNS_ENABLED", True)
    at = opencode_login._now()
    provider, account = opencode_login.ACCOUNT
    async with get_session() as db:
        db.add(AgentLoginStatusRow(provider=provider, account_id=account, logged_in=True,
                                   checked_at=at, changed_at=at))
    replies = [[{"id": "kimi-k3.2-flash", "context_tokens": 1048576}], [],
               [{"id": "other", "context_tokens": None}]]

    async def call(method, path, *, timeout):
        assert (method, path) == ("GET", "/v1/models")
        return {"models": replies.pop(0)}

    monkeypatch.setattr(opencode_login, "call", call)
    driver = opencode_login.Driver()
    await driver.read_models()
    driver.models_at = 0
    with pytest.raises(ValueError, match="no usable"):
        await driver.read_models()
    async with get_session() as db:
        assert (await db.get(BrokerModelRow, f"{provider}/kimi-k3.2-flash")).verified
    driver.models_at = 0
    await driver.read_models()
    async with get_session() as db:
        assert not (await db.get(BrokerModelRow, f"{provider}/kimi-k3.2-flash")).verified
    receipt = await catalog.run(manual=True)
    assert receipt["subscriptions"][0]["models"] == ["other"]


@pytest.mark.parametrize("short_list", [[], ["a"]])
async def test_one_incomplete_key_preserves_all_verified_rows(writable_audit_log, monkeypatch, short_list):
    from aibroker.crypto import encrypt
    from aibroker.routing.chains import scope_for

    names = ["a", "b", "c", "d", "e"]
    async with get_session() as db:
        for name in names:
            db.add(BrokerModelRow(id=f"openrouter/test/{name}:free", provider="openrouter",
                                  source="catalog", enabled=True, verified=True, pricing="free",
                                  context_tokens=900, capabilities=["chat:code"]))
        for key in ("first", "second"):
            db.add(ApiKeyRow(provider="openrouter", label=key, scopes=[scope_for("chat:code")],
                             token_encrypted=encrypt(key), tier="free"))

    async def get(client, url, headers=None):
        listed = short_list if headers and headers["Authorization"] == "Bearer second" else names
        data = [{"id": f"test/{name}:free", "context_length": 1000,
                 "pricing": {"prompt": "0", "completion": "0"},
                 "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]}}
                for name in listed]
        return httpx.Response(200, json={"data": data}, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    receipt = await catalog.run(manual=True)
    assert receipt["status"] == "warning" and receipt["disabled"] == []
    async with get_session() as db:
        rows = list(await db.scalars(select(BrokerModelRow)))
        assert len(rows) == 5 and all(r.verified and r.enabled and r.context_tokens == 900 for r in rows)
    short_list = names
    good = await catalog.run(manual=True)
    assert good["attempt"] == 2 and good["status"] == "ok"


async def test_reconfirmation_restores_verification_and_keeps_owner_switch(writable_audit_log, monkeypatch):
    from aibroker.crypto import encrypt
    from aibroker.routing.chains import scope_for

    async with get_session() as db:
        db.add(ApiKeyRow(provider="openrouter", label="free", tier="free",
                         scopes=[scope_for("chat:code")], token_encrypted=encrypt("free")))
        for key, enabled, error in (("live", True, catalog.WITHDRAWN), ("off", False, catalog.WITHDRAWN),
                                    ("legacy", True, None)):
            db.add(BrokerModelRow(id=f"openrouter/test/{key}:free", provider="openrouter", source="catalog",
                                  enabled=enabled, verified=False, probe_error=error, pricing="free"))
    async def get(client, url, headers=None):
        data = [{"id": f"test/{name}:free", "context_length": 1000, "pricing": {"prompt": "0", "completion": "0"},
                 "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]}}
                for name in ("live", "off", "legacy")]
        return httpx.Response(200, json={"data": data}, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    receipt = await catalog.run(manual=True)
    assert len(receipt["restored"]) == 3
    async with get_session() as db:
        for row in await db.scalars(select(BrokerModelRow)):
            assert row.verified and row.probe_error is None
            assert row.enabled == (row.id != "openrouter/test/off:free")
        db.add(ApiKeyRow(provider="openrouter", label="paid", tier="paid",
                         scopes=[scope_for("chat:code")], token_encrypted="unused"))
        (await db.scalar(select(AuditLogRow))).target = "previous-day"
    assert (await catalog.run(manual=True))["disabled"] == []
    async with get_session() as db:
        assert all(r.verified for r in await db.scalars(select(BrokerModelRow)))


async def test_warning_retry_budget_resets_next_night(writable_audit_log, monkeypatch):
    from datetime import timedelta

    class Clock(datetime):
        instant = datetime(2026, 12, 28, 20, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.instant

    calls = []

    async def down(client, url):
        calls.append(url)
        raise httpx.ReadTimeout("unavailable")

    monkeypatch.setattr(catalog, "datetime", Clock)
    monkeypatch.setenv("CATALOG_REFRESH_HOUR_ICT", "3")
    monkeypatch.setattr(httpx.AsyncClient, "get", down)
    async with get_session() as db:
        db.add(ApiKeyRow(provider="openrouter", label="test", token_encrypted="unused"))
    for expected in [1, 2, 3, 3, 3]:
        assert (await catalog.run())["attempt"] == expected
        Clock.instant += timedelta(minutes=20)
    assert len(calls) == 3
    async with get_session() as db:
        assert len(list(await db.scalars(select(AuditLogRow)))) == 3
    Clock.instant += timedelta(days=1)
    assert (await catalog.run())["attempt"] == 1


async def test_public_retirement_then_return_of_same_pin(writable_audit_log, monkeypatch):
    from datetime import timedelta

    from aibroker.crypto import encrypt
    from aibroker.routing.chains import scope_for

    class Clock(datetime):
        instant = datetime(2026, 12, 28, 20, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.instant

    monkeypatch.setattr(catalog, "datetime", Clock)
    model = {"id": "test/model:free", "context_length": 1000,
             "pricing": {"prompt": "0", "completion": "0"},
             "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]}}

    async def get(client, url, headers=None):
        return httpx.Response(200, json={"data": [model]}, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    async with get_session() as db:
        db.add(ApiKeyRow(provider="openrouter", label="test", scopes=[scope_for("chat:code")],
                         token_encrypted=encrypt("test")))
    mid = "openrouter/test/model:free"
    assert (await catalog.run(manual=True))["added"] == [mid]
    model["expiration_date"] = "2026-12-29"
    Clock.instant += timedelta(days=1)
    assert (await catalog.run(manual=True))["disabled"] == [mid]
    async with get_session() as db:
        assert not (await db.get(BrokerModelRow, mid)).verified
    del model["expiration_date"]
    Clock.instant += timedelta(days=1)
    receipt = await catalog.run(manual=True)
    assert receipt["restored"] == [mid] and receipt["added"] == []
    assert await catalog.run(manual=True) == receipt
    async with get_session() as db:
        row = await db.get(BrokerModelRow, mid)
        assert row.enabled and row.verified and row.probe_error is None
