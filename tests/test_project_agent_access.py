"""Agent access ticked on the dashboard (projects.agent_*, migration 026): the runtime snapshot
(agent/project_access.py), how it combines with the env allowlist/policy, and the Settings-tab form."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from aibroker.agent import events as ev
from aibroker.agent import policy as pol
from aibroker.agent import project_access as pa
from aibroker.agent.constants import project_allowed
from aibroker.agent.executor import ExecConfig, execute_run
from aibroker.agent.fake import FakeAgentCLI
from aibroker.agent.policy import policy_for, policy_violation
from aibroker.agent.registry import clear_adapters, register_adapter
from aibroker.agent.runs import create_run
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import DeepJobRow, ProjectRow
from aibroker.main import app
from tests import dash_seed as ds

client = TestClient(app, headers=ds.same_origin())


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(pa, "_snapshot", {})
    monkeypatch.setattr(get_settings(), "AGENT_ALLOWED_PROJECT_IDS", "")
    _env_policy(monkeypatch, {})


def _env_policy(monkeypatch, table: dict) -> None:
    raw = json.dumps(table)
    monkeypatch.setattr(pol, "get_settings", lambda: SimpleNamespace(AGENT_PROJECT_POLICY=raw))


async def _project(pid: int, **agent) -> None:
    async with get_session() as s:
        s.add(ds.project(pid, f"agent{pid}", **agent))


async def test_a_ticked_project_is_allowed_after_a_refresh_without_any_env():
    await _project(9701, agent_enabled=True)
    await _project(9702)
    assert not project_allowed(9701)                       # nothing loaded yet: fail closed
    await pa.refresh_access()
    assert project_allowed(9701) and not project_allowed(9702)


async def test_clearing_the_box_closes_the_project_on_the_next_refresh():
    await _project(9703, agent_enabled=True)
    await pa.refresh_access()
    async with get_session() as s:
        (await s.get(ProjectRow, 9703)).agent_enabled = False
    await pa.refresh_access()
    assert not project_allowed(9703)


async def test_env_allowlist_still_admits_a_project_with_the_box_clear(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_ALLOWED_PROJECT_IDS", "9704")
    await _project(9704)
    await pa.refresh_access()
    assert project_allowed(9704)


async def test_dashboard_policy_replaces_the_env_entry(monkeypatch):
    _env_policy(monkeypatch, {"9705": {"models": ["claude-sonnet-5-5"], "accounts": ["owner"]}})
    await _project(9705, agent_enabled=True, agent_models=["claude-opus-5-5"],
                   agent_accounts=["claude-2", "owner"])
    await pa.refresh_access()
    policy = policy_for(9705)
    assert policy.models == {"claude-opus-5-5"}
    assert policy.ordered_accounts() == ("claude-2", "owner")
    assert policy_violation(9705, "claude-sonnet-5-5", "owner") == "model_not_allowed"
    assert policy_violation(9705, "claude-opus-5-5", "claude-2") is None


async def test_without_a_dashboard_policy_the_env_entry_applies(monkeypatch):
    _env_policy(monkeypatch, {"9706": {"models": ["claude-sonnet-5-5"], "accounts": ["owner"]}})
    await _project(9706, agent_enabled=True, agent_models=["claude-opus-5-5"])   # no account
    await pa.refresh_access()
    assert policy_for(9706).models == {"claude-sonnet-5-5"}
    assert policy_for(9707) is None


async def test_a_failed_refresh_keeps_the_last_snapshot(monkeypatch):
    await _project(9708, agent_enabled=True)
    await pa.refresh_access()

    async def boom():
        raise RuntimeError("db down")
    monkeypatch.setattr(pa, "refresh_access", boom)
    stop = asyncio.Event()
    task = asyncio.create_task(pa.access_refresh_loop(stop, interval=0.01))
    await asyncio.sleep(0.05)
    stop.set()
    await asyncio.wait_for(task, timeout=1)
    assert project_allowed(9708)


async def test_worker_rereads_the_table_before_refusing_a_freshly_ticked_project(tmp_path):
    # The box was ticked a moment ago: this worker's snapshot is still empty (fixture) and the
    # env allowlist is empty. The run must start, not fail with project_not_allowed.
    await _project(9709, agent_enabled=True, agent_models=["claude-sonnet-5-5"],
                   agent_accounts=["owner"])
    rid, _ = await create_run(
        project=SimpleNamespace(id=9709), capability="agent:claude", prompt="p", task_id="t",
        account_id="owner", session_id=None, idempotency_key=None, wall_timeout_s=30,
        idle_timeout_s=30, allowed_tools=[], model="claude-sonnet-5-5")
    async with get_session() as s:
        (await s.get(DeepJobRow, rid)).status = "running"
    clear_adapters()
    fake = FakeAgentCLI([ev.RunCompleted(final_text="ok")])
    register_adapter("agent:claude", lambda: fake)
    try:
        cfg = ExecConfig(workspace_root=str(tmp_path), env={}, paid_continuation_verified_off=True)
        assert await execute_run(rid, cfg) == "completed"
    finally:
        clear_adapters()


def test_form_values_keep_only_known_models_and_accounts_in_preference_order():
    known = ["claude-opus-5-5", "gpt-6.1-sol"]
    assert pa.clean_models(["gpt-6.1-sol", "evil", "*", "gpt-6.1-sol"], known) == ("gpt-6.1-sol", "*")
    assert pa.clean_accounts(["owner", "root", "claude-2"]) == ("claude-2", "owner")


# ─── dashboard Settings tab ─────────────────────────────────────────────────


def test_settings_tab_shows_the_agent_card_with_current_boxes():
    ds.seed(ds.project(1, "stepan", agent_enabled=True, agent_accounts=["owner"]))
    body = ds.get(client, "/dashboard/projects/1", params={"tab": "settings"}).text
    assert 'action="/dashboard/projects/1/agent"' in body
    assert 'name="agent_enabled" value="1" checked' in body
    assert 'name="agent_accounts" value="codex-sub/owner"' in body
    assert 'name="agent_accounts" value="claude-sub/claude-2">' in body
    assert 'name="agent_models"' not in body
    assert "Claude Code subscription" in body and "Codex subscription" in body
    assert "llm:agent" in body                               # the scope warning is shown


def test_saving_the_card_stores_clean_values_and_opens_the_project_at_once():
    ds.seed(ds.project(1, "stepan", allowed_scopes=["llm:chat", "llm:agent"]))
    r = client.post("/dashboard/projects/1/agent", cookies=ds.cookies(), follow_redirects=False,
                    data={"agent_enabled": "1", "agent_models": ["*", "nope"],
                          "agent_accounts": ["owner", "claude-2", "x"],
                          "next": "/dashboard/projects/1?tab=settings"})
    assert r.status_code == 303 and "updated" in r.headers["location"]

    async def stored():
        async with get_session() as s:
            return (await s.execute(select(ProjectRow.agent_enabled, ProjectRow.agent_models,
                                           ProjectRow.agent_accounts)
                                    .where(ProjectRow.id == 1))).one()
    assert tuple(ds.run(stored())) == (True, ["*"], ["claude-2", "owner"])
    assert project_allowed(1)                                # this process refreshed on save


def test_allowed_without_models_or_accounts_warns():
    ds.seed(ds.project(1, "stepan"))
    r = client.post("/dashboard/projects/1/agent", cookies=ds.cookies(), follow_redirects=False,
                    data={"agent_enabled": "1", "next": "/dashboard/projects/1?tab=settings"})
    assert r.status_code == 303 and "agent_policy_missing" in r.headers["location"]


def test_saving_needs_the_owner_session():
    ds.seed(ds.project(1, "stepan"))
    r = client.post("/dashboard/projects/1/agent", follow_redirects=False,
                    data={"agent_enabled": "1"})
    assert r.status_code == 401

    async def enabled():
        async with get_session() as s:
            return (await s.get(ProjectRow, 1)).agent_enabled
    assert ds.run(enabled()) is False



async def test_account_only_empty_does_not_fall_back_to_env(monkeypatch):
    _env_policy(monkeypatch, {"9710": {"models": ["*"], "accounts": ["owner"]}})
    await _project(9710, agent_enabled=True, agent_models=["@accounts-v1"], agent_accounts=[])
    await pa.refresh_access()
    assert policy_violation(9710, "claude-sonnet-5-5", "owner", "agent:claude") == "account_not_allowed"


async def test_account_only_owner_is_provider_scoped_and_allows_catalog_models():
    await _project(9711, agent_enabled=True, agent_models=["@accounts-v1"],
                   agent_accounts=["codex-sub/owner"])
    await pa.refresh_access()
    assert policy_violation(9711, "gpt-6.1-sol", "owner", "agent:codex") is None
    assert policy_violation(9711, "claude-sonnet-5-5", "owner", "agent:claude") == "account_not_allowed"
    assert policy_violation(9711, "unknown", "owner", "agent:codex") == "model_not_allowed"
    assert policy_violation(9711, "*", "owner", "agent:codex") == "model_not_allowed"
    assert policy_for(9711).ordered_accounts("agent:claude") == ()


async def test_explicit_disable_overrides_env_allowlist(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_ALLOWED_PROJECT_IDS", "9712")
    await _project(9712, agent_enabled=False, agent_models=["@accounts-v1"],
                   agent_accounts=["claude-sub/owner"])
    await pa.refresh_access()
    assert not project_allowed(9712)


def test_account_only_save_requires_confirmation_and_preserves_legacy():
    ds.seed(ds.project(1, "stepan", agent_models=["claude-sonnet-5-5"], agent_accounts=["owner"]))
    r = client.post("/dashboard/projects/1/agent", cookies=ds.cookies(), follow_redirects=False,
                    data={"agent_enabled": "1", "agent_access_mode": "accounts-v1",
                          "agent_accounts": ["codex-sub/owner"]})
    assert "Confirm" in r.headers["location"]

    async def stored():
        async with get_session() as s:
            row = await s.get(ProjectRow, 1)
            return row.agent_models, row.agent_accounts
    assert ds.run(stored()) == (["claude-sonnet-5-5"], ["owner"])


def test_confirmed_account_only_save_keeps_scopes_and_budget():
    ds.seed(ds.project(1, "stepan", allowed_scopes=["llm:chat"], daily_cost_cap_usd=3))
    r = client.post("/dashboard/projects/1/agent", cookies=ds.cookies(), follow_redirects=False,
                    data={"agent_enabled": "1", "agent_access_mode": "accounts-v1",
                          "confirm_account_access": "1", "agent_accounts": ["codex-sub/owner"]})
    assert "updated" in r.headers["location"]

    async def stored():
        async with get_session() as s:
            row = await s.get(ProjectRow, 1)
            return row.agent_models, row.agent_accounts, row.allowed_scopes, row.daily_cost_cap_usd
    models, accounts, scopes, cap = ds.run(stored())
    assert models == ["@accounts-v1"] and accounts == ["codex-sub/owner"]
    assert scopes == ["llm:chat"] and cap == 3


def test_account_only_empty_save_is_persisted_and_stale_legacy_form_is_refused():
    ds.seed(ds.project(1, "stepan", agent_enabled=True, agent_models=["@accounts-v1"],
                       agent_accounts=["codex-sub/owner"]))
    r = client.post("/dashboard/projects/1/agent", cookies=ds.cookies(), follow_redirects=False,
                    data={"agent_enabled": "1", "agent_access_mode": "accounts-v1",
                          "confirm_account_access": "1"})
    assert "access+denied" in r.headers["location"] or "access%20denied" in r.headers["location"]
    assert pa.access_for(1).account_only and pa.access_for(1).accounts == ("@none",)
    r = client.post("/dashboard/projects/1/agent", cookies=ds.cookies(), follow_redirects=False,
                    data={"agent_enabled": "1", "agent_models": ["*"], "agent_accounts": ["owner"]})
    assert "Reload" in r.headers["location"]
    assert pa.access_for(1).account_only and pa.access_for(1).accounts == ("@none",)


async def test_unloaded_snapshot_blocks_env_and_failed_initial_refresh(monkeypatch):
    monkeypatch.setattr(pa, "_snapshot", None)
    monkeypatch.setattr(get_settings(), "AGENT_ALLOWED_PROJECT_IDS", "9713")
    _env_policy(monkeypatch, {"9713": {"models": ["*"], "accounts": ["owner"]}})
    assert not project_allowed(9713)
    assert policy_for(9713) is None
    async def boom():
        raise RuntimeError("db down")
    monkeypatch.setattr(pa, "refresh_access", boom)
    stop = asyncio.Event()
    task = asyncio.create_task(pa.access_refresh_loop(stop, interval=0.01))
    await asyncio.sleep(0.03)
    stop.set()
    await task
    assert not pa.snapshot_loaded()
    assert not project_allowed(9713) and policy_for(9713) is None


def test_serialized_empty_override_is_fail_closed_for_legacy_policy():
    # Legacy policy_for applies env only when models or accounts are empty.
    legacy_access = pa.AgentAccess(False, ("@accounts-v1",), ("@none",))
    assert legacy_access.has_policy
    legacy_policy = pol.ProjectPolicy(frozenset(legacy_access.models),
                                      frozenset(legacy_access.accounts))
    assert not legacy_policy.allows_model("gpt-6.1-sol")
    assert not legacy_policy.allows_candidate("gpt-6.1-sol", "agent:codex")


def test_account_selection_is_always_open():
    ds.seed(ds.project(1, "stepan"))
    page = client.get("/dashboard/projects/1?tab=settings", cookies=ds.cookies())
    assert page.status_code == 200
    section = page.text.split('id="agent-access"', 1)[1].split("</section>", 1)[0]
    assert '<fieldset class="stack">' in section
    assert "locked until" not in section
    r = client.post("/dashboard/projects/1/agent", cookies=ds.cookies(), follow_redirects=False,
                    data={"agent_enabled": "1", "agent_access_mode": "accounts-v1",
                          "confirm_account_access": "1", "agent_accounts": ["codex-sub/owner"]})
    assert "rollout" not in r.headers["location"]


@pytest.mark.parametrize("mode", ["", "accounts-v1"])
def test_agent_save_locks_policy_row_before_reading_marker(monkeypatch, mode):
    from sqlalchemy.ext.asyncio import AsyncSession

    ds.seed(ds.project(1, "stepan"))
    original = AsyncSession.get
    locks = []

    async def checked_get(self, entity, ident, **kwargs):
        if entity is ProjectRow and ident == 1:
            locks.append(kwargs.get("with_for_update"))
        return await original(self, entity, ident, **kwargs)

    monkeypatch.setattr(AsyncSession, "get", checked_get)
    data = {"agent_enabled": "1", "agent_accounts": ["owner"], "agent_models": ["*"]}
    if mode:
        data.update(agent_access_mode=mode, confirm_account_access="1",
                    agent_accounts=["codex-sub/owner"])
    response = client.post("/dashboard/projects/1/agent", cookies=ds.cookies(),
                           follow_redirects=False, data=data)
    assert "updated" in response.headers["location"]
    assert locks == [True]
