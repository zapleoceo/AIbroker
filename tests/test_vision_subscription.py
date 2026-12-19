"""The vision lane (owner decision 2026-12-18): subscription models first (Codex, Claude:
whichever account can serve now, a failed one rotates to the next), then Gemini free keys, then
the Gemini paid key. The self-hosted Qwen3-VL is retired."""
from __future__ import annotations

import base64
import io
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from PIL import Image

from aibroker.agent.events import RunCompleted, RunFailed, RunTimedOut
from aibroker.agent.runs import append_event
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AgentLoginStatusRow, AgentRunRow, DeepJobRow, ProjectRow
from aibroker.routing.chains import chain_for, has_paid_tail
from aibroker.services import job_queue, subscription_chain, subscription_primary

CODEX = "codex-sub/gpt-6-luna"
CLAUDE = "claude-sub/claude-haiku-5-5"
PID = 990971


def _png() -> str:
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), "white").save(buf, "PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


_REQ = {"messages": [{"role": "user", "content": [
            {"type": "text", "text": "What is on this receipt?"},
            {"type": "image_url", "image_url": {"url": _png()}}]}],
        "model": None, "max_tokens": 400, "temperature": 0.1, "response_format": None,
        "workflow": "media_vision"}


@pytest.fixture
def vision_on(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "VISION_SUBSCRIPTION", json.dumps({"projects": [PID], "models": [CODEX, CLAUDE]}))
    monkeypatch.setattr(s, "AGENT_SUBSCRIPTION_VERIFIED_MODELS", json.dumps(
        {"codex-sub": ["gpt-6-luna"], "claude-sub": ["claude-haiku-5-5"]}))
    monkeypatch.setattr(s, "AGENT_SUBSCRIPTION_VISION_VERIFIED_MODELS", json.dumps(
        {"codex-sub": ["gpt-6-luna"], "claude-sub": ["claude-haiku-5-5"]}))
    monkeypatch.setattr(s, "AGENT_SUBSCRIPTION_CODEX_ENABLED", True)
    monkeypatch.setattr(s, "AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF", True)
    monkeypatch.setattr(s, "AGENT_PAID_CONTINUATION_VERIFIED_OFF", True)
    monkeypatch.setattr(s, "AGENT_CLAUDE2_PAID_CONTINUATION_VERIFIED_OFF", True)
    monkeypatch.setattr(s, "AGENT_CLAUDE_EXCLUDED_ACCOUNTS", "")
    # The real allowlist and policy (no stand-ins): the vision lane obeys both.
    monkeypatch.setattr(s, "AGENT_ALLOWED_PROJECT_IDS", str(PID))
    # Vera's policy as on prod: her ordinary agent model only, NOT the vision models (those
    # come from VISION_SUBSCRIPTION for the listed projects).
    _policy(monkeypatch, ["gpt-6.1-sol"], ["owner", "claude-2"])
    monkeypatch.setattr(subscription_primary, "wake_worker", AsyncMock())


def _policy(monkeypatch, models: list[str], accounts: list[str]) -> None:
    """AGENT_PROJECT_POLICY for PID: which subscription models and logins the project may use."""
    monkeypatch.setattr(get_settings(), "AGENT_PROJECT_POLICY",
                        json.dumps({str(PID): {"models": models, "accounts": accounts}}))


def _paused(*providers: str):
    """quota_resets stand-in: every account of these agent capabilities is paused for 3h."""
    async def fake(accounts, capability, now=None):
        until = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=3)
        return dict.fromkeys(accounts, until) if capability in providers else {}
    return fake


async def _project(scopes: list[str] | None = None) -> ProjectRow:
    async with get_session() as s:
        row = ProjectRow(id=PID, name=f"vis-{PID}", project_key_hash="h",
                         project_key_prefix="pk_v", allowed_scopes=scopes or ["llm:vision"])
        s.add(row)
    return row


async def _running_job(job_id: int, req: dict | None = None) -> DeepJobRow:
    started = datetime(2026, 12, 18, 9, 0)
    req = dict(req or _REQ)
    async with get_session() as s:
        s.add(DeepJobRow(id=job_id, project_id=PID, capability="vision", status="running",
                         retry_count=0, request=req, started_at=started))
    return DeepJobRow(id=job_id, project_id=PID, capability="vision", status="running",
                      retry_count=0, request=req, started_at=started)


async def _job(job_id: int) -> DeepJobRow:
    async with get_session() as s:
        return await s.get(DeepJobRow, job_id)


# --- the chain ---------------------------------------------------------------------------------


def test_vision_api_chain_is_gemini_only_with_its_paid_key_in_the_same_walk():
    assert chain_for("vision") == ["gemini"]
    assert has_paid_tail("vision") is False     # no final-retry paid_only escalation needed


