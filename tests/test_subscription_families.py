from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from aibroker.agent import executor, policy
from aibroker.agent.policy import ProjectPolicy
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AgentLoginStatusRow, AgentRunRow, ProjectRow
from aibroker.providers.subscription_families import subscription_family
from aibroker.routing.queues import QueueStep, QueueVersion, parse_steps, problems
from aibroker.services import subscription_chain
from aibroker.services.queue_admin import StepIn

PIN = "codex-sub/gpt-6.1-terra"
TERRA = "codex-sub/gpt-6.2-terra"
SOL = "codex-sub/gpt-6.3-sol"
HAIKU = "claude-sub/claude-haiku-5-5"
HAIKU_NEXT = "claude-sub/claude-haiku-5-6"


@pytest.fixture
def project(monkeypatch):
    settings = get_settings()
    candidates = {"codex-sub": ["gpt-6.1-terra", "gpt-6.2-terra", "gpt-6.10-terra", "gpt-6.11-terra",
                                "gpt-6.3-sol"],
                  "claude-sub": ["claude-haiku-5-5", "claude-haiku-5-6", "claude-sonnet-5-6"]}
    verified = {**candidates, "codex-sub": [m for m in candidates["codex-sub"] if m != "gpt-6.11-terra"]}
    monkeypatch.setattr(settings, "AGENT_SUBSCRIPTION_MODELS", json.dumps(candidates))
    monkeypatch.setattr(settings, "AGENT_SUBSCRIPTION_VERIFIED_MODELS", json.dumps(verified))
    monkeypatch.setattr(settings, "AGENT_SUBSCRIPTION_VISION_VERIFIED_MODELS", "{}")
    monkeypatch.setattr(settings, "AGENT_SUBSCRIPTION_CODEX_ENABLED", True)
    monkeypatch.setattr(settings, "AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF", True)
    monkeypatch.setattr(settings, "AGENT_PAID_CONTINUATION_VERIFIED_OFF", True)
    monkeypatch.setattr(subscription_chain, "project_allowed", lambda pid: pid == 2)
    return ProjectRow(id=2, allowed_scopes=["llm:agent"])


def _grants(monkeypatch, *models, accounts=("owner",)):
    current = ProjectPolicy(frozenset(models), frozenset(accounts), accounts)
    monkeypatch.setattr(policy, "policy_for", lambda project_id: current if project_id == 2 else None)
    monkeypatch.setattr(subscription_chain, "policy_for", policy.policy_for)
    return current


def test_strict_families_and_numeric_versions():
    assert subscription_family(PIN) == ("family:codex-sub/terra", (6, 1))
    assert subscription_family(HAIKU) == ("family:claude-sub/haiku", (5, 5))
    assert subscription_family("codex-sub/gpt-6.10-terra")[1] > subscription_family(TERRA)[1]
    assert subscription_family("openai/gpt-6.2-terra") is None
    assert subscription_family("codex-sub/gpt-6.10-terra-preview") is None


def test_explicit_family_grant_requires_catalog_model_provider_and_account(project, monkeypatch):
    _grants(monkeypatch, "gpt-6.1-terra", "family:codex-sub/terra", "family:claude-sub/haiku")
    assert policy.policy_violation(2, "gpt-6.2-terra", "owner", "agent:codex") is None
    # Listed only in the unified catalog. A family alone cannot admit an absent pin or another provider.
    assert policy.policy_violation(2, "gpt-6.11-terra", "owner", "agent:codex") is None
    assert policy.policy_violation(2, "gpt-6.12-terra", "owner", "agent:codex") == "model_not_allowed"
    assert policy.policy_violation(2, "gpt-6.11-terra", "owner", "agent:claude") == "model_not_allowed"
    assert policy.policy_violation(2, "gpt-6.2-terra", "other", "agent:codex") == "account_not_allowed"
    assert policy.policy_violation(2, "gpt-6.3-sol", "owner", "agent:codex") == "model_not_allowed"
    assert policy.policy_violation(2, "claude-haiku-5-6", "owner", "agent:claude") is None
    assert policy.policy_violation(2, "claude-sonnet-5-6", "owner", "agent:claude") == "model_not_allowed"
    assert policy.policy_violation(3, "gpt-6.2-terra", "owner", "agent:codex") == "agent_policy_missing"


