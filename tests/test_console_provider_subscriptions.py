"""The owner console controls real Broker providers and worker sign-in through scoped routes."""
from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from aibroker.agent import login_sessions as ls
from aibroker.agent.login_identity import LoginReport
from aibroker.agent.login_seal import new_key, public_pem, unseal
from aibroker.agent.login_status import record_status
from aibroker.agent.model_listing import LISTING_CURRENT_FOR
from aibroker.config import get_settings
from aibroker.crypto import decrypt
from aibroker.db import get_session
from aibroker.db.models import (
    AgentLoginSessionRow,
    AgentLoginStatusRow,
    AgentRunEventRow,
    AgentRunRow,
    ApiKeyRow,
    AuditLogRow,
    DeepJobRow,
    ProjectRow,
)
from aibroker.main import app
from aibroker.providers import auto_discover
from aibroker.providers.registry import default_models
from aibroker.providers.vivix import VivixVideoTransport
from aibroker.routes import management_providers, management_subscriptions
from aibroker.routing.chains import usable_scopes_for_provider
from aibroker.services import vivix_runtime

PROVIDERS = "/management/providers"
KEYS = f"{PROVIDERS}/keys"
SUBSCRIPTIONS = "/management/subscriptions"
OWNER_LOGIN = f"{SUBSCRIPTIONS}/codex-sub/owner/login"
RUNS_PROJECT = 99100
CREDENTIAL = "fake-provider-credential-do-not-return"


@pytest.fixture
async def owner(writable_audit_log, monkeypatch):
    key = secrets.token_hex(32)
    monkeypatch.setattr(get_settings(), "CONSOLE_MANAGEMENT_KEY_SHA256", hashlib.sha256(key.encode()).hexdigest())
    monkeypatch.setattr(get_settings(), "CONSOLE_MANAGEMENT_SCOPES", "providers:manage,subscriptions:manage")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test") as client:
        client.headers["X-Console-Key"] = key
        yield client


@pytest.fixture
def probe_calls(monkeypatch):
    calls = []

    async def discover(provider, token, account_id=None):
        calls.append((provider, token, account_id))
        return "alive", 200, "", {"x-ratelimit-limit-requests-day": "50"}

    monkeypatch.setattr(auto_discover, "probe_with_headers", discover)
    return calls


async def test_subscription_snapshot_only_returns_current_safe_account_proof(owner, monkeypatch):
    now = datetime(2026, 12, 20, 10)
    monkeypatch.setattr(management_subscriptions, "_now", lambda: now)
    codex = AgentLoginStatusRow(provider="codex-sub", account_id="owner", logged_in=True,
                               checked_at=now, changed_at=now - timedelta(days=1), model_discovery={
                                   "candidates": ["gpt-6.1-terra", "gpt-6.2-terra"],
                                   "proof": {"model": "codex-sub/gpt-6.1-terra", "kind": "configured_and_completed",
                                             "account": "owner", "billing": "subscription",
                                             "verified_at": now.isoformat(), "unexpected": CREDENTIAL},
                               })
    claude = AgentLoginStatusRow(provider="claude-sub", account_id="owner", logged_in=True,
                                checked_at=now, changed_at=now - timedelta(days=3), model_discovery={
                                    "candidates": ["claude-haiku-5-5"],
                                    "proof": {"model": "claude-sub/claude-haiku-5-5", "kind": "response",
                                              "account": "owner", "billing": "subscription",
                                              "verified_at": (now - timedelta(days=2)).isoformat()},
                                })
    copied = AgentLoginStatusRow(provider="claude-sub", account_id="claude-2", logged_in=True,
                                checked_at=now, changed_at=now - timedelta(days=1), model_discovery={
                                    "candidates": claude.model_discovery["candidates"],
                                    "proof": {**claude.model_discovery["proof"], "verified_at": now.isoformat()},
                                })
    async with get_session() as db:
        db.add_all([codex, claude, copied])
    response = await owner.get(SUBSCRIPTIONS)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    accounts = {(row["provider"], row["account_id"]): row for row in response.json()["accounts"]}
    assert accounts["codex-sub", "owner"]["model_evidence"] == {
        "model_id": "codex-sub/gpt-6.1-terra",
        "kind": "configured_and_completed",
        "verified_at": "2026-12-20T10:00:00Z",
    }
    assert accounts["claude-sub", "owner"]["model_evidence"] is None
    assert accounts["claude-sub", "claude-2"]["model_evidence"] is None
    assert all(marker not in response.text for marker in (CREDENTIAL, "candidates", "gpt-6.2-terra"))