def test_lane_is_off_by_default_and_reads_its_order(vision_on, monkeypatch):
    assert subscription_primary.primary_models(PID, "vision") == (CODEX, CLAUDE)
    assert subscription_primary.primary_models(PID, "chat:smart") == ()
    assert subscription_primary.wants_subscription(PID, "vision", dict(_REQ))
    # a pin, an explicit key tier or a failed subscription run keep the job on the API walk
    assert not subscription_primary.wants_subscription(PID, "vision", {**_REQ, "model": "x"})
    assert not subscription_primary.wants_subscription(PID, "vision", {**_REQ, "key_tier": "paid"})
    assert not subscription_primary.wants_subscription(
        PID, "vision", {**_REQ, "subscription_tried_models": [CODEX, CLAUDE]})
    for raw in ("{}", "", "not json", '{"models": []}', '{"models": ["a", "a"]}',
                json.dumps({"models": [CODEX]}),                       # no project list
                json.dumps({"models": [CODEX], "projects": ["2"]}),
                json.dumps({"models": [CODEX], "projects": [PID + 1]})):
        monkeypatch.setattr(get_settings(), "VISION_SUBSCRIPTION", raw)
        assert subscription_primary.primary_models(PID, "vision") == ()
        assert not subscription_primary.wants_subscription(PID, "vision", dict(_REQ))


def test_off_by_default():
    assert get_settings().VISION_SUBSCRIPTION == "{}"
    assert subscription_primary.primary_models(PID, "vision") == ()


# --- handoff ------------------------------------------------------------------------------------


async def test_codex_takes_it_first_without_agent_scope(vision_on):
    project = await _project()                         # llm:vision only, no llm:agent
    row = await _running_job(990971)
    skipped: list = []
    assert await subscription_primary.hand_off(row, project, dict(_REQ), skipped)
    job = await _job(990971)
    async with get_session() as s:
        run = await s.get(AgentRunRow, 990971)
    assert (job.capability, job.status) == ("agent:codex", "pending")
    assert job.request["account_id"] == "owner" and job.request["model"] == "gpt-6-luna"
    assert len(job.request["attachments"]) == 1 and "base64" not in job.request["prompt"]
    client = job.request["client_job"]
    assert client["fallback_capability"] == "vision" and client["no_shell"] is True
    assert subscription_primary.is_broker_vision_run(client)
    assert run.account_id == "owner" and run.model == "gpt-6-luna"
    assert skipped == []
    subscription_primary.wake_worker.assert_awaited_once_with("agent:codex", 990971)


async def test_codex_out_of_quota_hands_it_to_claude(vision_on, monkeypatch):
    monkeypatch.setattr(subscription_chain, "quota_resets", _paused("agent:codex"))
    project = await _project()
    row = await _running_job(990972)
    skipped: list = []
    assert await subscription_primary.hand_off(row, project, dict(_REQ), skipped)
    job = await _job(990972)
    assert job.capability == "agent:claude"
    assert job.request["account_id"] in ("claude-2", "owner")
    assert job.request["model"] == "claude-haiku-5-5"
    assert skipped == []
    subscription_primary.wake_worker.assert_awaited_once_with("agent:claude", 990972)


async def test_claude_skips_a_logged_out_login(vision_on, monkeypatch):
    monkeypatch.setattr(get_settings(), "VISION_SUBSCRIPTION", json.dumps({"projects": [PID], "models": [CLAUDE]}))
    now = datetime.now(UTC).replace(tzinfo=None)
    async with get_session() as s:
        s.add(AgentLoginStatusRow(provider="claude-sub", account_id="claude-2", logged_in=False,
                                  checked_at=now, changed_at=now))
    project = await _project()
    row = await _running_job(990973)
    assert await subscription_primary.hand_off(row, project, dict(_REQ))
    assert (await _job(990973)).request["account_id"] == "owner"


async def test_excluded_claude_accounts_are_never_picked(vision_on, monkeypatch):
    monkeypatch.setattr(get_settings(), "VISION_SUBSCRIPTION", json.dumps({"projects": [PID], "models": [CLAUDE]}))
    monkeypatch.setattr(get_settings(), "AGENT_CLAUDE_EXCLUDED_ACCOUNTS", "claude-2,owner")
    project = await _project()
    row = await _running_job(990974)
    skipped: list = []
    assert not await subscription_primary.hand_off(row, project, dict(_REQ), skipped)
    assert (await _job(990974)).capability == "vision"
    assert f"{CLAUDE}: no account in the project policy" in skipped[0]


@pytest.mark.parametrize("block", ["quota", "billing", "state_unavailable", "not_vision"])
async def test_every_blocked_subscription_means_the_gemini_walk(vision_on, monkeypatch, block):
    if block == "quota":
        monkeypatch.setattr(subscription_chain, "quota_resets",
                            _paused("agent:codex", "agent:claude"))
    elif block == "billing":
        monkeypatch.setattr(get_settings(), "AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF", False)
        monkeypatch.setattr(get_settings(), "AGENT_PAID_CONTINUATION_VERIFIED_OFF", False)
        monkeypatch.setattr(get_settings(), "AGENT_CLAUDE2_PAID_CONTINUATION_VERIFIED_OFF", False)
    elif block == "state_unavailable":
        async def boom(*a, **k):
            raise RuntimeError("store down")
        monkeypatch.setattr(subscription_chain, "quota_resets", boom)
    else:
        monkeypatch.setattr(get_settings(), "AGENT_SUBSCRIPTION_VISION_VERIFIED_MODELS",
                            '{"codex-sub": []}')
    project = await _project()
    row = await _running_job(990975)
    skipped: list = []
    assert not await subscription_primary.hand_off(row, project, dict(_REQ), skipped)
    assert (await _job(990975)).capability == "vision"
    assert len(skipped) == 1
    if block != "not_vision":           # an image the listed models cannot read skips the lane
        assert CODEX in skipped[0] and CLAUDE in skipped[0]
    subscription_primary.wake_worker.assert_not_awaited()


