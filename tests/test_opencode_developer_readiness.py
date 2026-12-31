"""Verify the Kimi developer fails closed without a workspace, known Go limits or the owner's word on the balance."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from aibroker.agent import git_client
from aibroker.agent.executor_repo import ExecutorRepoError
from aibroker.routes import agent as routes

WINDOWS = [{"window": "5h", "percent_used": 1.0, "limited": False}]


@pytest.mark.parametrize(("enabled", "go", "mounted"), [
    (False, True, True), (True, False, True), (True, True, False),
])
async def test_opencode_workspace_readiness_stops_before_rpc(monkeypatch, tmp_path, enabled, go, mounted):
    monkeypatch.setattr(git_client, "get_settings", lambda: SimpleNamespace(
        AGENT_EXECUTOR_OPENCODE_ENABLED=enabled, opencode_runs=go,
        AGENT_EXECUTOR_WORKSPACE_ROOT=str(tmp_path)))
    mount = Mock(return_value=mounted)
    rpc = AsyncMock()
    monkeypatch.setattr(git_client, "opencode_workspace_mounted", mount)
    monkeypatch.setattr(git_client, "_call", rpc)

    assert await git_client.opencode_executor_projects() == []
    rpc.assert_not_awaited()
    if not (enabled and go):
        mount.assert_not_called()


@pytest.mark.parametrize(("answer", "error", "expected"), [
    ({"opencode_ready": False, "projects": ["muai"]}, None, []),
    ({"opencode_ready": True, "projects": ["muai", 42, "sniffer"]}, None, ["muai", "sniffer"]),
    (None, ExecutorRepoError("unavailable"), []),
])
async def test_opencode_workspace_readiness_requires_health_on_private_socket(
        monkeypatch, tmp_path, answer, error, expected):
    monkeypatch.setattr(git_client, "get_settings", lambda: SimpleNamespace(
        AGENT_EXECUTOR_OPENCODE_ENABLED=True, opencode_runs=True,
        AGENT_EXECUTOR_WORKSPACE_ROOT=str(tmp_path)))
    monkeypatch.setattr(git_client, "opencode_workspace_mounted", lambda _root: True)
    rpc = AsyncMock(return_value=answer, side_effect=error)
    monkeypatch.setattr(git_client, "_call", rpc)

    assert await git_client.opencode_executor_projects() == expected
    rpc.assert_awaited_once_with("health", socket=git_client.GIT_API_SOCKET, timeout_s=2.0)


@pytest.mark.parametrize(("enabled", "account", "verified", "served", "proof", "error", "expected"), [
    (False, "ok", True, ["muai"], {"windows": WINDOWS, "problem": None}, None, []),
    (True, None, True, ["muai"], {"windows": WINDOWS, "problem": None}, None, []),
    (True, "login_unconfirmed", True, ["muai"], {"windows": WINDOWS, "problem": None}, None, []),
    (True, "ok", False, ["muai"], {"windows": WINDOWS, "problem": None}, None, []),
    (True, "ok", True, [], {"windows": WINDOWS, "problem": None}, None, []),
    (True, "ok", True, ["muai"], None, routes.opencode_login.BoxError("unavailable"), []),
    (True, "ok", True, ["muai"], {"windows": [], "problem": None}, None, []),
    (True, "ok", True, ["muai"], {"windows": WINDOWS, "problem": "limit"}, None, []),
    (True, "ok", True, ["muai", "not-granted", "not-served-by-profile"],
     {"windows": WINDOWS, "problem": None}, None, ["muai"]),
])
async def test_opencode_readiness_requires_known_limits_and_intersection_of_project_scopes(
        monkeypatch, enabled, account, verified, served, proof, error, expected):
    cfg = SimpleNamespace(
        enabled_for=lambda capability: enabled and capability == "agent:opencode",
        keys_of=lambda project_id: ["muai", "not-mounted", "not-served-by-profile"] if project_id == 17 else [],
        serves=lambda capability, key: capability == "agent:opencode" and key != "not-served-by-profile",
    )
    monkeypatch.setattr(routes.get_settings(), "AGENT_OPENCODE_BALANCE_OFF_CONFIRMED", "2027-01-01 owner")
    monkeypatch.setattr(routes, "executor_profile_config", lambda: cfg)
    account_read = AsyncMock(return_value=None if account is None else SimpleNamespace(quota_unknown=account))
    monkeypatch.setattr(routes, "executor_account", account_read)
    model = Mock(return_value=verified)
    monkeypatch.setattr(routes, "subscription_model_verified", model)
    workspace = AsyncMock(return_value=served)
    monkeypatch.setattr(routes, "opencode_executor_projects", workspace)
    check = AsyncMock(return_value=proof, side_effect=error)
    monkeypatch.setattr(routes.opencode_login, "call", check)

    assert await routes._opencode_ready_projects(17) == expected
    if not enabled:
        account_read.assert_not_awaited()
    else:
        account_read.assert_awaited_once_with(cfg, "agent:opencode", 17)
    if account not in (None, "login_unconfirmed") and enabled:
        model.assert_called_once_with("opencode-sub/kimi-k3.1-pro")
    if enabled and account not in (None, "login_unconfirmed") and verified and served:
        check.assert_awaited_once_with("GET", "/v1/developer/check", timeout=20)
    else:
        check.assert_not_awaited()


async def test_opencode_developer_is_closed_without_the_owners_word(monkeypatch):
    monkeypatch.setattr(routes.get_settings(), "AGENT_OPENCODE_BALANCE_OFF_CONFIRMED", " ")
    monkeypatch.setattr(routes, "executor_profile_config",
                        lambda: SimpleNamespace(enabled_for=lambda _capability: True))
    account = AsyncMock()
    monkeypatch.setattr(routes, "executor_account", account)

    assert await routes._opencode_ready_projects(17) == []
    account.assert_not_awaited()