def test_tracking_uses_newest_catalog_in_family_preserving_exact_steps_and_budgets(project, monkeypatch):
    _grants(monkeypatch, "gpt-6.1-terra", "family:codex-sub/terra", "family:claude-sub/haiku")
    steps = [QueueStep("codex-sub", PIN, timeout_ms=1101, follow_latest=True),
             QueueStep("claude-sub", HAIKU, timeout_ms=4000, follow_latest=True)]
    latest = "codex-sub/gpt-6.11-terra"
    models, budgets = subscription_chain.queue_subscription_routes(project, steps, frozenset())
    assert models == (latest, HAIKU_NEXT)
    assert budgets == {latest: 2, HAIKU_NEXT: 4}
    models, _ = subscription_chain.queue_subscription_routes(
        project, [QueueStep("codex-sub", PIN), steps[1]], frozenset())
    assert models == (PIN, HAIKU_NEXT)
    monkeypatch.setattr(get_settings(), "AGENT_PAID_CONTINUATION_VERIFIED_OFF", False)
    models, _ = subscription_chain.queue_subscription_routes(project, steps, frozenset())
    assert models == (latest, HAIKU)
    assert not subscription_chain.route_configured(project, HAIKU)


def test_falls_back_to_old_pin_and_does_not_repeat_the_same_step_after_an_attempt(project, monkeypatch):
    steps = [QueueStep("codex-sub", PIN, follow_latest=True)]
    _grants(monkeypatch, "gpt-6.1-terra")
    assert subscription_chain.queue_subscription_routes(project, steps, frozenset())[0] == (PIN,)
    _grants(monkeypatch, "gpt-6.1-terra", "family:codex-sub/terra")
    assert subscription_chain.queue_subscription_routes(project, steps, frozenset({TERRA}))[0] == (TERRA,)
    assert subscription_chain.queue_subscription_routes(project, steps, frozenset({SOL}))[0] == (
        "codex-sub/gpt-6.11-terra",)


def test_queue_opt_in_is_validated_without_widening_api_steps(project):
    [step] = parse_steps([StepIn(provider="codex-sub", model=PIN, follow_latest=True).model_dump()])
    assert step.follow_latest
    assert not parse_steps([{"provider": "codex-sub", "model": PIN}])[0].follow_latest
    v = QueueVersion("agent.office", 2, "chat:fast", (step,), 60_000)
    assert problems(v) == []
    v = QueueVersion("agent.office", 2, "chat:fast", (QueueStep("gemini", follow_latest=True),), 60_000)
    assert any("only available for subscription" in s for s in problems(v))
    wrong = QueueStep("codex-sub", HAIKU, follow_latest=True)
    v = QueueVersion("agent.office", 2, "chat:fast", (wrong,), 60_000)
    assert any("recognized codex-sub family" in s for s in problems(v))


def test_retired_seed_still_identifies_its_family(project, monkeypatch):
    _grants(monkeypatch, "family:codex-sub/terra")
    retired = "codex-sub/gpt-6.0-terra"
    tracking = QueueStep("codex-sub", retired, follow_latest=True)
    v = QueueVersion("agent.office", 2, "chat:fast", (tracking,), 60_000)
    assert problems(v) == []
    assert subscription_chain.queue_subscription_routes(project, [tracking], frozenset())[0] == (
        "codex-sub/gpt-6.11-terra",)