@pytest.mark.parametrize(("owner_off", "claude2_off", "expected"), [
    (True, True, None),            # both gates set: either login may serve
    (True, False, "owner"),        # claude-2's own worker gate is off: never claude-2
    (False, True, "none"),         # the general Claude gate is off: no Claude login at all
    (False, False, "none"),
])
async def test_vision_job_never_lands_on_a_billing_gated_claude_login(
        vision_on, monkeypatch, owner_off, claude2_off, expected):
    """AGENT_PAID_CONTINUATION_VERIFIED_OFF gates every Claude login (as on master), and the
    claude-2 worker additionally needs AGENT_CLAUDE2_PAID_CONTINUATION_VERIFIED_OFF: the vision
    lane never picks a login whose worker would accept paid continuation or refuse the run."""
    monkeypatch.setattr(get_settings(), "VISION_SUBSCRIPTION", json.dumps({"projects": [PID], "models": [CLAUDE]}))
    monkeypatch.setattr(get_settings(), "AGENT_PAID_CONTINUATION_VERIFIED_OFF", owner_off)
    monkeypatch.setattr(get_settings(), "AGENT_CLAUDE2_PAID_CONTINUATION_VERIFIED_OFF",
                        claude2_off)
    project = await _project()
    skipped: list = []
    handed = await subscription_primary.hand_off(await _running_job(990990), project,
                                                 dict(_REQ), skipped)
    job = await _job(990990)
    if expected == "none":
        assert not handed and job.capability == "vision" and "billing gate" in skipped[0]
    else:
        assert handed and job.capability == "agent:claude"
        assert job.request["account_id"] == expected or expected is None


async def test_vision_job_never_lands_on_claude2_alone_when_its_gate_is_off(vision_on,
                                                                           monkeypatch):
    monkeypatch.setattr(get_settings(), "VISION_SUBSCRIPTION", json.dumps({"projects": [PID], "models": [CLAUDE]}))
    monkeypatch.setattr(get_settings(), "AGENT_CLAUDE2_PAID_CONTINUATION_VERIFIED_OFF", False)
    _policy(monkeypatch, ["gpt-6.1-sol"], ["claude-2"])
    project = await _project()
    skipped: list = []
    assert not await subscription_primary.hand_off(await _running_job(990989), project,
                                                   dict(_REQ), skipped)
    assert (await _job(990989)).capability == "vision"


# --- access contract (docs/routing.md, vision lane) ----------------------------------------------


async def test_project_without_llm_vision_cannot_reach_the_vision_lane(vision_on):
    """llm:vision is checked at submit: without it no vision job exists to hand off."""
    from fastapi.testclient import TestClient

    from aibroker.main import app
    from tests.test_routes_proxy import _make_project

    plain, _ = await _make_project(["llm:chat", "llm:agent"])
    r = TestClient(app).post("/v1/jobs?capability=vision", headers={"X-Project-Key": plain},
                             json={"messages": _REQ["messages"]})
    assert r.status_code == 403 and "llm:vision" in r.text


