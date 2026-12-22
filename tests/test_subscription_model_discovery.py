from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from aibroker.agent import events as ev
from aibroker.agent import model_discovery as discovery
from aibroker.agent.login_identity import LoginReport
from aibroker.agent.login_status import current_model_proof, record_status
from aibroker.db import get_session
from aibroker.db.models import AgentLoginStatusRow


@pytest.mark.asyncio
async def test_claude_does_not_attempt_discovery_without_billing_approval(monkeypatch):
    monkeypatch.setattr(discovery.get_settings(), "AGENT_SUBSCRIPTION_DISCOVERY_ENABLED", True)
    monkeypatch.setattr(discovery.get_settings(), "AGENT_PAID_CONTINUATION_VERIFIED_OFF", False)
    build_adapter, refresh = Mock(), AsyncMock()
    monkeypatch.setattr(discovery, "ClaudeCLI", build_adapter)
    monkeypatch.setattr(discovery, "_refresh", refresh)
    await discovery.refresh_worker_models("claude-sub", "owner")
    assert await discovery._canary("claude-sub", "owner", "haiku") is None
    refresh.assert_not_awaited()
    build_adapter.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", [None, discovery.AuthAttestation("chatgpt", discovery.SUBSCRIPTION_PROVIDER),
                                  discovery.AuthAttestation("claude.ai", "other")])
async def test_canary_refuses_unknown_oauth_attestation(monkeypatch, auth):
    s = discovery.get_settings()
    monkeypatch.setattr(s, "AGENT_PAID_CONTINUATION_VERIFIED_OFF", True)
    adapter = Mock()
    adapter.attestation.return_value = auth
    monkeypatch.setattr(discovery, "ClaudeCLI", lambda: adapter)
    monkeypatch.setattr(discovery, "check_billing_mode", AsyncMock(return_value=("subscription", None)))
    assert await discovery._canary("claude-sub", "owner", "haiku") is None
    adapter.start.assert_not_called()


@pytest.mark.parametrize("provider,model,setting,source,kind,actual", [
    ("codex-sub", "gpt-6.2-terra", "AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF",
     "codex.app_server.thread_start", "thread_config", "gpt-6.2-terra"),
    ("claude-sub", "haiku", "AGENT_PAID_CONTINUATION_VERIFIED_OFF",
     "claude.assistant.message", "response", "claude-haiku-5-5"),
])
@pytest.mark.asyncio
async def test_canary_only_sends_fixed_synthetic_prompt_without_tools(
    monkeypatch, provider, model, setting, source, kind, actual,
):
    monkeypatch.setattr(discovery.get_settings(), setting, True)
    billing = AsyncMock(return_value=("subscription", None))
    monkeypatch.setattr(discovery, "check_billing_mode", billing)
    adapter = Mock()
    adapter.attestation.return_value = (
        discovery.AuthAttestation("chatgpt", discovery.SUBSCRIPTION_PROVIDER)
        if provider == "codex-sub" else discovery.AuthAttestation("claude.ai", "firstParty"))
    monkeypatch.setattr(discovery, "CodexCLI", lambda: adapter)
    monkeypatch.setattr(discovery, "ClaudeCLI", lambda: adapter)
    paths = []

    async def stream(run):
        assert run.prompt == "Reply with exactly OK."
        assert run.no_shell and run.model == model and run.account_id == "owner"
        assert not run.allowed_tools and not run.client_tools and not run.attachments
        workspace = Path(run.workspace)
        assert not list(workspace.iterdir())
        paths.append(workspace)
        yield ev.ModelObserved(model=actual, kind=kind, source=source)
        yield ev.RunCompleted(final_text="OK")

    monkeypatch.setattr(discovery, "run_tool_turn", lambda _adapter, run: stream(run))
    adapter.start = stream
    proof = await discovery._canary(provider, "owner", model)
    assert proof and proof[0] == actual
    assert billing.await_args.kwargs["verified_off"] is True
    assert paths and not paths[0].exists()


@pytest.mark.parametrize("provider,pin,source,kind,observed,tail,expected", [
    ("codex-sub", "gpt-6.2-terra", "codex.app_server.thread_start", "thread_config",
     "gpt-6.2-terra", (), ("gpt-6.2-terra", "configured_and_completed")),
    ("codex-sub", "gpt-6.2-terra", "codex.app_server.thread_start", "thread_config",
     "gpt-6.1-terra", (), None),
    ("codex-sub", "gpt-6.2-terra", "codex.app_server.thread_start", "thread_config",
     "gpt-6.2-terra", (ev.ModelRerouted(from_model="a", to_model="b", source="codex_app_server"),), None),
    ("claude-sub", "haiku", "claude.system.init", "session_init", "claude-haiku-5-5", (), None),
    ("claude-sub", "haiku", "claude.assistant.message", "response", "claude-haiku-5-5", (),
     ("claude-haiku-5-5", "response")),
    ("claude-sub", "haiku", "claude.assistant.message", "response", "claude-sonnet-5-5", (), None),
    ("claude-sub", "haiku", "claude.assistant.message", "response", "claude-haiku-5-5",
     (ev.RunFailed(error_class="billing_mode_refused"),), None),
])
@pytest.mark.asyncio
async def test_evidence_requires_a_completed_expected_model(provider, pin, source, kind,
                                                          observed, tail, expected):
    async def stream():
        yield ev.ModelObserved(model=observed, kind=kind, source=source)
        for event in tail:
            yield event
        yield ev.RunCompleted(final_text="OK")

    assert await discovery._completed_proof(provider, pin, stream()) == expected


