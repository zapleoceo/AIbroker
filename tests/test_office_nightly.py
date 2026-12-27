"""The Vera nightly analyst is a closed, subscription-only queue, even at retry time."""
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from aibroker.agent import executor, policy
from aibroker.agent.events import RunCompleted, RunTimedOut
from aibroker.agent.runs import append_event
from aibroker.auth import generate_project_key, hash_project_key
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AgentRunRow, DeepJobRow, ProjectRow
from aibroker.main import app
from aibroker.providers.subscriptions import NIGHTLY_MODELS, NIGHTLY_PROJECT, NIGHTLY_QUEUE
from aibroker.routes import proxy
from aibroker.routing.queues import NIGHTLY, QueueStep, problems
from aibroker.services import job_queue, route_queues, subscription_chain, subscription_primary

BODY = {"messages": [{"role": "user", "content": "Find the total and return JSON."}],
        "workflow": "office.nightly", "labels": {"agent": "nightly-analyst", "prompt_version": "1"},
        "max_tokens": 12000, "response_format": {"type": "json_object"}}
POST = f"/v1/jobs?queue={NIGHTLY_QUEUE}"
# What closes each leg on its own.
SWITCH = dict(zip(NIGHTLY_MODELS, (
    "AGENT_OPENCODE_RUNS_ENABLED", "AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF",
    "AGENT_PAID_CONTINUATION_VERIFIED_OFF"), strict=True))
GET = f"/v1/queues/{NIGHTLY_QUEUE}/readiness?require_subscription=true"


@pytest.fixture
def setup(monkeypatch):
    settings = get_settings()
    for flag in ("ROUTE_QUEUES_ENABLED", "AGENT_SUBSCRIPTION_CODEX_ENABLED",
                 "AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF", "AGENT_PAID_CONTINUATION_VERIFIED_OFF",
                 "AGENT_OPENCODE_ENABLED", "AGENT_OPENCODE_RUNS_ENABLED"):
        monkeypatch.setattr(settings, flag, True)
    monkeypatch.setattr(settings, "CLAUDE_HANDOFF_PROJECT_ID", NIGHTLY_PROJECT)
    monkeypatch.setattr(policy, "policy_for", lambda _: policy.ProjectPolicy(frozenset({"other"}), frozenset({"owner"})))
    for module in (subscription_chain, proxy):
        monkeypatch.setattr(module, "project_allowed", lambda pid: pid == NIGHTLY_PROJECT)
    monkeypatch.setattr(subscription_chain, "subscription_model_verified", lambda _: True)
    monkeypatch.setattr(subscription_chain, "subscription_model", lambda model: model)     # listed
    monkeypatch.setattr(subscription_chain, "account_block", AsyncMock(return_value=None))
    monkeypatch.setattr(subscription_primary, "wake_worker", AsyncMock())
    monkeypatch.setattr(job_queue, "run_chat", AsyncMock(side_effect=AssertionError("API attempted")))
    return settings


async def project_key():
    key = generate_project_key()
    async with get_session() as db:
        db.add(ProjectRow(id=NIGHTLY_PROJECT, name="nightly", project_key_hash=hash_project_key(key),
                          project_key_prefix=key[:12], allowed_scopes=["llm:chat", "llm:agent"], is_active=True))
    return {"X-Project-Key": key}


async def test_fixed_queue_admission_and_billing(setup, monkeypatch):
    client, headers = TestClient(app), await project_key()
    unsafe = replace(NIGHTLY, steps=(*NIGHTLY.steps[:-1], QueueStep("gemini", tier="paid")))
    assert problems(unsafe)
    monkeypatch.setattr(route_queues, "_load", AsyncMock(return_value=unsafe))
    assert await route_queues.resolve(NIGHTLY_QUEUE, fresh=True) == NIGHTLY
    assert client.get(GET, headers=headers).json() == {
        "queue": NIGHTLY_QUEUE, "ready": True, "reason": "ready", "version": 2,
        "no_paid": False, "key_tier": None}
    assert policy.policy_violation(2, "gpt-6.2-astra", "owner", "agent:codex") == "model_not_allowed"
    assert policy.policy_violation(2, "gpt-6.2-astra", "other", "agent:codex", queue=NIGHTLY_QUEUE)
    assert policy.policy_violation(3, "gpt-6.2-astra", "owner", "agent:codex", queue=NIGHTLY_QUEUE)
    for override in ({"key_tier": "paid"}, {"workflow": "other"}, {"labels": {}}, {"model": "openai/gpt-5"}):
        assert client.post(POST, json=BODY | override, headers=headers).status_code == 400
    monkeypatch.setattr(setup, "AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF", False)
    assert client.get(GET, headers=headers).json()["ready"]
    monkeypatch.setattr(setup, "AGENT_PAID_CONTINUATION_VERIFIED_OFF", False)
    assert client.get(GET, headers=headers).json()["ready"]         # OpenCode has no such switch
    monkeypatch.setattr(setup, "AGENT_OPENCODE_RUNS_ENABLED", False)
    assert not client.get(GET, headers=headers).json()["ready"]
    assert client.post(POST, json=BODY, headers=headers).status_code == 403
    monkeypatch.setattr(route_queues, "resolve", AsyncMock(return_value=unsafe))
    assert client.post(POST, json=BODY, headers=headers).status_code == 503