async def _finished_run(run_id, account, at, *, capability="agent:claude", model="claude-sonnet-5-5",
                        kind="response", outcome="completed", restarted=False, started=None):
    """One finished subscription run whose events name `model` as the one that served it."""
    observed = ("model.observed", {"model": model, "kind": kind, "source": "test"})
    events = [("run.started", {}), observed, *([("run.started", {})] if restarted else []), (f"run.{outcome}", {})]
    async with get_session() as db:
        db.add(DeepJobRow(id=run_id, project_id=RUNS_PROJECT, capability=capability, status="done", request={}))
        await db.flush()
        db.add(AgentRunRow(run_id=run_id, project_id=RUNS_PROJECT, capability=capability, task_id="jobs",
                           account_id=account, model=model, outcome=outcome, billing_mode="subscription",
                           last_event_at=at, last_seq=len(events)))
        await db.flush()
        db.add_all([AgentRunEventRow(run_id=run_id, seq=seq, ts=(started or at) if seq == 1 else at,
                                     type=kind_, payload=payload)
                    for seq, (kind_, payload) in enumerate(events, 1)])


@pytest.fixture
async def listed(owner, monkeypatch):
    """Two Claude accounts with one list, a catalog with one verified model, and a reader."""
    now = datetime(2026, 12, 23, 13)
    monkeypatch.setattr(management_subscriptions, "_now", lambda: now)
    monkeypatch.setattr(get_settings(), "AGENT_SUBSCRIPTION_MODELS",
                        '{"claude-sub":["claude-sonnet-5-5","claude-opus-5-5","claude-fable-5-1"]}')
    monkeypatch.setattr(get_settings(), "AGENT_SUBSCRIPTION_VERIFIED_MODELS",
                        '{"claude-sub":["claude-sonnet-5-5"]}')
    async with get_session() as db:
        db.add(ProjectRow(id=RUNS_PROJECT, name="listed-models", project_key_hash="listed-models",
                          project_key_prefix="listed", allowed_scopes=[], is_active=True, notes=""))

    async def add(account, *, age=timedelta(0), seen=timedelta(0), logged_in=True):
        listing = {"checked_at": (now - age).isoformat(),
                   "models": ["claude-opus-5-5", "claude-opus-5-6", "claude-sonnet-5-5"]}
        async with get_session() as db:
            await db.merge(AgentLoginStatusRow(
                provider="claude-sub", account_id=account, logged_in=logged_in, email="a@example.com",
                checked_at=now - seen,
                changed_at=now - timedelta(days=1), model_discovery={"listing": listing}))

    async def read(account, provider="claude-sub"):
        rows = (await owner.get(SUBSCRIPTIONS)).json()["accounts"]
        return next(r for r in rows if (r["provider"], r["account_id"]) == (provider, account))

    return SimpleNamespace(now=now, add=add, read=read)


def _proofs(account):
    return {m["id"].partition("/")[2]: m["proven_at"] for m in account["account_models"]["models"]}