async def test_vision_lane_obeys_the_agent_allowlist(vision_on, monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_ALLOWED_PROJECT_IDS", "")
    project = await _project()
    skipped: list = []
    assert not await subscription_primary.hand_off(await _running_job(990960), project,
                                                   dict(_REQ), skipped)
    assert (await _job(990960)).capability == "vision"
    assert skipped[0].count("project may not use agent runs") == 2
    subscription_primary.wake_worker.assert_not_awaited()


async def test_vision_models_come_from_the_config_not_the_policy(vision_on):
    """Vera's policy lists only her ordinary model (gpt-6.1-sol); the vision model is allowed
    by VISION_SUBSCRIPTION for her project."""
    project = await _project()
    assert await subscription_primary.hand_off(await _running_job(990961), project, dict(_REQ))
    job = await _job(990961)
    assert (job.capability, job.request["model"]) == ("agent:codex", "gpt-6-luna")


def test_veras_ordinary_agent_run_cannot_use_the_vision_models(vision_on):
    """AGENT_PROJECT_POLICY is unchanged, so an ordinary agent run (client_job written at submit,
    never marked as a broker vision run) on a vision model is refused as before."""
    from aibroker.agent.policy import policy_violation

    assert policy_violation(PID, "gpt-6.1-sol", "owner", "agent:codex") is None
    assert policy_violation(PID, "gpt-6-luna", "owner", "agent:codex") == "model_not_allowed"
    assert policy_violation(PID, "claude-haiku-5-5", "owner",
                            "agent:claude") == "model_not_allowed"
    # and the vision allowance is only for a broker vision run of a listed project
    assert subscription_primary.broker_vision_violation(
        PID, "gpt-6-luna", "owner", "agent:codex") is None
    assert subscription_primary.broker_vision_violation(
        PID, "gpt-6.1-sol", "owner", "agent:codex") == "model_not_allowed"
    assert subscription_primary.broker_vision_violation(
        PID + 1, "gpt-6-luna", "owner", "agent:codex") == "model_not_allowed"


async def test_executor_refuses_an_ordinary_agent_run_on_a_vision_model(vision_on):
    from aibroker.agent import executor

    run = SimpleNamespace(project_id=PID, model="gpt-6-luna", account_id="owner",
                          capability="agent:codex")
    assert executor._access_problem(run, {"capability": "vision"})[0] == "model_not_allowed"
    assert executor._access_problem(run, {"subscription_first": True,
                                          "fallback_capability": "vision"}) is None


@pytest.mark.parametrize("other", [20, 21, 990977])
async def test_unlisted_projects_keep_todays_vision_route(vision_on, monkeypatch, other):
    """Projects outside VISION_SUBSCRIPTION.projects (WebWorms 20, SIM 21, any other) never enter
    the subscription lane, even when the allowlist and a "*" policy would let them: the
    dispatcher runs the Gemini walk exactly as before."""
    monkeypatch.setattr(get_settings(), "AGENT_ALLOWED_PROJECT_IDS", f"{PID},{other}")
    monkeypatch.setattr(get_settings(), "AGENT_PROJECT_POLICY", json.dumps({
        str(PID): {"models": ["gpt-6.1-sol"], "accounts": ["owner"]},
        str(other): {"models": ["*"], "accounts": ["claude-2", "owner"]}}))
    async with get_session() as s:
        s.add(ProjectRow(id=other, name=f"other-{other}", project_key_hash="h",
                         project_key_prefix="pk_o", allowed_scopes=["llm:vision", "llm:agent"]))
    async with get_session() as s:                     # the project row first (FK on Postgres)
        s.add(DeepJobRow(id=990970, project_id=other, capability="vision", status="running",
                         retry_count=0, request=dict(_REQ),
                         started_at=datetime(2026, 12, 18, 9, 0)))
    assert subscription_primary.primary_models(other, "vision") == ()
    assert not subscription_primary.wants_subscription(other, "vision", dict(_REQ))
    row = DeepJobRow(id=990970, project_id=other, capability="vision", status="running",
                     retry_count=0, request=dict(_REQ), started_at=datetime(2026, 12, 18, 9, 0))
    outcome = SimpleNamespace(text="ok", provider="gemini", model="gemini/gemini-3.5-flash",
                              cost_usd=0.0, latency_ms=10, key_label="free-1", request_id=1)
    run_chat, finish = AsyncMock(return_value=outcome), AsyncMock()
    with patch.object(job_queue, "run_chat", run_chat), patch.object(job_queue, "_finish", finish):
        await job_queue._execute(row)
    assert run_chat.await_args.kwargs["capability"] == "vision"
    assert finish.await_args.kwargs["result_meta"]["routing"] is None
    subscription_primary.wake_worker.assert_not_awaited()


async def test_vision_lane_obeys_the_policy_accounts(vision_on, monkeypatch):
    """Only claude-2 is allowed: Codex (login `owner`) and Claude `owner` are never used."""
    _policy(monkeypatch, ["gpt-6.1-sol"], ["claude-2"])
    project = await _project()
    assert await subscription_primary.hand_off(await _running_job(990962), project, dict(_REQ))
    job = await _job(990962)
    assert (job.capability, job.request["account_id"]) == ("agent:claude", "claude-2")


async def test_vision_lane_needs_a_policy_entry(vision_on, monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_PROJECT_POLICY", "")
    project = await _project()
    skipped: list = []
    assert not await subscription_primary.hand_off(await _running_job(990963), project,
                                                   dict(_REQ), skipped)
    assert (await _job(990963)).capability == "vision"


async def test_non_vision_lanes_keep_masters_checks(vision_on, monkeypatch):
    """broker_lane=False is master's code path: llm:agent is required, and the claude-2 worker
    gate is not added to the chat lanes."""
    from aibroker.services import subscription_chain

    async def room(capability):
        return True

    vision_only = await _project()                                    # llm:vision, no llm:agent
    chat = await subscription_chain.choose(vision_only, (CODEX,), frozenset(), room)
    assert chat.candidate is None and "project may not use agent runs" in chat.skipped[0]
    broker = await subscription_chain.choose(vision_only, (CODEX,), frozenset(), room,
                                             broker_lane=True)
    assert broker.candidate is not None and broker.candidate.account_id == "owner"

    monkeypatch.setattr(get_settings(), "AGENT_CLAUDE2_PAID_CONTINUATION_VERIFIED_OFF", False)
    _policy(monkeypatch, ["claude-haiku-5-5"], ["claude-2"])
    vision_only.allowed_scopes = ["llm:vision", "llm:agent"]
    chat = await subscription_chain.choose(vision_only, (CLAUDE,), frozenset(), room)
    assert chat.candidate is not None and chat.candidate.account_id == "claude-2"  # as master
    broker = await subscription_chain.choose(vision_only, (CLAUDE,), frozenset(), room,
                                             broker_lane=True)
    assert broker.candidate is None


async def test_an_old_job_still_gets_the_full_subscription_budget(vision_on):
    """deadline_s counts from job creation, so the handoff adds the job's age: a job that waited
    in a backlog does not time out at once."""
    project = await _project()
    row = await _running_job(990991)
    row.created_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=280)
    assert await subscription_primary.hand_off(row, project, dict(_REQ))
    assert (await _job(990991)).request["deadline_s"] >= 280 + subscription_primary.PRIMARY_DEADLINE_S


async def test_a_quota_failure_without_reset_time_still_pauses_the_account(vision_on,
                                                                          monkeypatch):
    monkeypatch.setattr(get_settings(), "VISION_SUBSCRIPTION", json.dumps({"projects": [PID], "models": [CODEX]}))
    project = await _project()
    assert await subscription_primary.hand_off(await _running_job(990992), project, dict(_REQ))
    await append_event(990992, RunFailed(error_class="quota_exhausted", message="limit"))
    skipped: list = []
    assert not await subscription_primary.hand_off(await _running_job(990993), project,
                                                   dict(_REQ), skipped)
    assert "paused" in skipped[0]


def test_a_quota_failure_without_reset_time_pauses_for_a_while_from_the_failure():
    from aibroker.agent.accounts import QUOTA_NO_RESET_PAUSE, _reset_of

    ts = datetime(2026, 12, 18, 12, 0)
    payload = {"error_class": "quota_exhausted"}
    assert _reset_of("run.failed", payload, ts) == ts + QUOTA_NO_RESET_PAUSE
    assert _reset_of("run.failed", payload) is None


async def test_a_full_vision_share_goes_to_gemini(vision_on, monkeypatch):
    monkeypatch.setattr(get_settings(), "VISION_SUBSCRIPTION",
                        json.dumps({"projects": [PID], "models": [CODEX, CLAUDE], "max_concurrent": 1}))
    project = await _project()
    assert await subscription_primary.hand_off(await _running_job(990976), project, dict(_REQ))
    skipped: list = []
    assert not await subscription_primary.hand_off(await _running_job(990977), project,
                                                   dict(_REQ), skipped)
    assert (await _job(990977)).capability == "vision"
    assert "lane share full" in skipped[0]


async def test_vision_share_is_separate_from_a_projects_chat_share(vision_on, monkeypatch):
    """A project's chat subscription-first runs do not use up the vision share, and back."""
    monkeypatch.setattr(get_settings(), "VISION_SUBSCRIPTION",
                        json.dumps({"projects": [PID], "models": [CODEX], "max_concurrent": 1}))
    project = await _project()
    async with get_session() as s:
        s.add(DeepJobRow(id=990978, project_id=PID, capability="agent:codex", status="running",
                         retry_count=0, request={"client_job": {
                             "subscription_first": True, "fallback_capability": "chat:smart"}}))
    assert await subscription_primary.hand_off(await _running_job(990979), project, dict(_REQ))


async def test_a_remote_image_url_stays_on_the_api_walk(vision_on):
    """The CLI gets files, never URLs; Gemini fetches a remote image itself."""
    project = await _project()
    req = {**_REQ, "messages": [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}]}]}
    row = await _running_job(990980, req)
    skipped: list = []
    assert not await subscription_primary.hand_off(row, project, req, skipped)
    assert skipped


