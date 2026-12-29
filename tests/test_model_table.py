"""The owner's model table (migration 042): seed, overlay, console endpoints and the probes."""
from __future__ import annotations

import hashlib
import os
import secrets
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import delete, select, text

from aibroker.agent import events as ev
from aibroker.agent import model_probe
from aibroker.agent.adapter import AuthAttestation
from aibroker.config import get_settings
from aibroker.crypto import encrypt
from aibroker.db import get_session
from aibroker.db.model_models import BrokerModelRow, BrokerProviderRow
from aibroker.db.models import AgentLoginStatusRow, ApiKeyRow, AuditLogRow, UsageLogRow
from aibroker.main import app
from aibroker.providers import catalog, cost, model_table
from aibroker.providers.adapters import adapter_for
from aibroker.providers.registry import (
    REGISTRY,
    exceeds_context,
    model_for,
    model_spec,
    refuses_tools,
)
from aibroker.providers.subscriptions import (
    configured_catalog,
    subscription_model,
    subscription_model_verified,
    subscription_models,
)
from aibroker.routing.chains import pin_chain_for, usable_scopes_for_provider
from aibroker.routing.queues import QueueStep, QueueVersion, problems
from aibroker.routing.selector import has_free_key, pick_and_reserve
from aibroker.services import model_admin, model_refresh, route_queues
from aibroker.services.llm_service import (
    EmbedRequestInvalid,
    _free_key_count,
    run_embed,
)
from aibroker.services.tool_contract import TOOL_PROVIDERS

PATH = "/management/models"
TOKEN = "fake-model-table-token-" + str(1234567890) * 2
NEW = "gemini/gemini-9-omega"
SONNET, SOL = "claude-sub/claude-sonnet-5-5", "codex-sub/gpt-6.2-sol"
pg_only = pytest.mark.skipif("postgresql" not in os.environ.get("DATABASE_URL", "")
                             and "postgresql" not in os.environ.get("TEST_DATABASE_URL", ""),
                             reason="the key pick is Postgres-only SQL")


@pytest.fixture
async def console(writable_audit_log, monkeypatch):
    key = secrets.token_hex(32)
    settings = get_settings()
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_KEY_SHA256", hashlib.sha256(key.encode()).hexdigest())
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_SCOPES", "providers:manage,queues:read,queues:write")
    route_queues.clear_cache()
    await model_refresh.refresh(seed=True)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test",
                                 headers={"X-Console-Key": key}) as client:
        yield client


@pytest.fixture
def llm(monkeypatch):
    """The provider call of a probe; no network."""
    call = AsyncMock(return_value=("OK", {"tokens_in": 1000, "tokens_out": 1000, "cost_usd": 0.0,
                                          "latency_ms": 5}))
    monkeypatch.setattr(model_admin, "call_llm", call)
    monkeypatch.setattr(model_admin, "embed", call)
    return call


async def _key(provider="gemini", tier="free", scopes=("llm:chat",), **kw) -> int:
    async with get_session() as db:
        row = ApiKeyRow(provider=provider, label=f"k-{secrets.token_hex(4)}", tier=tier,
                        scopes=list(scopes), token_encrypted=encrypt(TOKEN), **kw)
        db.add(row)
        await db.flush()
        return row.id


async def _row(model_id: str) -> BrokerModelRow:
    async with get_session() as db:
        return await db.get(BrokerModelRow, model_id)


def _new(**over):
    return {"provider": "gemini", "model": "gemini-9-omega",
            "price": {"input_usd_per_mtok": 2, "output_usd_per_mtok": 8},
            "abilities": {"vision": True, "tools": True, "context_tokens": 2_000_000}, **over}


# ---- the seed and the overlay -------------------------------------------------------------------

async def test_the_seed_changes_nothing(db):
    before, (models, verified) = dict(REGISTRY), configured_catalog()
    await model_refresh.refresh(seed=True)
    assert before == REGISTRY and list(before) == list(REGISTRY)
    assert [m.id for m in subscription_models()] == [m.id for m in models]
    assert {m.id: m.capabilities for m in subscription_models()} == {m.id: m.capabilities for m in models}
    assert {m.id for m in models if subscription_model_verified(m.id)} == verified
    async with get_session() as session:
        assert len(list(await session.scalars(select(BrokerModelRow)))) == len(model_table.seed_rows())


