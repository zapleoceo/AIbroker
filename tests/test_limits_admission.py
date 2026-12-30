"""Admission simplification and large-report acceptance."""
from __future__ import annotations

import base64
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from aibroker.agent import attachments, client_tools, events, policy, project_access
from aibroker.agent.constants import project_allowed
from aibroker.agent.runs import append_event, create_run
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AgentRunEventRow, ProjectRow
from aibroker.main import app
from aibroker.providers import subscriptions
from aibroker.routes import proxy
from tests.test_routes_proxy import _make_project


def test_dashboard_is_the_only_project_and_policy_grant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "AGENT_ALLOWED_PROJECT_IDS", "11,12")
    monkeypatch.setattr(get_settings(), "AGENT_PROJECT_POLICY",
                        '{"12":{"models":["*"],"accounts":["owner"]}}')
    monkeypatch.setattr(project_access, "_snapshot", {
        11: project_access.AgentAccess(True, ("*",), ("owner",)),
        12: project_access.AgentAccess(False, (), ()),
    })
    assert project_allowed(11)
    assert not project_allowed(12)
    assert policy.policy_for(11) is not None
    assert policy.policy_for(12) is None
    monkeypatch.setattr(project_access, "_snapshot", None)
    assert not project_allowed(11)
    assert policy.policy_for(11) is None


def test_catalog_tools_ignore_old_tiers_and_project_canaries(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "AGENT_SUBSCRIPTION_MODELS", '{"codex-sub":["gpt-example"]}')
    monkeypatch.setattr(settings, "AGENT_SUBSCRIPTION_VERIFIED_MODELS", "broken")
    monkeypatch.setattr(settings, "AGENT_SUBSCRIPTION_CODEX_TOOLS_ENABLED", True)
    monkeypatch.setattr(settings, "AGENT_SUBSCRIPTION_CODEX_TOOLS_VERIFIED_MODELS", "[]")
    monkeypatch.setattr(settings, "AGENT_SUBSCRIPTION_CODEX_TOOLS_CANARY_MODELS", "[]")
    monkeypatch.setattr(settings, "AGENT_SUBSCRIPTION_TOOLS_ATTESTED_MODELS", "[]")
    assert subscriptions.subscription_model_verified("codex-sub/gpt-example")
    assert subscriptions.subscription_tools_advertised("codex-sub/gpt-example", 123)
    assert not subscriptions.subscription_tools_accepted("codex-sub/unknown", 123)
    monkeypatch.setattr(settings, "AGENT_SUBSCRIPTION_CODEX_TOOLS_ENABLED", False)
    assert not subscriptions.subscription_tools_accepted("codex-sub/gpt-example", 123)


def test_attachment_and_tool_limits() -> None:
    image = b"\x89PNG\r\n\x1a\n" + b"x" * (6 * 1024 * 1024)
    att = {"name": "input.png", "media_type": "image/png",
           "data_b64": base64.b64encode(image).decode()}
    assert attachments.decode_attachment(att) == image
    small = {**att, "data_b64": base64.b64encode(image[:8]).decode()}
    attachments.validate_attachments([{**small, "name": f"input{i}.png"} for i in range(20)])
    with pytest.raises(ValueError, match="at most 20"):
        attachments.validate_attachments([{**small, "name": f"input{i}.png"} for i in range(21)])
    assert attachments.MAX_BYTES == 20 * 1024 * 1024
    assert attachments.MAX_TOTAL_BYTES == 100 * 1024 * 1024
    assert client_tools.MAX_CALLS == 64
    assert get_settings().AGENT_TOOL_WAIT_S == 300


def test_attachment_total_accepts_hundred_mib_and_rejects_more(monkeypatch: pytest.MonkeyPatch) -> None:
    decoded = b"x" * (20 * 1024 * 1024)
    monkeypatch.setattr(attachments, "decode_attachment", lambda _: decoded)
    atts = [{"name": f"input{i}.png"} for i in range(6)]
    attachments.validate_attachments(atts[:5])
    with pytest.raises(ValueError, match="in total"):
        attachments.validate_attachments(atts)


async def test_studio_subscription_job_and_half_million_report(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "AGENT_SUBSCRIPTION_MODELS",
                        '{"claude-sub":["claude-sonnet-5-5","claude-opus-5-5"]}')
    monkeypatch.setattr(settings, "AGENT_SUBSCRIPTION_VERIFIED_MODELS",
                        '{"claude-sub":["claude-sonnet-5-5"]}')
    plain, project = await _make_project(["llm:chat", "llm:agent"])
    monkeypatch.setattr(project_access, "_snapshot", {
        project: project_access.AgentAccess(True, ("*",), ("owner",))})
    monkeypatch.setattr(proxy, "admit_request", AsyncMock())
    monkeypatch.setattr(proxy, "wake_worker", AsyncMock())
    client = TestClient(app)
    headers = {"X-Project-Key": plain}
    response = client.post("/v1/jobs?capability=chat:smart", headers=headers, json={
        "model": "claude-sub/claude-opus-5-5",
        "messages": [{"role": "user", "content": "Studio report"}]})
    assert response.status_code == 202, response.text
    rid = response.json()["job_id"]
    report = "x" * 500_000
    await append_event(rid, events.RunCompleted(final_text=report))
    result = client.get(f"/v1/jobs/{rid}", headers=headers)
    assert result.status_code == 200
    assert result.json()["text"] == report
    async with get_session() as session:
        row = (await session.execute(select(AgentRunEventRow).where(
            AgentRunEventRow.run_id == rid, AgentRunEventRow.type == "run.completed"))).scalar_one()
    assert row.payload["final_text"] == report


async def test_event_over_million_has_explicit_truncation(monkeypatch: pytest.MonkeyPatch) -> None:
    _, project = await _make_project(["llm:chat", "llm:agent"])
    monkeypatch.setattr(policy, "policy_for", lambda _: policy.ProjectPolicy(
        frozenset({"*"}), frozenset({"owner"})))
    async with get_session() as session:
        project_row = await session.get(ProjectRow, project)
    rid, _ = await create_run(project=project_row, capability="agent:claude", prompt="report",
                              task_id="limits", account_id="owner", session_id=None,
                              idempotency_key=None, wall_timeout_s=1800, idle_timeout_s=300,
                              allowed_tools=[], model="claude-sonnet-5-5")
    await append_event(rid, events.MessageDelta(text="x" * 1_000_001))
    async with get_session() as session:
        row = (await session.execute(select(AgentRunEventRow).where(
            AgentRunEventRow.run_id == rid))).scalar_one()
    assert len(row.payload["text"]) == 1_000_000
    assert row.payload["text"].endswith("[truncated: text exceeds 1000000 characters]")