# --- after the handoff ----------------------------------------------------------------------------


async def test_a_completed_run_answers_the_vision_job(vision_on):
    project = await _project()
    assert await subscription_primary.hand_off(await _running_job(990981), project, dict(_REQ))
    await append_event(990981, RunCompleted(final_text="Чек: 559,00 RUB"))
    job = await _job(990981)
    assert (job.status, job.result_text) == ("done", "Чек: 559,00 RUB")


@pytest.mark.parametrize("event", [
    RunFailed(error_class="quota_exhausted", message="usage limit reached"),
    RunFailed(error_class="rate_limited", message="429"),
    RunTimedOut(limit="deadline"),
])
async def test_a_failed_run_rotates_to_the_next_model_then_gemini(vision_on, event):
    project = await _project()
    assert await subscription_primary.hand_off(await _running_job(990982), project, dict(_REQ))
    await append_event(990982, event)
    job = await _job(990982)
    assert (job.capability, job.status) == ("vision", "pending")
    assert job.request["messages"] == _REQ["messages"]
    assert job.request["subscription_tried"]["model"] == CODEX
    assert job.request["subscription_tried_models"] == [CODEX]
    # the next dispatch tries Claude; after it fails too, the job walks Gemini
    assert subscription_primary.wants_subscription(PID, "vision", job.request)
    async with get_session() as s:
        row = await s.get(DeepJobRow, 990982)
        row.status, row.started_at = "running", datetime(2026, 12, 18, 9, 5)
    assert await subscription_primary.hand_off(await _job(990982), project, job.request)
    assert (await _job(990982)).capability == "agent:claude"
    await append_event(990982, RunFailed(error_class="cli_error", message="boom"))
    job = await _job(990982)
    assert job.request["subscription_tried_models"] == [CODEX, CLAUDE]
    assert not subscription_primary.wants_subscription(PID, "vision", job.request)