async def test_an_empty_or_missing_table_keeps_the_list_of_the_code(db, caplog):
    before = dict(REGISTRY)
    await model_refresh.refresh()                       # empty, not seeded by this process
    assert before == REGISTRY
    async with get_session() as session:
        await session.execute(text("DROP TABLE broker_models"))
    await model_refresh.refresh_quietly(seed=True)
    await model_refresh.refresh_quietly(seed=True)
    assert before == REGISTRY
    assert sum("model table cannot be read" in r.message for r in caplog.records) == 1


async def test_a_release_updates_only_rows_the_owner_did_not_edit(db):
    await model_refresh.refresh(seed=True)
    untouched, edited = model_for("gemini", "chat:fast"), "gemini/gemini-gone-from-code"
    async with get_session() as session:
        row = await session.get(BrokerModelRow, untouched)
        row.note = "older text"
        session.add(BrokerModelRow(id=edited, provider="gemini", source="owner", pricing="free",
                                   capabilities=["chat:fast"], enabled=True, verified=True))
        session.add(BrokerModelRow(id="gemini/old-seed", provider="gemini", source="code", pricing="free",
                                   capabilities=["chat:fast"], enabled=True, verified=True))
    model_refresh.reset()
    await model_refresh.refresh(seed=True)
    assert (await _row(untouched)).note == model_spec(untouched).note
    assert (await _row(edited)).enabled and model_spec(edited)
    assert await _row("gemini/old-seed") is None


async def test_switching_a_default_model_off_hands_its_lane_on(console):
    first = model_for("gemini", "chat:fast")
    response = await console.patch(PATH, json={"id": first, "enabled": False})
    assert response.status_code == 200 and response.json()["usable"] is False
    assert model_for("gemini", "chat:fast") != first and model_spec(first) is None
    with pytest.raises(catalog.UnknownModel, match="switched off by the owner"):
        catalog.resolve_pin(first, "chat:fast", ["gemini"])
    assert (await console.patch(PATH, json={"id": first, "enabled": True})).json()["usable"]
    assert model_for("gemini", "chat:fast") == first


async def test_a_switched_off_embedding_default_is_not_used(console):
    default = model_for("voyage", "embedding")
    for row in [m.id for m in REGISTRY["voyage"].models.values()]:
        await console.patch(PATH, json={"id": row, "enabled": False})
    assert default and model_for("voyage", "embedding") is None
    with pytest.raises(EmbedRequestInvalid, match="switched off"):
        await run_embed(project=None, provider="voyage", inputs=["x"], model=None, workflow=None)


async def test_a_queue_skips_the_step_of_a_switched_off_model(console):
    model = model_for("gemini", "chat:fast")
    body = {"capability": "chat:fast", "deadline_ms": 30_000, "kind": "agent",
            "steps": [{"provider": "gemini", "model": model, "timeout_ms": 8000},
                      {"provider": "groq", "timeout_ms": 8000}],
            "expected_current": None, "op": secrets.token_hex(16)}
    assert (await console.post("/management/queues/agent.off/save", json=body)).status_code == 200
    assert len((await route_queues.resolve("agent.off", fresh=True)).steps) == 2
    await console.patch(PATH, json={"id": model, "enabled": False})
    assert [s.provider for s in (await route_queues.resolve("agent.off", fresh=True)).steps] == ["groq"]


# ---- the console --------------------------------------------------------------------------------

async def test_the_endpoints_need_the_providers_scope(console, monkeypatch):
    calls = [("GET", PATH, None), ("POST", PATH, _new()), ("PATCH", PATH, {"id": NEW, "enabled": True}),
             ("POST", f"{PATH}/probe", {"id": NEW}),
             ("PUT", f"{PATH}/providers/acme", {"base_url": "https://api.acme.ai/v1"})]
    monkeypatch.setattr(get_settings(), "CONSOLE_MANAGEMENT_SCOPES", "queues:read")
    for method, path, body in calls:
        assert (await console.request(method, path, json=body)).status_code == 403
        assert (await console.request(method, path, json=body,
                                      headers={"X-Console-Key": "0" * 64})).status_code == 401