async def test_a_globally_verified_model_is_proven_only_on_the_account_that_ran_it(listed):
    await listed.add("owner")
    await listed.add("claude-2")
    await _finished_run(99101, "owner", listed.now - timedelta(hours=2))
    await _finished_run(99102, "owner", listed.now - timedelta(hours=5))
    assert (await listed.read("owner"))["account_models"] == {
        "checked_at": "2026-12-23T13:00:00Z", "current": True,
        "models": [{"id": "claude-sub/claude-opus-5-5", "catalog": "unverified", "proven_at": None},
                   {"id": "claude-sub/claude-opus-5-6", "catalog": "absent", "proven_at": None},
                   {"id": "claude-sub/claude-sonnet-5-5", "catalog": "verified",
                    "proven_at": "2026-12-23T11:00:00Z"}],
        "missing": ["claude-sub/claude-fable-5-1"]}
    other = (await listed.read("claude-2"))["account_models"]
    assert other["models"][2] == {"id": "claude-sub/claude-sonnet-5-5", "catalog": "verified", "proven_at": None}
    assert (await listed.read("owner", "codex-sub"))["account_models"] is None


@pytest.mark.parametrize("run", [
    {"outcome": "failed"},
    {"kind": "thread_config"},                      # configured, not named by an answer
    {"kind": "session_init"},
    {"restarted": True},                            # observed before the run moved to this account
    {"capability": "agent:codex"},                  # same account name, another subscription
    {"model": "claude-sonnet-5"},                   # another model
    {"age": timedelta(days=1, minutes=1)},          # before the current sign-in
])
async def test_runs_that_do_not_prove_the_account(listed, run):
    await listed.add("owner")
    age = run.pop("age", timedelta(hours=1))
    await _finished_run(99103, "owner", listed.now - age, **run)
    assert set(_proofs(await listed.read("owner")).values()) == {None}


async def _reports(at, email, **sign_in):
    """What the worker does after a login check: store the report, then a fresh list."""
    await record_status("claude-sub", "owner", LoginReport(True, email, "max"), at, **sign_in)
    async with get_session() as db:
        row = await db.get(AgentLoginStatusRow, ("claude-sub", "owner"))
        row.model_discovery = {**(row.model_discovery or {}), "listing": {
            "checked_at": at.isoformat(), "models": ["claude-sonnet-5-5"]}}
        return row.changed_at


async def _proven(listed):
    return _proofs(await listed.read("owner"))["claude-sonnet-5-5"]


async def test_another_mailbox_without_a_sign_out_starts_unproven(listed):
    hour = timedelta(hours=1)
    await _reports(listed.now - 9 * hour, "a@example.com")
    await _finished_run(99104, "owner", listed.now - 8 * hour, model="claude-sonnet-5-5-20261101")
    assert await _reports(listed.now - 7 * hour, "a@example.com") == listed.now - 9 * hour
    assert await _proven(listed) == "2026-12-23T05:00:00Z"
    assert await _reports(listed.now - 5 * hour, "b@example.com") == listed.now - 5 * hour
    assert await _proven(listed) is None
    # started under the first mailbox, answered after the change
    await _finished_run(99106, "owner", listed.now - 4 * hour, started=listed.now - 6 * hour)
    assert await _proven(listed) is None
    await _finished_run(99107, "owner", listed.now - 3 * hour)
    assert await _proven(listed) == "2026-12-23T10:00:00Z"


async def test_a_new_sign_in_with_the_same_mailbox_starts_unproven(listed):
    hour = timedelta(hours=1)
    began = await _reports(listed.now - 9 * hour, "a@example.com")
    await _finished_run(99108, "owner", listed.now - 8 * hour)
    # a cancelled console sign-in leaves the old login in place
    assert await _reports(listed.now - 7 * hour, "a@example.com", new_login=True) == began
    assert await _proven(listed) == "2026-12-23T05:00:00Z"
    at = listed.now - 6 * hour
    assert await _reports(at, "a@example.com", new_login=True, signed_in=True) == at
    assert await _proven(listed) is None
    await _finished_run(99109, "owner", listed.now - 5 * hour)
    assert await _proven(listed) == "2026-12-23T08:00:00Z"