@pytest.mark.asyncio
async def test_worker_keeps_unproven_catalog_out_of_verified_model(monkeypatch):
    s = discovery.get_settings()
    monkeypatch.setattr(s, "AGENT_SUBSCRIPTION_DISCOVERY_ENABLED", True)
    monkeypatch.setattr(s, "AGENT_SUBSCRIPTION_CODEX_ENABLED", True)
    probe = AsyncMock(return_value=("gpt-6.2-terra", "gpt-6.10-terra", "gpt-8.0-sol"))
    canary = AsyncMock(return_value=None)
    monkeypatch.setattr(discovery, "probe_codex_models", probe)
    monkeypatch.setattr(discovery, "_canary", canary)
    now = datetime.now(UTC).replace(tzinfo=None)
    await record_status("codex-sub", "owner", LoginReport(True, "original@example.com"), now)
    await discovery.refresh_worker_models("codex-sub", "owner")
    await discovery.refresh_worker_models("codex-sub", "owner")
    probe.assert_awaited_once()
    canary.assert_awaited_once_with("codex-sub", "owner", "gpt-6.10-terra")
    async with get_session() as db:
        login = await db.get(AgentLoginStatusRow, ("codex-sub", "owner"))
        assert login.model_discovery["candidates"] == list(probe.return_value)
        assert current_model_proof(login, now) is None
        login.model_discovery_at = None
    canary.return_value = ("gpt-6.10-terra", "configured_and_completed")
    await discovery.refresh_worker_models("codex-sub", "owner")
    async with get_session() as db:
        login = await db.get(AgentLoginStatusRow, ("codex-sub", "owner"))
        checked = datetime.now(UTC).replace(tzinfo=None)
        assert current_model_proof(login, checked) == "codex-sub/gpt-6.10-terra"
        login.checked_at = checked + timedelta(hours=37)
        assert current_model_proof(login, login.checked_at) is None
    await record_status("codex-sub", "owner", LoginReport(True, "next@example.com"))
    async with get_session() as db:
        login = await db.get(AgentLoginStatusRow, ("codex-sub", "owner"))
        assert login.model_discovery is None
        assert login.model_discovery_at is None


async def test_failure_keeps_prior_proof_without_extending_it(monkeypatch):
    now = datetime.now(UTC).replace(tzinfo=None)
    prior = {"proof": {"verified_at": (now - timedelta(hours=11)).isoformat()}}
    monkeypatch.setattr(discovery, "_canary", AsyncMock(return_value=None))
    for catalog in (None, (), ("gpt-9-sol",), ("gpt-7.1-terra",)):
        monkeypatch.setattr(discovery, "probe_codex_models", AsyncMock(return_value=catalog))
        current = await discovery._refresh("codex-sub", "owner", prior, now)
        assert current["proof"] == prior["proof"]
    discovery._canary.assert_awaited_once()


async def test_discovery_never_uses_another_worker_login(monkeypatch):
    settings = discovery.get_settings()
    monkeypatch.setattr(settings, "AGENT_ACCOUNT_ID", "owner")
    monkeypatch.setattr(settings, "AGENT_SUBSCRIPTION_DISCOVERY_ENABLED", True)
    monkeypatch.setattr(settings, "AGENT_PAID_CONTINUATION_VERIFIED_OFF", True)
    lock = Mock(side_effect=AssertionError("wrong worker"))
    monkeypatch.setattr(discovery, "session_lock", lock)
    await discovery.refresh_worker_models("claude-sub", "claude-2")
    lock.assert_not_called()


@pytest.mark.parametrize("invalid", [{"account": "owner"}, {"billing": "api"}, {"verified_at": "unknown"},
                                      {"model": "codex-sub/gpt-7.1-terra"}])
def test_proof_rejects_inconsistent_login_and_billing(invalid):
    now = datetime.now(UTC).replace(tzinfo=None)
    proof = {"model": "claude-sub/claude-haiku-6-0", "verified_at": now.isoformat(), "kind": "response",
             "account": "claude-2", "billing": "subscription"}
    row = AgentLoginStatusRow(provider="claude-sub", account_id="claude-2", logged_in=True, changed_at=now,
                              checked_at=now, model_discovery={"candidates": ["claude-haiku-6-0"], "proof": proof})
    assert current_model_proof(row, now) == proof["model"]
    proof.update(invalid)
    assert current_model_proof(row, now) is None