async def test_the_list_shows_every_model_and_provider(console):
    data = (await console.get(PATH)).json()
    models = {m["id"]: m for m in data["models"]}
    assert set(models) == {r.id for r in model_table.seed_rows()}
    assert models[SONNET]["usable"] and models[SONNET]["price"]["kind"] == "subscription"
    providers = {p["name"]: p["kind"] for p in data["providers"]}
    assert providers["gemini"] == "builtin" and providers["codex-sub"] == "subscription"
    assert "elevenlabs" not in providers              # its models need code


async def test_a_new_model_passes_its_probe_and_serves_at_once(console, llm):
    await _key(scopes=("llm:chat", "llm:vision"))
    response = await console.post(PATH, json=_new())
    body = response.json()
    assert response.status_code == 201 and body["usable"] and body["probe"]["status"] == "ok"
    assert body["price"] == {"kind": "override", "input_usd_per_mtok": 2.0, "output_usd_per_mtok": 8.0,
                             "known": True}
    assert body["abilities"] == {"text": True, "vision": True, "tools": True, "embeddings": False,
                                 "context_tokens": 2_000_000}
    assert TOKEN not in response.text
    assert llm.await_args.kwargs["model"] == NEW
    # any queue and any pin may name it; the default walks do not pick it up on their own
    assert catalog.resolve_pin("gemini-9-omega", "chat:smart", pin_chain_for("chat:smart"))[0].model == NEW
    assert problems(QueueVersion("agent.new", 1, "chat:smart", (QueueStep("gemini", NEW),), 60_000)) == []
    assert NEW not in REGISTRY["gemini"].defaults.values()
    assert cost.estimate_llm_cost(NEW, 1_000_000, 1_000_000) == pytest.approx(10.0)
    assert cost.has_known_price(NEW)
    assert exceeds_context(NEW, 3_000_000) and not exceeds_context(NEW, 1000)
    assert catalog.supports_tools(model_spec(NEW)) is True
    async with get_session() as db:
        assert {"model.add", "model.probe"} <= set(await db.scalars(select(AuditLogRow.action)))
        usage = (await db.scalars(select(UsageLogRow).where(UsageLogRow.model == NEW))).one()
        assert usage.capability == "probe" and usage.cost_usd == 0       # a free key
    assert (await console.post(PATH, json=_new())).status_code == 409


async def test_a_failed_probe_leaves_the_model_off_with_a_reason(console, llm):
    await _key()
    llm.side_effect = RuntimeError(f"404 model not found, key={TOKEN} at https://secret.example/v1")
    response = await console.post(PATH, json=_new())
    body = response.json()
    assert response.status_code == 201 and not body["enabled"] and not body["usable"]
    assert body["probe"]["status"] == "failed" and "gemini" in body["probe"]["reason"]
    assert TOKEN not in response.text and "secret.example" not in response.text
    assert model_spec(NEW) is None
    refused = await console.patch(PATH, json={"id": NEW, "enabled": True})
    assert refused.status_code == 409 and "probe" in refused.json()["detail"]
    with pytest.raises(catalog.UnknownModel, match="probe failed"):
        catalog.resolve_pin(NEW, "chat:smart", ["gemini"])
    llm.side_effect = None
    assert (await console.post(f"{PATH}/probe", json={"id": NEW})).json()["usable"]
    # a later failure does not take a working model down, and a pass does not undo the owner's switch
    llm.side_effect = RuntimeError("503 overloaded")
    assert (await console.post(f"{PATH}/probe", json={"id": NEW})).json()["usable"]
    await console.patch(PATH, json={"id": NEW, "enabled": False})
    llm.side_effect = None
    again = (await console.post(f"{PATH}/probe", json={"id": NEW})).json()
    assert again["probe"]["status"] == "ok" and again["enabled"] is False


async def test_an_unknown_price_is_shown_and_never_reaches_a_paid_key(console, llm):
    await _key(tier="paid")
    body = (await console.post(PATH, json=_new(price=None))).json()
    assert body["price"] == {"kind": "unknown", "known": False}
    assert not body["enabled"] and "price is unknown" in body["probe"]["reason"]
    llm.assert_not_awaited()
    await _key()                                        # a free key may serve it
    assert (await console.post(f"{PATH}/probe", json={"id": NEW})).json()["usable"]
    assert model_spec(NEW).pricing == "unknown" and not cost.has_known_price(NEW)
    free = await console.patch(PATH, json={"id": NEW, "price": {"input_usd_per_mtok": 0,
                                                               "output_usd_per_mtok": 0}})
    assert free.json()["price"]["kind"] == "free" and cost.has_known_price(NEW)
    assert (await console.patch(PATH, json={"id": NEW, "price": None})).json()["price"]["kind"] == "unknown"