async def test_a_vision_run_waiting_too_long_for_a_slot_goes_to_gemini(vision_on):
    project = await _project()
    assert await subscription_primary.hand_off(await _running_job(990983), project, dict(_REQ))
    handed = (await _job(990983)).run_after
    soon = handed + timedelta(seconds=subscription_primary.DEFAULT_QUEUE_TIMEOUT_S + 1)
    assert await subscription_primary.expire_overdue(now=soon) == 0      # vision waits longer
    late = handed + timedelta(seconds=subscription_primary.DEFAULT_VISION_QUEUE_TIMEOUT_S + 1)
    assert await subscription_primary.expire_overdue(now=late) == 1
    assert (await _job(990983)).capability == "vision"


async def test_the_executor_rechecks_allowlist_and_policy_for_a_vision_run(vision_on,
                                                                            monkeypatch):
    """The worker's access check is master's, unchanged: a vision run whose project left the
    allowlist or the policy while it was queued stops before the CLI starts."""
    from aibroker.agent import executor

    project = await _project()
    assert await subscription_primary.hand_off(await _running_job(990984), project, dict(_REQ))
    job = await _job(990984)
    assert subscription_primary.is_broker_vision_run(job.request["client_job"])
    async with get_session() as s:
        run = await s.get(AgentRunRow, 990984)
    client = job.request["client_job"]
    assert executor._access_problem(run, client) is None
    monkeypatch.setattr(get_settings(), "AGENT_ALLOWED_PROJECT_IDS", "")
    assert executor._access_problem(run, client)[0] == "project_not_allowed"
    monkeypatch.setattr(get_settings(), "AGENT_ALLOWED_PROJECT_IDS", str(PID))
    _policy(monkeypatch, ["gpt-6.1-sol"], ["claude-2"])
    assert executor._access_problem(run, client)[0] == "account_not_allowed"
    _policy(monkeypatch, ["gpt-6.1-sol"], ["owner"])
    monkeypatch.setattr(get_settings(), "VISION_SUBSCRIPTION",
                        json.dumps({"projects": [], "models": [CODEX, CLAUDE]}))
    assert executor._access_problem(run, client)[0] == "model_not_allowed"


# --- the dispatcher --------------------------------------------------------------------------------


async def test_dispatcher_records_why_gemini_served_it(vision_on, monkeypatch):
    """No subscription could take it: the Gemini walk serves it and result_meta says why."""
    monkeypatch.setattr(subscription_chain, "quota_resets",
                        _paused("agent:codex", "agent:claude"))
    await _project()
    row = await _running_job(990985)
    outcome = SimpleNamespace(text="ok", provider="gemini", model="gemini/gemini-3.5-flash",
                              cost_usd=0.0, latency_ms=10, key_label="free-1", request_id=1)
    run_chat = AsyncMock(return_value=outcome)
    finish = AsyncMock()
    with patch.object(job_queue, "run_chat", run_chat), patch.object(job_queue, "_finish", finish):
        await job_queue._execute(row)
    assert run_chat.await_args.kwargs["capability"] == "vision"
    assert run_chat.await_args.kwargs["paid_only"] is False
    meta = finish.await_args.kwargs["result_meta"]
    assert meta["provider"] == "gemini" and meta["key_label"] == "free-1"
    assert CODEX in meta["routing"]["skipped"] and CLAUDE in meta["routing"]["skipped"]
    assert "vision_type" not in meta


async def test_dispatcher_makes_no_api_call_when_a_subscription_takes_it(vision_on):
    await _project()
    row = await _running_job(990986)
    run_chat = AsyncMock()
    with patch.object(job_queue, "run_chat", run_chat):
        await job_queue._execute(row)
    run_chat.assert_not_awaited()                     # no Gemini key, free or paid, is touched
    assert (await _job(990986)).capability == "agent:codex"


async def test_dispatcher_result_has_no_trail_without_a_vision_lane():
    await _project()
    row = await _running_job(990987)
    outcome = SimpleNamespace(text="ok", provider="gemini", model="gemini/gemini-3.5-flash",
                              cost_usd=0.0, latency_ms=10, key_label="free-1", request_id=1)
    finish = AsyncMock()
    with patch.object(job_queue, "run_chat", AsyncMock(return_value=outcome)), \
         patch.object(job_queue, "_finish", finish):
        await job_queue._execute(row)
    assert finish.await_args.kwargs["result_meta"]["routing"] is None


# --- cancel ---------------------------------------------------------------------------------------