async def test_a_login_without_a_mailbox_proves_nothing(listed):
    hour = timedelta(hours=1)
    began = await _reports(listed.now - 9 * hour, "a@example.com")
    await _finished_run(99110, "owner", listed.now - 8 * hour)
    for ago in (7, 6):                      # changed_at stays, whatever the number of checks
        assert await _reports(listed.now - ago * hour, None) == began
        assert await _proven(listed) is None
    await _finished_run(99111, "owner", listed.now - 5 * hour)
    assert await _proven(listed) is None
    # the mailbox is back: nobody knows whose the runs before that were
    assert await _reports(listed.now - 4 * hour, "a@example.com") == began
    assert await _reports(listed.now - 3 * hour, "a@example.com") == began
    assert await _proven(listed) is None
    await _finished_run(99112, "owner", listed.now - 2 * hour)
    assert await _proven(listed) == "2026-12-23T11:00:00Z"


async def test_a_mailbox_that_was_never_reported_starts_when_it_is(listed):
    hour = timedelta(hours=1)
    began = await _reports(listed.now - 9 * hour, None)
    assert await _reports(listed.now - 8 * hour, None) == began
    await _finished_run(99113, "owner", listed.now - 7 * hour)
    assert await _proven(listed) is None
    assert await _reports(listed.now - 6 * hour, "a@example.com") == listed.now - 6 * hour
    assert await _proven(listed) is None


async def test_the_worker_proof_counts_without_a_run(listed):
    await listed.add("owner")
    at = listed.now - timedelta(hours=1)
    async with get_session() as db:
        row = await db.get(AgentLoginStatusRow, ("claude-sub", "owner"))
        row.model_discovery = {
            "listing": {"checked_at": listed.now.isoformat(), "models": ["claude-haiku-5-5"]},
            "candidates": ["claude-haiku-5-5"],
            "proof": {"account": "owner", "billing": "subscription", "kind": "response",
                      "model": "claude-sub/claude-haiku-5-5", "verified_at": at.isoformat()}}
    assert _proofs(await listed.read("owner")) == {"claude-haiku-5-5": "2026-12-23T12:00:00Z"}


async def test_an_old_list_is_only_the_last_known_one(listed):
    await listed.add("owner", age=LISTING_CURRENT_FOR)
    assert (await listed.read("owner"))["account_models"]["current"] is True
    await listed.add("owner", age=LISTING_CURRENT_FOR + timedelta(seconds=1))
    shown = (await listed.read("owner"))["account_models"]
    assert shown["current"] is False and shown["checked_at"] == "2026-12-23T09:59:59Z" and shown["models"]


async def test_a_list_is_not_current_while_the_login_is_not_ok(listed):
    await listed.add("owner", seen=timedelta(minutes=21))
    stale = await listed.read("owner")
    assert stale["state"] == "stale" and stale["account_models"]["current"] is False
    await listed.add("claude-2")
    await _finished_run(99105, "claude-2", listed.now - timedelta(hours=1), outcome="failed")
    async with get_session() as db:
        failed = await db.get(AgentRunEventRow, (99105, 3))
        failed.payload = {"error_class": "subscription_disabled", "message": ""}
    broken = await listed.read("claude-2")
    assert broken["state"] == "broken" and broken["account_models"]["current"] is False
    await listed.add("claude-2", logged_in=False)
    out = await listed.read("claude-2")
    assert out["state"] == "logged_out" and out["account_models"] is None


async def test_a_list_is_not_current_while_the_mailbox_is_unknown(listed):
    minute = timedelta(minutes=1)

    async def current(ago: int, email: str | None) -> bool:
        await _reports(listed.now - ago * minute, email)
        shown = await listed.read("owner")
        assert shown["state"] == "ok" and shown["account_models"]["models"]
        return shown["account_models"]["current"]

    assert await current(15, "a@example.com") is True
    assert await current(10, None) is False            # the page still names the last known mailbox
    assert await current(5, "b@example.com") is True
    # a list read before the mailbox was seen again may be the other subscription's
    await _reports(listed.now - 4 * minute, None)
    await record_status("claude-sub", "owner", LoginReport(True, "b@example.com", "max"), listed.now)
    assert (await listed.read("owner"))["account_models"]["current"] is False