async def test_a_paid_probe_is_booked_at_the_price_of_the_owner(console, llm):
    await _key(tier="paid")
    assert (await console.post(PATH, json=_new())).json()["usable"]
    async with get_session() as db:
        usage = (await db.scalars(select(UsageLogRow).where(UsageLogRow.model == NEW))).one()
    assert float(usage.cost_usd) == pytest.approx(0.01)


async def test_the_probe_says_which_key_is_missing(console, llm):
    assert "no working key" in (await console.post(PATH, json=_new())).json()["probe"]["reason"]
    await _key(scopes=("llm:edit-only",))
    reason = (await console.post(f"{PATH}/probe", json={"id": NEW})).json()["probe"]["reason"]
    assert "scope" in reason and "llm:chat" in reason
    async with get_session() as db:
        db.add(ApiKeyRow(provider="gemini", label="broken", tier="free", scopes=["llm:chat"],
                         token_encrypted="not-a-token"))
    reason = (await console.post(f"{PATH}/probe", json={"id": NEW})).json()["probe"]["reason"]
    assert reason == "the saved key cannot be read"
    llm.assert_not_awaited()


async def test_the_price_of_a_code_model_can_be_edited_and_restored(console):
    model = next(m.id for m in REGISTRY["openai"].models.values() if m.transport == "litellm"
                 and "chat:smart" in m.capabilities)
    before = model_spec(model)
    edited = await console.patch(PATH, json={"id": model, "price": {
        "input_usd_per_mtok": 100, "output_usd_per_mtok": 200, "cache_read_usd_per_mtok": 1}})
    assert edited.json()["source"] == "owner"
    assert cost.estimate_llm_cost(model, 1_000_000, 0) == pytest.approx(100)
    assert cost.estimate_llm_cost(model, 1_000_000, 0, cache_read_tokens=1_000_000) == pytest.approx(1)
    assert cost.estimate_llm_cost(model, 1_000_000, 0, cache_write_tokens=1_000_000) == pytest.approx(200)
    await console.patch(PATH, json={"id": model, "price": None})
    assert model_spec(model) == before
    voice = next(m.id for m in REGISTRY["gemini"].models.values() if "speech" in m.capabilities)
    assert (await console.patch(PATH, json={"id": voice, "price": {
        "input_usd_per_mtok": 1, "output_usd_per_mtok": 1}})).status_code == 422
    assert (await console.post(f"{PATH}/probe", json={"id": voice})).status_code == 422


@pytest.mark.parametrize("over", [
    {"provider": "nobody"}, {"provider": "elevenlabs"}, {"model": "bad model"}, {"model": "../x"},
    {"model": "x" * 120}, {"abilities": {"text": False}}, {"abilities": {"text": False, "vision": True}},
    {"price": {"input_usd_per_mtok": -1, "output_usd_per_mtok": 1}}, {"surprise": 1},
    {"provider": "claude-sub"}, {"provider": "claude-sub", "price": None, "abilities": {"embeddings": True}},
])
async def test_a_wrong_model_is_refused(console, llm, over):
    assert (await console.post(PATH, json=_new(**over))).status_code == 422
    llm.assert_not_awaited()


async def test_wrong_edits_are_refused(console):
    assert (await console.patch(PATH, json={"id": NEW, "enabled": True})).status_code == 404
    assert (await console.patch(PATH, json={"id": SONNET})).status_code == 422
    assert (await console.patch(PATH, json={"id": SONNET, "enabled": None})).status_code == 422


# ---- an added provider --------------------------------------------------------------------------