async def test_a_vision_only_project_cancels_its_job_in_the_subscription_leg(vision_on):
    from aibroker.services.job_control import (
        CANCEL_REQUESTED,
        CANCELLED,
        AgentCancelForbidden,
        cancel_job,
        cancel_matching,
    )

    project = await _project()                         # llm:vision only, no llm:agent
    assert await subscription_primary.hand_off(await _running_job(990994), project, dict(_REQ))
    assert await subscription_primary.hand_off(await _running_job(990995), project, dict(_REQ))
    with pytest.raises(AgentCancelForbidden) as e:
        await cancel_job(990994, PID, agent_allowed=False, vision_allowed=False)
    assert e.value.scope == "llm:vision"
    res = await cancel_job(990994, PID, agent_allowed=False, vision_allowed=True)
    assert res is not None and res.state in (CANCELLED, CANCEL_REQUESTED)
    out = await cancel_matching(PID, agent_allowed=False, vision_allowed=True)
    assert 990995 in out.cancelled + out.cancel_requested


async def test_an_ordinary_agent_job_still_needs_llm_agent_to_cancel():
    from aibroker.services.job_control import AgentCancelForbidden, cancel_job, cancel_matching

    await _project()
    async with get_session() as s:
        s.add(DeepJobRow(id=990996, project_id=PID, capability="agent:codex", status="pending",
                         retry_count=0, request={"client_job": {"capability": "chat:smart"}}))
    with pytest.raises(AgentCancelForbidden) as e:
        await cancel_job(990996, PID, agent_allowed=False, vision_allowed=True)
    assert e.value.scope == "llm:agent"
    out = await cancel_matching(PID, agent_allowed=False, vision_allowed=True)
    assert out == ([], [], 0)


# --- poll access --------------------------------------------------------------------------------


def test_poll_of_a_broker_vision_run_swaps_only_the_scope(vision_on, monkeypatch):
    """llm:vision replaces llm:agent; the allowlist and policy checks still apply."""
    from fastapi import HTTPException

    from aibroker.agent.constants import AgentProjectNotAllowed
    from aibroker.agent.policy import AgentPolicyViolation
    from aibroker.routes.proxy import _require_agent_read_access

    row = SimpleNamespace(capability="agent:codex", request={
        "model": "gpt-6-luna", "account_id": "owner", "client_job": {
            "subscription_first": True, "fallback_capability": "vision"}})
    vision = SimpleNamespace(has_scope=lambda s: s == "llm:vision", project=SimpleNamespace(id=PID))
    _require_agent_read_access(vision, row)            # no llm:agent needed
    other = SimpleNamespace(has_scope=lambda s: False, project=SimpleNamespace(id=PID))
    with pytest.raises(HTTPException) as e:
        _require_agent_read_access(other, row)
    assert e.value.status_code == 403
    _policy(monkeypatch, ["gpt-6.1-sol"], ["claude-2"])          # owner not allowed
    with pytest.raises(AgentPolicyViolation):
        _require_agent_read_access(vision, row)
    _policy(monkeypatch, ["gpt-6.1-sol"], ["owner"])
    plain = SimpleNamespace(capability="agent:codex", request={
        "model": "gpt-6-luna", "account_id": "owner", "client_job": {"capability": "vision"}})
    agent = SimpleNamespace(has_scope=lambda s: True, project=SimpleNamespace(id=PID))
    with pytest.raises(AgentPolicyViolation):                   # not a broker run: policy models
        _require_agent_read_access(agent, plain)
    monkeypatch.setattr(get_settings(), "AGENT_ALLOWED_PROJECT_IDS", "")
    with pytest.raises(AgentProjectNotAllowed):
        _require_agent_read_access(vision, row)


def test_compose_gives_the_dispatcher_the_vision_settings():
    import re
    from pathlib import Path

    text = (Path(__file__).resolve().parent.parent / "docker-compose.yml").read_text("utf-8")
    text = text.replace("\r\n", "\n")
    api = re.search(r"^  api:\n(.*?)(?=^  monitor:\n)", text, re.S | re.M)
    assert api
    assert "\n      VISION_SUBSCRIPTION: ${VISION_SUBSCRIPTION:-}\n" in api.group(1)
    assert ("\n      AGENT_PAID_CONTINUATION_VERIFIED_OFF: "
            "${AGENT_PAID_CONTINUATION_VERIFIED_OFF:-false}\n") in api.group(1)
    assert ("\n      AGENT_CLAUDE2_PAID_CONTINUATION_VERIFIED_OFF: "
            "${AGENT_CLAUDE2_PAID_CONTINUATION_VERIFIED_OFF:-false}\n") in api.group(1)
    assert "vision-local" not in text and "VISION_LOCAL" not in text


# --- the Gemini walk: free keys first, the paid key after them -------------------------------------