@pytest.mark.asyncio
async def test_queue_uses_same_account_durable_proof_then_returns_to_pin(project, monkeypatch):
    steps = [QueueStep("codex-sub", PIN, follow_latest=True)]
    discovered = "codex-sub/gpt-7.2-terra"
    _grants(monkeypatch, "gpt-6.1-terra", "family:codex-sub/terra")
    monkeypatch.setattr(subscription_chain, "verified_subscription_ids", lambda: frozenset({PIN}))
    monkeypatch.setattr(subscription_chain, "account_block", AsyncMock(return_value=None))
    monkeypatch.setattr(executor, "project_allowed", lambda pid: pid == 2)
    now = datetime.now(UTC).replace(tzinfo=None)
    async with get_session() as db:
        db.add(AgentLoginStatusRow(provider="codex-sub", account_id="owner", logged_in=True,
                                  checked_at=now, changed_at=now, model_discovery={
                                      "candidates": ["gpt-7.2-terra"],
                                      "proof": {"model": discovered, "kind": "configured_and_completed",
                                                "account": "owner", "billing": "subscription",
                                                "verified_at": now.isoformat()},
                                  }))
    # A new session loads the proof without relying on any worker process cache.
    proofs = await subscription_chain.queue_model_proofs(project, steps)
    assert proofs == {discovered: {"owner"}}
    models, _ = subscription_chain.queue_subscription_routes(project, steps, frozenset(), proofs)
    assert models == (discovered,)
    candidate = (await subscription_chain.choose(
        project, models, frozenset(), AsyncMock(return_value=True), proofs=proofs)).candidate
    assert candidate.worker_verified and candidate.account_id == "owner" and candidate.model_id == discovered
    run = AgentRunRow(run_id=7, project_id=2, capability="agent:codex", account_id="owner",
                      model=candidate.cli_model)
    req = {"client_job": {"worker_verified_model": True, "subscription_first": True,
                         "provider": "codex-sub", "no_shell": True, "model": discovered}}
    assert await executor._request_access_problem(run, req) is None
    assert (await executor._request_access_problem(run, {**req, "attachments": ["image"]}))[0] == (
        "discovered_model_unverified")
    run.account_id = "another"
    assert (await executor._request_access_problem(run, req))[0] == "discovered_model_unverified"
    run.account_id = "owner"
    assert not await subscription_chain.queue_model_proofs(project, [QueueStep("codex-sub", PIN)])
    assert policy.policy_violation(2, candidate.cli_model, "owner", "agent:codex") == "model_not_allowed"
    async with get_session() as db:
        login = await db.get(AgentLoginStatusRow, ("codex-sub", "owner"))
        login.checked_at = now - timedelta(hours=2)
    assert (await executor._request_access_problem(run, req))[0] == "discovered_model_unverified"
    proofs = await subscription_chain.queue_model_proofs(project, steps)
    assert proofs == {}
    assert subscription_chain.queue_subscription_routes(project, steps, frozenset(), proofs)[0] == (PIN,)


@pytest.mark.asyncio
async def test_claude_proof_remains_scoped_and_cannot_override_billing_gate(project, monkeypatch):
    steps = [QueueStep("claude-sub", HAIKU, follow_latest=True)]
    discovered = "claude-sub/claude-haiku-7-2"
    now = datetime.now(UTC).replace(tzinfo=None)
    async with get_session() as db:
        db.add(AgentLoginStatusRow(provider="claude-sub", account_id="claude-2", logged_in=True,
                                  checked_at=now, changed_at=now, model_discovery={
                                      "candidates": ["claude-haiku-7-2"],
                                      "proof": {"model": discovered, "kind": "response",
                                                "account": "claude-2", "billing": "subscription",
                                                "verified_at": now.isoformat()},
                                  }))
    _grants(monkeypatch, "family:claude-sub/haiku", accounts=("owner",))
    assert not await subscription_chain.queue_model_proofs(project, steps)
    _grants(monkeypatch, "*", accounts=("claude-2",))
    assert not await subscription_chain.queue_model_proofs(project, steps)
    _grants(monkeypatch, "family:claude-sub/haiku", accounts=("owner", "claude-2"))
    # Permission for the primary cannot enable the second Claude worker (or vice versa).
    assert not await subscription_chain.queue_model_proofs(project, steps)
    monkeypatch.setattr(get_settings(), "AGENT_CLAUDE2_PAID_CONTINUATION_VERIFIED_OFF", True)
    monkeypatch.setattr(get_settings(), "AGENT_PAID_CONTINUATION_VERIFIED_OFF", False)
    assert await subscription_chain._account(project.id, "claude-sub") == "claude-2"
    proofs = await subscription_chain.queue_model_proofs(project, steps)
    assert proofs == {discovered: {"claude-2"}}
    assert subscription_chain.queue_subscription_routes(project, steps, frozenset(), proofs)[0] == (discovered,)
    monkeypatch.setattr(get_settings(), "AGENT_CLAUDE2_PAID_CONTINUATION_VERIFIED_OFF", False)
    assert not await subscription_chain.queue_model_proofs(project, steps)
    assert not subscription_chain.route_configured(project, discovered, proofs[discovered])