async def test_a_compatible_provider_borrows_a_saved_key(console, llm):
    slot = await _key("openai", scopes=("llm:chat", "llm:embed"))
    saved = await console.put(f"{PATH}/providers/acme", json={"base_url": "https://api.acme.ai/v1/",
                                                             "key_id": slot})
    assert saved.json() == {"name": "acme", "kind": "openai_compatible",
                            "base_url": "https://api.acme.ai/v1", "key_id": slot}
    body = (await console.post(PATH, json=_new(provider="acme", model="fast-1", abilities={
        "tools": True, "embeddings": True}))).json()
    assert body["id"] == "acme/fast-1" and body["usable"]
    kwargs = {"model": "acme/fast-1"}
    adapter_for("acme").prepare("acme/fast-1", kwargs)
    assert kwargs == {"model": "openai/fast-1", "api_base": "https://api.acme.ai/v1"}
    assert model_table.key_slot("acme") == slot and "acme" in TOOL_PROVIDERS
    assert await _free_key_count("acme") == 1 and await has_free_key(["acme"], "llm:chat")
    assert catalog.resolve_pin("acme/fast-1", "chat:code", pin_chain_for("chat:code"))
    assert catalog.resolve_pin("acme/fast-1", "embedding", ["acme"])
    assert "llm:chat" in usable_scopes_for_provider("acme")
    assert usable_scopes_for_provider("acme", default_only=True) == frozenset()
    assert TOKEN not in (await console.get(PATH)).text
    # a new address: nobody has checked its models yet
    await console.put(f"{PATH}/providers/acme", json={"base_url": "https://api2.acme.ai/v1", "key_id": slot})
    assert model_spec("acme/fast-1") is None and (await _row("acme/fast-1")).enabled is False


@pytest.mark.parametrize("url", [
    "http://api.acme.ai/v1", "https://127.0.0.1/v1", "https://localhost/v1", "https://[::1]/v1",
    "https://user:pw@api.acme.ai/v1", "https://api.acme.ai/v1?key=1", "https://db.internal/v1",
    "https://api.acme.ai:22/v1", "https://api.acme.ai/{account_id}", "https://api.acme.ai:x/v1"])
async def test_an_unsafe_address_is_refused(console, url):
    assert (await console.put(f"{PATH}/providers/acme", json={"base_url": url})).status_code == 422


async def test_a_built_in_name_or_a_missing_key_is_refused(console):
    good = {"base_url": "https://api.acme.ai/v1"}
    assert (await console.put(f"{PATH}/providers/gemini", json=good)).status_code == 409
    assert (await console.put(f"{PATH}/providers/codex-sub", json=good)).status_code == 409
    assert (await console.put(f"{PATH}/providers/acme", json={**good, "key_id": 999})).status_code == 422


@pg_only
async def test_the_key_pick_uses_the_borrowed_key_only(db):
    slot = await _key("openai")
    await _key("acme")
    async with get_session() as session:
        session.add(BrokerProviderRow(name="acme", base_url="https://api.acme.ai/v1", key_id=slot))
    await model_refresh.refresh()
    picked = await pick_and_reserve("acme", scope="llm:chat")
    assert picked and picked.id == slot


async def test_a_model_without_tools_is_skipped_for_tool_calls():
    row = next(r for r in model_table.seed_rows() if r.id == model_for("gemini", "chat:fast"))
    model_table.apply([model_table.replace(row, tools=False)])
    assert refuses_tools(row.id) and not refuses_tools("gemini/unlisted") and not refuses_tools(None)


# ---- subscription models ------------------------------------------------------------------------

async def test_the_owner_chain_can_be_saved_by_names(console, monkeypatch):
    """Claude Sonnet, then GPT Sol, then free Gemini, then paid Gemini."""
    gemini = model_for("gemini", "chat:smart")
    body = {"capability": "chat:smart", "deadline_ms": 120_000, "kind": "agent",
            "steps": [{"provider": "claude-sub", "model": SONNET, "timeout_ms": 40_000},
                      {"provider": "codex-sub", "model": SOL, "timeout_ms": 40_000},
                      {"provider": "gemini", "model": gemini, "tier": "free", "timeout_ms": 20_000},
                      {"provider": "gemini", "model": gemini, "tier": "paid", "timeout_ms": 20_000}],
            "expected_current": None, "op": secrets.token_hex(16)}
    response = await console.post("/management/queues/agent.owner/save", json=body)
    assert response.status_code == 200, response.text
    steps = (await route_queues.resolve("agent.owner", fresh=True)).steps
    assert [(s.provider, s.model, s.tier) for s in steps] == [
        ("claude-sub", SONNET, None), ("codex-sub", SOL, None),
        ("gemini", gemini, "free"), ("gemini", gemini, "paid")]
    await console.patch(PATH, json={"id": SOL, "enabled": False})
    assert any("switched off" in p for p in problems(QueueVersion(
        "agent.owner", 2, "chat:smart", (QueueStep("codex-sub", SOL),), 60_000)))