async def test_a_list_read_before_the_current_sign_in_is_dropped(listed):
    await listed.add("owner", age=timedelta(days=1, seconds=1))
    assert (await listed.read("owner"))["account_models"] is None


async def _measured(listed, account, subject, *, age=timedelta(0)):
    async with get_session() as db:
        row = await db.get(AgentLoginStatusRow, ("claude-sub", account))
        row.quota_reading = {"measured_at": (listed.now - age).isoformat(), "windows": [],
                             **({"subject": subject} if subject else {})}


async def test_two_labels_of_one_subscription_name_each_other(listed):
    await listed.add("owner")
    await listed.add("claude-2")
    assert (await listed.read("owner"))["shares_limits_with"] is None      # no measurement yet
    await _measured(listed, "owner", "digest-1")
    await _measured(listed, "claude-2", "digest-1")
    owner, second = await listed.read("owner"), await listed.read("claude-2")
    assert (owner["shares_limits_with"], second["shares_limits_with"]) == (["claude-2"], ["owner"])
    assert "digest-1" not in str(owner)
    await _measured(listed, "claude-2", "digest-2")
    assert (await listed.read("owner"))["shares_limits_with"] == []
    await _measured(listed, "claude-2", None)
    assert (await listed.read("claude-2"))["shares_limits_with"] is None
    assert (await listed.read("owner", "codex-sub"))["shares_limits_with"] is None


async def test_vivix_keeps_paid_credentials_separate_from_generation(owner, probe_calls, monkeypatch):
    response = await owner.get(PROVIDERS)
    entries = response.json()["catalogue"]
    assert next(entry for entry in entries if entry["provider"] == "vivix") == {
        "provider": "vivix", "capabilities": [], "scopes": ["llm:video"], "default_scope": "llm:video",
        "models": {}, "default_tier": "paid", "routing_status": "credential_only",
    }
    assert not default_models()["vivix"] and not usable_scopes_for_provider("vivix")
    assert vivix_runtime.get_runtime() is None

    requests = []

    def reply(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, str(request.url)))
        assert request.headers["Authorization"] == f"Bearer {CREDENTIAL}"
        return httpx.Response(200, json={"code": 0, "message": CREDENTIAL, "data": {"models": [
            {"name": "vivix-w1.2"}, {"name": "vivix-a1", "tag": "latest"},
        ]}})

    monkeypatch.setattr(management_providers, "VivixVideoTransport", lambda: VivixVideoTransport(
        http_transport=httpx.MockTransport(reply)))
    payload = {"provider": "vivix", "label": "Fixture Vivix", "token": CREDENTIAL}
    assert (await owner.post(KEYS, json={**payload, "tier": "free"})).status_code == 422
    assert (await owner.post(KEYS, json={**payload, "scopes": ["llm:chat"]})).status_code == 422
    created = await owner.post(KEYS, json=payload)
    assert created.status_code == 201 and CREDENTIAL not in created.text
    key = created.json()
    assert key["tier"] == "paid" and key["scopes"] == ["llm:video"]
    async with get_session() as db:
        row = await db.get(ApiKeyRow, key["id"])
        assert row.token_encrypted != CREDENTIAL and decrypt(row.token_encrypted) == CREDENTIAL
    assert (await owner.patch(f"{KEYS}/{key['id']}", json={"tier": "trial"})).status_code == 422
    assert (await owner.patch(f"{KEYS}/{key['id']}", json={"scopes": ["llm:chat"]})).status_code == 422
    assert not requests and not probe_calls
    tested = await owner.post(f"{KEYS}/{key['id']}/test")
    assert tested.json() == {"verdict": "alive", "http_status": None,
                             "entitled_models": ["vivix-a1:latest", "vivix-w1.2"]}
    assert CREDENTIAL not in tested.text and tested.headers["cache-control"] == "no-store"
    assert requests == [("GET", "https://api.vivix.ai/v1/models")] and not probe_calls