def test_glm_leads_and_the_total_time_is_unchanged():
    """Vera waits 520 s for the answer: three legs must fit in the time that two had."""
    assert [s.model for s in NIGHTLY.steps] == [
        "opencode-sub/glm-5.4", "codex-sub/gpt-6.2-astra", "claude-sub/claude-opus-5-5"]
    assert NIGHTLY.steps_ms == NIGHTLY.deadline_ms == 480_000 and NIGHTLY.run_deadline_ms < 520_000


async def execute(job_id):
    async with get_session() as db:
        row = await db.get(DeepJobRow, job_id)
        row.status, row.started_at = "running", datetime.now(UTC).replace(tzinfo=None)
    await job_queue._execute(row)
    async with get_session() as db:
        return await db.get(DeepJobRow, job_id), await db.get(AgentRunRow, job_id)


@pytest.mark.parametrize("winner", [*NIGHTLY_MODELS, None])
async def test_rotation_and_terminal_refusal(setup, winner, monkeypatch):
    client, headers = TestClient(app), await project_key()
    response = client.post(POST, json=BODY, headers=headers)
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    for model in NIGHTLY_MODELS:
        job, run = await execute(job_id)
        assert job.request["client_job"]["model"] == model
        assert job.request["wall_timeout_s"] == 160
        assert not await executor._request_access_problem(run, job.request)
        assert await executor._request_access_problem(run, job.request | {"accept_paid_continuation_risk": True})
        if model == winner:
            await append_event(job_id, RunCompleted(final_text='{"total": 2}'))
            break
        await append_event(job_id, RunTimedOut())
    if winner is None:
        job, _ = await execute(job_id)
        assert job.status == "error" and job.result_meta["route"]["chosen"] is None
    else:
        reply = client.get(f"/v1/jobs/{job_id}", headers=headers)
        assert reply.status_code == 200, reply.text
        assert reply.json()["route"]["chosen"]["model"] == winner
        monkeypatch.setattr(setup, SWITCH[winner], False)
        assert await executor._request_access_problem(run, job.request)
    job_queue.run_chat.assert_not_called()


async def _scopes(value):
    async with get_session() as db:
        (await db.get(ProjectRow, NIGHTLY_PROJECT)).allowed_scopes = value     # None: a JSON null


async def test_worker_needs_a_clear_yes_about_the_scopes(setup, monkeypatch):
    """The restricted role reads allowed_scopes as None. That is a question to the database, never a pass
    (the answers of the real function: tests/test_agent_db_role.py)."""
    client, headers = TestClient(app), await project_key()
    job_id = client.post(POST, json=BODY, headers=headers).json()["job_id"]
    revoked = ("nightly_not_allowed", "nightly access revoked")
    for model, flag in SWITCH.items():
        job, run = await execute(job_id)
        assert job.request["client_job"]["model"] == model
        for scopes in ([], ["llm:chat"], ["llm:agent"]):
            await _scopes(scopes)
            assert await executor._request_access_problem(run, job.request) == revoked
        await _scopes(None)                              # no such function in this database
        assert await executor._request_access_problem(run, job.request) == (
            "nightly_not_allowed", "scope check unavailable")
        await _scopes(["llm:chat", "llm:agent"])
        assert await executor._request_access_problem(run, job.request) is None
        for target, name, value in (
                (setup, flag, False),
                (subscription_chain, "project_allowed", lambda _pid: False),
                (subscription_chain, "subscription_model_verified", lambda _model: False),
                (policy, "policy_for", lambda _pid: None)):
            with monkeypatch.context() as denied:
                denied.setattr(target, name, value)
                assert await executor._request_access_problem(run, job.request) == revoked, name
        await append_event(job_id, RunTimedOut())


def test_hidden_scopes_never_open_the_api_side(setup):
    row = ProjectRow(id=NIGHTLY_PROJECT, allowed_scopes=None)
    for model in NIGHTLY_MODELS:
        assert not subscription_chain.nightly_allowed(row, model)
        assert subscription_chain._route_problem(row, model) == "project may not use agent runs"
    row.allowed_scopes = ["llm:agent", "llm:chat"]
    assert all(subscription_chain.nightly_allowed(row, model) for model in NIGHTLY_MODELS)