@pytest.fixture
async def worker(console, monkeypatch):
    """The Claude worker of the owner's account; `turn` is what the CLI answers."""
    async with get_session() as db:
        db.add(AgentLoginStatusRow(provider="claude-sub", account_id="owner", logged_in=True,
                                   checked_at=model_admin._now(), changed_at=model_admin._now()))
    turn: list = []

    class Adapter:
        def attestation(self):
            return AuthAttestation("claude.ai", "firstParty")

        async def start(self, run):
            assert run.no_shell and run.model == "claude-nova-6"
            for event in turn:
                yield event

    monkeypatch.setattr(model_probe, "ClaudeCLI", Adapter)
    monkeypatch.setattr(model_probe, "check_billing_mode", AsyncMock(return_value=("subscription", None)))
    return turn


def _answer(model):
    return [ev.ModelObserved(model=model, kind="response", source="claude.assistant.message"),
            ev.RunCompleted(final_text="OK")]


NOVA = {"provider": "claude-sub", "model": "claude-nova-6"}


async def test_a_new_subscription_model_is_probed_by_its_worker(console, worker):
    added = (await console.post(PATH, json=NOVA)).json()
    assert added["probe"]["status"] == "queued" and not added["enabled"]
    assert subscription_model("claude-sub/claude-nova-6") is None
    assert await model_probe.probe_requested_model("codex-sub", "owner") is None
    worker.extend(_answer("claude-nova-6-20270101"))
    assert await model_probe.probe_requested_model("claude-sub", "owner") == "claude-sub/claude-nova-6"
    await model_refresh.refresh()
    assert subscription_model_verified("claude-sub/claude-nova-6")
    assert await model_probe.probe_requested_model("claude-sub", "owner") is None


@pytest.mark.parametrize("answer,reason", [
    (_answer("claude-haiku-5-5"), "another model"),
    ([ev.RunCompleted(final_text="OK")], "did not say"),
    ([ev.RunFailed(error_class="model_not_found", message="no such model")], "no such model"),
    ([ev.RunCancelled()], "did not finish"),
    ([], "did not finish"),
])
async def test_a_subscription_probe_that_fails_leaves_the_model_off(console, worker, answer, reason):
    await console.post(PATH, json=NOVA)
    worker.extend(answer)
    await model_probe.probe_requested_model("claude-sub", "owner")
    row = await _row("claude-sub/claude-nova-6")
    assert (row.probe_status, row.enabled, row.verified) == ("failed", False, False)
    assert reason in row.probe_error


async def test_a_subscription_probe_needs_a_proven_login(console, worker, monkeypatch):
    await console.post(PATH, json=NOVA)
    refusal = ev.RunFailed(error_class="billing_mode_refused", message="not a subscription")
    monkeypatch.setattr(model_probe, "check_billing_mode", AsyncMock(return_value=("api", refusal)))
    await model_probe.probe_requested_model("claude-sub", "owner")
    assert (await _row("claude-sub/claude-nova-6")).probe_error == "not a subscription"
    await console.post(f"{PATH}/probe", json={"id": "claude-sub/claude-nova-6"})
    async with get_session() as db:
        await db.execute(delete(AgentLoginStatusRow))
    assert await model_probe.probe_requested_model("claude-sub", "owner") is None
    assert (await _row("claude-sub/claude-nova-6")).probe_status == "queued"


async def test_manual_catalog_receipt_in_console(console):
    result = await console.post(f"{PATH}/refresh")
    assert result.status_code == 200
    receipt = result.json()
    assert receipt["status"] == "ok" and len(receipt["catalog_version"]) == 64
    status = await console.get(f"{PATH}/refresh")
    assert status.json()["latest"] == receipt
    assert status.json()["last_success"] == receipt["at"]