@pytest.mark.parametrize(("status", "body", "expected"), [
    (200, {"code": 0, "data": {"models": []}},
     {"verdict": "no_models", "http_status": None, "entitled_models": []}),
    (200, {"code": 10009}, {"verdict": "denied", "http_status": None}),
    (200, {"code": 10003}, {"verdict": "dead", "http_status": None}),
    (429, {}, {"verdict": "cooldown", "http_status": 429}),
    (200, {"code": 0, "data": {"models": [{"name": CREDENTIAL}]}},
     {"verdict": "unknown", "http_status": None}),
])
async def test_vivix_probe_distinguishes_entitlement_from_connectivity(
    owner, monkeypatch, status, body, expected,
):
    def reply(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET" and request.url.path == "/v1/models"
        return httpx.Response(status, json={**body, "message": CREDENTIAL})

    monkeypatch.setattr(management_providers, "VivixVideoTransport", lambda: VivixVideoTransport(
        http_transport=httpx.MockTransport(reply)))
    created = await owner.post(KEYS, json={"provider": "vivix", "label": "Fixture key", "token": CREDENTIAL})
    tested = await owner.post(f"{KEYS}/{created.json()['id']}/test")
    assert tested.status_code == 200 and tested.json() == expected and CREDENTIAL not in tested.text


async def test_provider_key_management_retains_business_state(owner, probe_calls, monkeypatch):
    async def probe(provider, token, account_id, *, billable):
        assert (provider, token, account_id, billable) == ("openai", "rotated-credential", None, True)
        return "alive", 200, f"upstream private detail {token}"

    monkeypatch.setattr(management_providers, "probe", probe)
    created = await owner.post(KEYS, json={"provider": "openai", "label": "Console fixture",
                                           "token": CREDENTIAL, "tier": "paid", "manual_req_limit": 42})
    assert created.status_code == 201
    assert created.headers["cache-control"] == "no-store"
    assert CREDENTIAL not in created.text
    key_id = created.json()["id"]
    url = f"{KEYS}/{key_id}"
    assert created.json()["manual_req_limit"] == 42
    assert (await owner.post(KEYS, json={"provider": "openai", "label": "Console fixture",
                                        "token": "duplicate-should-not-replace"})).status_code == 409
    assert probe_calls == [("openai", CREDENTIAL, None)]
    async with get_session() as session:
        row = await session.get(ApiKeyRow, key_id)
        ciphertext = row.token_encrypted
        assert decrypt(ciphertext) == CREDENTIAL
        assert row.discovered_req_limit == 50
        row.last_error = f"upstream secret: {CREDENTIAL}"

    inventory = await owner.get(PROVIDERS)
    assert inventory.status_code == 200 and inventory.headers["cache-control"] == "no-store"
    assert CREDENTIAL not in inventory.text and ciphertext not in inventory.text
    openai = next(provider for provider in inventory.json()["providers"] if provider["provider"] == "openai")
    assert openai["keys"][0]["id"] == key_id and openai["models"]
    assert openai["keys"][0]["axes"][0]["cap"] == 42
    choices = next(item for item in inventory.json()["catalogue"] if item["provider"] == "openai")
    assert "llm:chat" in choices["scopes"]

    edited = await owner.patch(url, json={"label": "Updated", "daily_cost_cap_usd": 4.0,
                                         "manual_req_limit": None, "is_reserve": True})
    assert edited.status_code == 200
    assert edited.json()["manual_req_limit"] is None and edited.json()["is_reserve"]
    assert (await owner.patch(url, json={"is_active": False})).json()["status"] == "disabled"
    assert (await owner.patch(url, json={"is_active": False})).json()["status"] == "disabled"
    assert (await owner.patch(url, json={"is_active": True})).json()["status"] == "alive"
    assert (await owner.patch(url, json={"token": "rotated-credential"})).status_code == 200
    assert probe_calls[-1] == ("openai", "rotated-credential", None)
    tested = await owner.post(f"{url}/test")
    assert tested.json() == {"verdict": "alive", "http_status": 200}
    assert "rotated-credential" not in tested.text
    deleted = await owner.delete(url)
    assert deleted.status_code == 204 and deleted.headers["cache-control"] == "no-store"
    assert (await owner.delete(url)).status_code == 404
    async with get_session() as session:
        assert await session.get(ApiKeyRow, key_id) is None
        audit = list(await session.scalars(select(AuditLogRow).order_by(AuditLogRow.id)))
        assert [event.action for event in audit] == [
            "key.create", "key.edit", "key.disable", "key.disable", "key.enable", "key.edit", "key.test", "key.delete"]
        assert all(event.actor == "vera-console" and CREDENTIAL not in repr(event.metadata_) for event in audit)


async def test_invalid_inputs_and_scope_fail_without_echo(owner, monkeypatch):
    invalid = await owner.post(KEYS, json={"provider": "openai", "label": "fixture", "token": [CREDENTIAL]})
    assert invalid.status_code == 422 and invalid.headers["cache-control"] == "no-store"
    assert CREDENTIAL not in invalid.text
    malformed = await owner.post(KEYS, content='{"token":"' + CREDENTIAL,
                                 headers={"Content-Type": "application/json"})
    assert malformed.status_code == 422 and CREDENTIAL not in malformed.text
    name_validation = await owner.post(KEYS, json={"provider": "openai", "label": "fixture",
                                                  "token": CREDENTIAL, CREDENTIAL: "value"})
    assert name_validation.status_code == 422 and CREDENTIAL not in name_validation.text
    assert (await owner.post(KEYS, json={"provider": "gemini", "label": "fixture", "token": CREDENTIAL,
                                        "scopes": ["admin"]})).status_code == 422
    assert (await owner.post(KEYS, json={"provider": "unknown", "label": "fixture",
                                        "token": CREDENTIAL})).status_code == 422
    assert (await owner.post(KEYS, json={"provider": "cloudflare", "label": "fixture",
                                        "token": CREDENTIAL, "account_id": "../invalid"})).status_code == 422
    monkeypatch.setattr(get_settings(), "CONSOLE_MANAGEMENT_SCOPES", "projects:read")
    assert (await owner.get(PROVIDERS)).status_code == 403
    assert (await owner.get(SUBSCRIPTIONS)).status_code == 403
    assert (await owner.post(OWNER_LOGIN)).status_code == 403
    owner.headers["X-Console-Key"] = "wrong"
    assert (await owner.get(PROVIDERS)).status_code == 401
    assert (await owner.get(SUBSCRIPTIONS)).status_code == 401


async def test_subscription_worker_sign_in_reuses_active_session_and_seals_code(owner):
    before = await owner.get(SUBSCRIPTIONS)
    assert before.status_code == 200
    assert {row["state"] for row in before.json()["accounts"]} == {"unknown"}
    assert (await owner.get(OWNER_LOGIN)).json() is None
    assert (await owner.post(f"{SUBSCRIPTIONS}/codex-sub/missing/login")).status_code == 404
    started = (await owner.post(OWNER_LOGIN)).json()
    session_id = started["id"]
    assert started["state"] == ls.REQUESTED and started["auth_url"] is None
    assert (await owner.post(OWNER_LOGIN)).json()["id"] == session_id
    worker_key = new_key()
    authorization_url = "https://auth.openai.com/oauth/authorize?test=one-time"
    assert await ls.advance(session_id, (ls.REQUESTED,), state=ls.AWAITING,
                            verify_url=authorization_url, public_key=public_pem(worker_key),
                            message="sensitive worker text", user_code="stale legacy value")
    waiting = await owner.get(OWNER_LOGIN)
    assert waiting.json()["auth_url"] == authorization_url and waiting.json()["expires_at"]
    assert waiting.json()["wants_code"] is True and waiting.headers["cache-control"] == "no-store"
    assert "sensitive worker text" not in waiting.text and "stale legacy value" not in waiting.text
    assert "PUBLIC KEY" not in waiting.text
    code_url = f"{SUBSCRIPTIONS}/login/{session_id}/code"
    fake_paste = "http://127.0.0.1:1455/auth/callback?code=local-fake-owner-code&state=test"
    malformed = await owner.post(code_url, json={"code": [fake_paste]})
    assert malformed.status_code == 422 and "local-fake-owner-code" not in malformed.text
    submitted = await owner.post(code_url, json={"code": fake_paste})
    assert submitted.status_code == 200 and submitted.json()["state"] == ls.CODE_SUBMITTED
    assert submitted.json()["auth_url"] is None and authorization_url not in submitted.text
    assert fake_paste not in submitted.text and "code_sealed" not in submitted.json()
    assert (await owner.post(code_url, json={"code": fake_paste})).status_code == 409
    sealed = await ls.take_code(session_id)
    assert sealed is not None and unseal(worker_key, sealed) == fake_paste
    cancelled = await owner.post(f"{SUBSCRIPTIONS}/login/{session_id}/cancel")
    assert cancelled.json()["state"] == ls.CANCELLED
    assert (await owner.post(f"{SUBSCRIPTIONS}/login/{session_id}/cancel")).status_code == 409
    assert (await owner.get(SUBSCRIPTIONS)).json()["accounts"][-1]["login"]["state"] == ls.CANCELLED


async def test_subscription_ignores_stale_and_untrusted_link(owner):
    session_id = (await owner.post(OWNER_LOGIN)).json()["id"]
    assert await ls.advance(session_id, (ls.REQUESTED,), state=ls.AWAITING,
                            verify_url="https://malicious.invalid/oauth")
    panel = (await owner.get(OWNER_LOGIN)).json()
    assert panel["auth_url"] is None and panel["wants_code"] is False
    async with get_session() as session:
        row = await session.get(AgentLoginSessionRow, session_id)
        row.verify_url = "https://auth.openai.com/oauth/authorize?dummy=one-time"
        row.updated_at -= timedelta(hours=1)
    panel = (await owner.get(OWNER_LOGIN)).json()
    assert panel["auth_url"] is None and panel["wants_code"] is False
    assert await ls.cancel_session(session_id)
    async with get_session() as session:
        row = await session.get(AgentLoginSessionRow, session_id)
        row.updated_at -= timedelta(hours=2)
    assert (await owner.get(OWNER_LOGIN)).json() is None


async def test_quota_discovery_ignores_a_replaced_credential(owner, probe_calls):
    created = await owner.post(KEYS, json={"provider": "openai", "label": "Stale discovery", "token": CREDENTIAL})
    key_id = created.json()["id"]
    async with get_session() as session:
        row = await session.get(ApiKeyRow, key_id)
        previous_ciphertext = row.token_encrypted
    await owner.patch(f"{KEYS}/{key_id}", json={"token": "credential-after-discovery"})
    async with get_session() as session:
        row = await session.get(ApiKeyRow, key_id)
        row.discovered_req_limit = 75
    await auto_discover.discover_and_store(key_id, "openai", CREDENTIAL, expected_ciphertext=previous_ciphertext)
    async with get_session() as session:
        row = await session.get(ApiKeyRow, key_id)
        assert row.discovered_req_limit == 75


async def test_concurrent_subscription_start_keeps_one_active_postgres(owner):
    import asyncio

    async with get_session() as session:
        if session.get_bind().dialect.name != "postgresql":
            pytest.skip("PostgreSQL transaction lock")
    first, second = await asyncio.gather(owner.post(OWNER_LOGIN), owner.post(OWNER_LOGIN))
    assert first.status_code == second.status_code == 200
    assert first.json()["id"] == second.json()["id"]
    async with get_session() as session:
        rows = (await session.scalars(select(AgentLoginSessionRow))).all()
        assert len(rows) == 1
