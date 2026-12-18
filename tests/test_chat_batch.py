"""chat:batch - mass text analytics lane (owner 2026-12-18, SIM): a subscription (Codex or Claude,
whichever can serve) first, then gemini FREE keys, then the gemini PAID key under the project's
$ cap. Text only. No CLI, no network."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from aibroker.agent.events import RunCompleted, RunFailed
from aibroker.agent.runs import append_event
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AgentRunEventRow, AgentRunRow, DeepJobRow, ProjectRow
from aibroker.main import app
from aibroker.providers.job_contract import JOB_CAPABILITIES
from aibroker.providers.registry import model_for
from aibroker.routing.chains import (
    FREE_THEN_PAID_CAPABILITIES,
    TEXT_ONLY_CAPABILITIES,
    chain_for,
    scope_for,
)
from aibroker.scripts import reroute_to_batch
from aibroker.services import job_queue, subscription_chain, subscription_primary
from aibroker.services.attempt import AttemptResult, Flow
from aibroker.services.deep_jobs import PRIORITY_BATCH
from tests.test_routes_proxy import _make_project

CODEX = "codex-sub/gpt-6.1-sol"
CLAUDE = "claude-sub/claude-sonnet-5-5"
PID = 990951
SCHEMA = {"type": "json_schema", "json_schema": {"name": "verdict", "schema": {
    "type": "object", "properties": {"score": {"type": "integer"}}, "required": ["score"],
    "additionalProperties": False}}}
_REQ = {"messages": [{"role": "system", "content": "Score the dialog."},
                     {"role": "user", "content": "dialog 1"}],
        "model": None, "max_tokens": 4000, "temperature": 0.2,
        "response_format": SCHEMA, "workflow": "sim-analytics"}
_MSGS = [{"role": "user", "content": "hi"}]
client = TestClient(app)


# --- lane definition ---------------------------------------------------------------------


def test_lane_is_gemini_free_then_paid_text_only():
    assert chain_for("chat:batch") == ["gemini"]
    assert scope_for("chat:batch") == "llm:chat"
    assert model_for("gemini", "chat:batch")
    assert "chat:batch" in JOB_CAPABILITIES
    assert "chat:batch" in FREE_THEN_PAID_CAPABILITIES and "chat:batch" in TEXT_ONLY_CAPABILITIES


def _walk_env(monkeypatch, *, key_for=None, result=None):
    """run_chat with a fake pick (records (provider, require_tier)) and a fake attempt."""
    import aibroker.services.llm_service as svc

    picks: list[tuple[str, str | None]] = []

    async def fake_pick(provider, scope, **kw):
        picks.append((provider, kw.get("require_tier")))
        return key_for(kw.get("require_tier")) if key_for else None

    async def fake_attempt(a):
        return result

    async def first(pool, key_id, start):
        return pool[0]

    monkeypatch.setattr(svc, "pick_and_reserve", fake_pick)
    monkeypatch.setattr(svc, "run_attempt", fake_attempt)
    monkeypatch.setattr(svc, "_rotate_model", first)
    return svc, picks


async def _walk(svc, **kw):
    return await svc.run_chat(
        project=SimpleNamespace(id=7, name="p"), capability="chat:batch", messages=_MSGS,
        model=None, max_tokens=64, temperature=0.7, response_format=SCHEMA, workflow="w", **kw)


async def test_walk_takes_free_keys_before_the_paid_key(monkeypatch):
    svc, picks = _walk_env(monkeypatch)
    assert await _walk(svc) is None
    assert picks == [("gemini", "free"), ("gemini", "paid")]


async def test_key_tier_free_never_reaches_the_paid_key(monkeypatch):
    svc, picks = _walk_env(monkeypatch)
    await _walk(svc, key_tier="free")
    assert picks == [("gemini", "free")]


async def test_paid_answer_records_its_tier_and_passes_the_schema(monkeypatch):
    seen = {}

    def key_for(tier):
        return SimpleNamespace(id=5, tier="paid", label="gem-paid") if tier == "paid" else None

    ok = AttemptResult(flow=Flow.SUCCESS, payload='{"score": 3}', meta={
        "model": "gemini/gemini-2.5-flash", "tokens_in": 1, "tokens_out": 1, "cost_usd": 0.0001,
        "latency_ms": 5})
    svc, picks = _walk_env(monkeypatch, key_for=key_for, result=ok)
    real_call = svc._chat_call

    def spy(**kw):
        seen["response_format"] = kw["response_format"]
        return real_call(**kw)

    monkeypatch.setattr(svc, "_chat_call", spy)
    out = await _walk(svc)
    assert out.provider == "gemini" and out.key_tier == "paid" and out.key_label == "gem-paid"
    assert seen["response_format"] == SCHEMA
    assert picks == [("gemini", "free"), ("gemini", "paid")]


async def test_paid_key_stops_at_the_project_budget(monkeypatch):
    from aibroker.services.llm_service import BUDGET_EXHAUSTED

    def key_for(tier):
        return SimpleNamespace(id=5, tier="paid", label="gem-paid") if tier == "paid" else None

    capped = AttemptResult(flow=Flow.BUDGET_EXHAUSTED, error=RuntimeError("project cap"))
    svc, picks = _walk_env(monkeypatch, key_for=key_for, result=capped)
    assert await _walk(svc) is BUDGET_EXHAUSTED
    assert picks == [("gemini", "free"), ("gemini", "paid")]


# --- submit: text only, batch priority -----------------------------------------------------


@pytest.mark.parametrize("body,needle", [
    ({"messages": [{"role": "user", "content": [
        {"type": "text", "text": "x"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]}]},
     "image or media"),
    ({"messages": _MSGS, "tools": [{"type": "function", "function": {
        "name": "f", "parameters": {"type": "object"}}}]}, "tools"),
    ({"messages": _MSGS, "model": CODEX}, "omit `model`"),
])
async def test_submit_refuses_non_text_input(body, needle):
    plain, _ = await _make_project(["llm:chat", "llm:vision", "llm:agent"])
    r = client.post("/v1/jobs?capability=chat:batch", headers={"X-Project-Key": plain}, json=body)
    assert r.status_code == 400 and needle in r.text


async def test_submit_accepts_text_with_json_schema_at_batch_priority():
    plain, _ = await _make_project(["llm:chat"])
    r = client.post("/v1/jobs?capability=chat:batch", headers={"X-Project-Key": plain},
                    json={**_REQ, "priority": "interactive"})
    assert r.status_code == 202, r.text
    async with get_session() as s:
        job = await s.get(DeepJobRow, r.json()["job_id"])
    assert job.capability == "chat:batch" and job.priority == PRIORITY_BATCH
    assert job.request["response_format"] == SCHEMA


# --- subscription leg: rotation --------------------------------------------------------------


@pytest.fixture
def batch_on(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "CHAT_BATCH_SUBSCRIPTION_MODELS", json.dumps([CODEX, CLAUDE]))
    monkeypatch.setattr(s, "AGENT_SUBSCRIPTION_CODEX_ENABLED", True)
    monkeypatch.setattr(s, "AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF", True)
    monkeypatch.setattr(s, "AGENT_PAID_CONTINUATION_VERIFIED_OFF", True)
    monkeypatch.setattr(subscription_chain, "subscription_model_verified", lambda m: True)
    monkeypatch.setattr(subscription_chain, "project_allowed", lambda pid: True)
    monkeypatch.setattr(subscription_chain, "policy_violation", lambda *a: None)
    monkeypatch.setattr(subscription_chain, "policy_for", lambda pid: SimpleNamespace(
        ordered_accounts=lambda cap: ("owner",)))
    monkeypatch.setattr(subscription_primary, "wake_worker", AsyncMock())


def _block(monkeypatch, blocked: dict[str, str]):
    real = subscription_chain.account_block

    async def fake(provider, account):
        return blocked.get(provider) or await real(provider, account)

    monkeypatch.setattr(subscription_chain, "account_block", fake)


async def _project(pid: int = PID) -> ProjectRow:
    async with get_session() as s:
        row = ProjectRow(id=pid, name=f"cb-{pid}", project_key_hash="h", project_key_prefix="pk_x",
                         allowed_scopes=["llm:chat", "llm:agent"])
        s.add(row)
    return row


async def _job(job_id: int, pid: int = PID, age_s: int = 0) -> DeepJobRow:
    started = datetime.now(UTC).replace(tzinfo=None)
    created = started - timedelta(seconds=age_s)
    fields = {"id": job_id, "project_id": pid, "capability": "chat:batch", "status": "running",
              "retry_count": 0, "request": dict(_REQ), "started_at": started,
              "created_at": created}
    async with get_session() as s:
        s.add(DeepJobRow(**fields))
    return DeepJobRow(**fields)


async def _get(job_id: int) -> DeepJobRow:
    async with get_session() as s:
        return await s.get(DeepJobRow, job_id)


async def test_codex_first_with_schema_in_the_prompt(batch_on):
    project = await _project()
    assert subscription_primary.wants_subscription(PID, "chat:batch", dict(_REQ))
    assert await subscription_primary.hand_off(await _job(990951), project, dict(_REQ))
    job = await _get(990951)
    assert job.capability == "agent:codex" and job.request["model"] == "gpt-6.1-sol"
    assert job.request["client_job"]["response_format"] == SCHEMA
    assert '"score"' in job.request["prompt"]
    assert job.request["wall_timeout_s"] == subscription_primary.BATCH_WALL_S


async def test_codex_paused_goes_to_claude(batch_on, monkeypatch):
    _block(monkeypatch, {"codex-sub": "subscription account paused until 2026-12-23T10:40:05Z"})
    project = await _project()
    assert await subscription_primary.hand_off(await _job(990952), project, dict(_REQ))
    job = await _get(990952)
    assert job.capability == "agent:claude" and job.request["model"] == "claude-sonnet-5-5"
    assert job.request["client_job"]["provider"] == "claude-sub"
    assert job.request["client_job"]["response_format"] == SCHEMA
    async with get_session() as s:
        assert (await s.get(AgentRunRow, 990952)).account_id == "owner"


async def test_claude_billing_gate_is_a_named_fallback_reason(batch_on, monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_PAID_CONTINUATION_VERIFIED_OFF", False)
    _block(monkeypatch, {"codex-sub": "subscription account paused until X"})
    project = await _project()
    notes: list[str] = []
    assert not await subscription_primary.hand_off(await _job(990953), project, dict(_REQ),
                                                   notes)
    assert "paused until X" in notes[0]
    assert "AGENT_PAID_CONTINUATION_VERIFIED_OFF is not set" in notes[0]
    assert (await _get(990953)).capability == "chat:batch"


async def test_a_failed_codex_run_rotates_to_claude_before_the_api(batch_on):
    project = await _project()
    assert await subscription_primary.hand_off(await _job(990954), project, dict(_REQ))
    await append_event(990954, RunFailed(error_class="quota_exhausted",
                                         message="try again at Dec 23rd, 2026 10:40 AM."))
    job = await _get(990954)
    assert job.capability == "chat:batch" and job.status == "pending"
    assert job.request["subscription_tried_models"] == [CODEX]
    assert subscription_primary.wants_subscription(PID, "chat:batch", job.request)
    async with get_session() as s:
        await s.execute(DeepJobRow.__table__.update().where(DeepJobRow.id == 990954)
                        .values(status="running", started_at=job.created_at))
    job = await _get(990954)
    assert await subscription_primary.hand_off(job, project, dict(job.request))
    job = await _get(990954)
    assert job.capability == "agent:claude"
    await append_event(990954, RunCompleted(final_text='{"score": 4}'))
    job = await _get(990954)
    assert (job.status, job.result_text) == ("done", '{"score": 4}')
    async with get_session() as s:
        seqs = (await s.scalars(select(AgentRunEventRow.seq)
                                .where(AgentRunEventRow.run_id == 990954))).all()
    assert sorted(seqs) == list(range(1, len(seqs) + 1))     # one event log, no seq clash


async def test_both_tried_means_the_api_walk(batch_on):
    req = {**_REQ, "subscription_tried_models": [CODEX, CLAUDE],
           "subscription_tried": {"model": CLAUDE, "outcome": "failed", "error": "x"}}
    assert not subscription_primary.wants_subscription(PID, "chat:batch", req)
    meta = job_queue.routing_meta(req, [])
    assert meta["subscription_tried"] == [CODEX, CLAUDE]
    assert meta["last_failure"]["error"] == "x"


async def test_full_lane_share_defers_then_falls_back(batch_on, monkeypatch):
    monkeypatch.setattr(get_settings(), "CHAT_BATCH_MAX_CONCURRENT", 1)
    project = await _project()
    assert await subscription_primary.hand_off(await _job(990955), project, dict(_REQ))
    _block(monkeypatch, {"claude-sub": "subscription account is logged out"})
    assert await subscription_primary.hand_off(await _job(990956), project, dict(_REQ))
    job = await _get(990956)
    assert (job.capability, job.status) == ("chat:batch", "pending")       # deferred, no retry
    assert job.result_meta["pending_reason"] == "subscription_lane_full" and job.retry_count == 0
    notes: list[str] = []
    old = await _job(990957, age_s=get_settings().CHAT_BATCH_SLOT_WAIT_S + 1)
    assert not await subscription_primary.hand_off(old, project, dict(_REQ), notes)
    assert "lane share full" in notes[0] and "logged out" in notes[0]


async def test_lane_default_applies_only_to_chat_batch(batch_on):
    assert subscription_primary.primary_models(PID, "chat:batch") == (CODEX, CLAUDE)
    assert subscription_primary.primary_models(PID, "chat:smart") == ()


# --- operator re-route of pending agent jobs -----------------------------------------------


async def test_reroute_moves_text_agent_jobs_only_with_apply():
    await _project(990960)
    base = {"prompt": "Continue ... dialog", "attachments": [],
            "client_job": {"capability": "chat:smart", "provider": "codex-sub", "model": CODEX,
                           "response_format": SCHEMA, "workflow": "sim", "tools": []}}
    with_tools = {**base, "client_job": {**base["client_job"], "tools": [{"type": "function"}]}}
    async with get_session() as s:
        for jid, req in ((990961, base), (990962, with_tools)):   # parent rows first (FK)
            s.add(DeepJobRow(id=jid, project_id=990960, capability="agent:codex",
                             status="pending", retry_count=4, request=req))
        await s.flush()
        for jid in (990961, 990962):
            s.add(AgentRunRow(run_id=jid, project_id=990960, capability="agent:codex",
                              task_id="jobs", account_id="owner", model="gpt-6.1-sol",
                              quota_waits=4))
    moved, kept = await reroute_to_batch.reroute(990960, apply=False, max_tokens=8192)
    assert (moved, kept) == ([990961], [990962])
    assert (await _get(990961)).capability == "agent:codex"            # dry run wrote nothing
    moved, kept = await reroute_to_batch.reroute(990960, apply=True, max_tokens=8192)
    job = await _get(990961)
    assert job.capability == "chat:batch" and job.retry_count == 0
    assert job.request["messages"] == [{"role": "user", "content": "Continue ... dialog"}]
    assert job.request["response_format"] == SCHEMA and job.request["max_tokens"] == 8192
    async with get_session() as s:
        assert (await s.get(AgentRunRow, 990961)).quota_waits == 0
    assert (await _get(990962)).capability == "agent:codex"


async def test_reroute_cli_is_a_dry_run_by_default(monkeypatch, capsys):
    monkeypatch.setattr(reroute_to_batch, "init_engine", AsyncMock())
    monkeypatch.setattr(reroute_to_batch, "close_engine", AsyncMock())
    assert await reroute_to_batch.main(["--project", "990970"]) == 0
    assert "would move 0 job(s)" in capsys.readouterr().out