def _gemini_walk(monkeypatch, failures: dict[int, Exception]):
    """Keys 1, 2 free and 3 paid. The fake selector honours `require_tier` like the real one and
    otherwise offers the PAID key first (its ORDER BY ignores the tier), so only the walk's own
    free pass keeps paid out while free keys work. `failures` maps a key id to the error its
    call raises. Returns the list of key ids called; the requested tiers are in `called.tiers`."""
    import aibroker.services.llm_service as svc

    keys = [SimpleNamespace(id=i, label=f"{tier}-{i}", tier=tier, provider="gemini",
                            token_encrypted="x", account_id=None)
            for i, tier in ((3, "paid"), (1, "free"), (2, "free"))]
    offered: set[int] = set()
    called = _Called()

    async def pick(provider, scope, **kw):
        tier = kw.get("require_tier")
        called.tiers.append(tier)
        for key in keys:
            if key.id not in offered and (tier is None or key.tier == tier):
                offered.add(key.id)
                return key
        return None

    async def call(**kw):
        key_id = int(kw["api_key"].rsplit("-", 1)[1])
        called.append(key_id)
        if key_id in failures:
            raise failures[key_id]
        return "receipt", {"model": kw["model"], "tokens_in": 1, "tokens_out": 1,
                           "cost_usd": 0.0, "latency_ms": 5,
                           "cache_read_tokens": 0, "cache_write_tokens": 0}

    async def penalize(k, e, **_kw):
        return "rate_limit"

    async def noop(**kw):
        return None

    async def record(**kw):
        return 1

    monkeypatch.setattr(svc, "pick_and_reserve", pick)
    monkeypatch.setattr(svc, "call_llm", call)
    monkeypatch.setattr(svc.response_cache, "get", lambda *a, **k: None)
    monkeypatch.setattr(svc.response_cache, "put", lambda *a, **k: None)
    monkeypatch.setattr(svc, "estimate_llm_cost", lambda *a, **k: 0.0)
    monkeypatch.setattr(svc.affinity, "lookup_route", AsyncMock(return_value=None))
    monkeypatch.setattr("aibroker.services.attempt.reserve_cost", noop)
    monkeypatch.setattr("aibroker.services.attempt.release_cost", noop)
    monkeypatch.setattr("aibroker.services.attempt._penalize", penalize)
    monkeypatch.setattr("aibroker.services.attempt.record_usage", record)
    monkeypatch.setattr("aibroker.services.attempt.decrypt",
                        lambda t: f"plain-{next(i for i in (1, 2, 3) if i not in called)}")
    return svc, called


class _Called(list):
    def __init__(self) -> None:
        super().__init__()
        self.tiers: list[str | None] = []


async def _vision_call(svc):
    return await svc.run_chat(project=SimpleNamespace(id=PID, name="vera"), capability="vision",
                              messages=_REQ["messages"], model=None, max_tokens=400,
                              temperature=0.1, response_format=None, workflow="media_vision")


async def test_a_working_free_key_means_no_paid_call(monkeypatch):
    svc, called = _gemini_walk(monkeypatch, {})
    out = await _vision_call(svc)
    assert out is not None and out.provider == "gemini" and out.key_label == "free-1"
    assert called == [1]
    assert called.tiers == ["free"]                  # the paid key was never even offered


@pytest.mark.parametrize("error", [
    RuntimeError("litellm.RateLimitError: GeminiException - 429 RESOURCE_EXHAUSTED quota"),
    TimeoutError(),
])
async def test_free_keys_failing_fall_through_to_the_paid_key(monkeypatch, error):
    svc, called = _gemini_walk(monkeypatch, {1: error, 2: error})
    out = await _vision_call(svc)
    assert out is not None and out.key_label == "paid-3"
    assert called == [1, 2, 3]
    assert set(called.tiers[:-1]) == {"free"} and called.tiers[-1] == "paid"


async def test_free_only_vision_never_reaches_the_paid_key(monkeypatch):
    error = RuntimeError("litellm.RateLimitError: GeminiException - 429 RESOURCE_EXHAUSTED")
    svc, called = _gemini_walk(monkeypatch, {1: error, 2: error})
    out = await svc.run_chat(project=SimpleNamespace(id=PID, name="vera"), capability="vision",
                             messages=_REQ["messages"], model=None, max_tokens=400,
                             temperature=0.1, response_format=None, workflow="media_vision",
                             key_tier="free")
    assert out is None or not hasattr(out, "key_label") or out.key_label != "paid-3"
    assert 3 not in called and "paid" not in called.tiers


async def test_the_budget_cap_stops_the_walk_before_the_paid_key(monkeypatch):
    """Free keys failed; the project's $ cap blocks the paid key: the walk ends with
    BUDGET_EXHAUSTED and the paid key is never called."""
    from aibroker.routing.cost_guard import CostGuardError

    error = RuntimeError("litellm.RateLimitError: GeminiException - 429 RESOURCE_EXHAUSTED")
    svc, called = _gemini_walk(monkeypatch, {1: error, 2: error})

    async def capped(*, api_key, **kw):
        if api_key.tier == "paid":
            raise CostGuardError("project", 0.5, 0.5, 0.01)

    monkeypatch.setattr("aibroker.services.attempt.reserve_cost", capped)
    out = await _vision_call(svc)
    assert out is svc.BUDGET_EXHAUSTED
    assert called == [1, 2]


async def test_a_job_with_key_tier_never_enters_the_subscription_lane(vision_on):
    for tier in ("free", "paid"):
        assert not subscription_primary.wants_subscription(PID, "vision",
                                                           {**_REQ, "key_tier": tier})
