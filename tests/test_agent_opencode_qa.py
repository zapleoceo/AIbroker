"""PR reviews go to the OpenCode step of their chain and never get stuck there: agent/opencode_qa.py on the fake CLI
(docs/opencode-login.md, "PR review")."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from aibroker.agent import login_sessions as ls
from aibroker.agent import opencode_cli as oc
from aibroker.agent import opencode_qa as qa
from aibroker.agent.constants import OPENCODE_CAPABILITY
from aibroker.agent.events import RunFailed, RunWaitingQuota
from aibroker.agent.lock import session_lock
from aibroker.agent.policy import ProjectPolicy
from aibroker.agent.runs import append_event, cancel_run
from aibroker.auth import generate_project_key, hash_project_key
from aibroker.config import Settings, get_settings
from aibroker.db import get_session
from aibroker.db.models import (
    AgentLoginStatusRow,
    DeepJobRow,
    ProjectRow,
)
from aibroker.main import app
from aibroker.routing import queues
from aibroker.routing.queues import QueueStep, QueueVersion
from aibroker.services import job_queue, route_queues, subscription_chain, subscription_primary
from tests.test_agent_opencode import (  # noqa: F401 - the fixtures `cfg`, `make` and `signed_in`
    SOON,
    _calls,
    _events,
    _submit,
    cfg,
    limits,
    make,
    meter,
    signed_in,
    step,
    text,
)
from tests.test_queue_subscription_steps import subscriptions  # noqa: F401 - a fixture

OPENCODE, SONNET, SOL = "opencode-sub/kimi", "claude-sub/claude-sonnet-5-5", "codex-sub/gpt-6.1-sol"
BASE = QueueVersion(name=qa.QUEUE, version=7, capability="chat:smart", kind="agent", deadline_ms=600_000, steps=(
    QueueStep("claude-sub", model=SONNET, timeout_ms=300_000),
    QueueStep("codex-sub", model=SOL, timeout_ms=300_000)))


def _stored(timeout_s: int = 300, model: str = OPENCODE) -> QueueVersion:
    """The chain as the owner saved it: OpenCode first."""
    return replace(BASE, deadline_ms=BASE.deadline_ms + timeout_s * 1000, steps=(
        QueueStep("opencode-sub", model=model, timeout_ms=timeout_s * 1000), *BASE.steps))


QUEUE = _stored()
REVIEW = {"messages": [{"role": "system", "content": "Review the pull request."},
                       {"role": "user", "content": "diff"}], "model": None, "max_tokens": 500, "temperature": 0.2,
          "response_format": {"type": "json_object"}, "workflow": qa.WORKFLOW, "queue": qa.QUEUE}
VERDICT = '{"approved": true, "reason": "Verified: tests cover it"}'
ANSWER = [{"type": "step_start"}, text(VERDICT), step()]


@pytest.fixture
def on(cfg, subscriptions, monkeypatch):  # noqa: F811
    """Everything switched on; claude-sub and codex-sub are free to take a run."""
    s = get_settings()
    for name, value in (("AGENT_OPENCODE_ENABLED", True), ("AGENT_OPENCODE_QA_MODEL", "opencode-go/kimi"),
                        ("ROUTE_QUEUES_ENABLED", True)):
        monkeypatch.setattr(s, name, value)
    monkeypatch.setattr(qa, "project_allowed", lambda pid: True)
    monkeypatch.setattr(qa, "policy_for", lambda pid: ProjectPolicy(
        models=frozenset({"*"}), accounts=frozenset({"claude-b"}), account_order=("claude-b",), account_only=True))
    monkeypatch.setattr(route_queues, "resolve", AsyncMock(return_value=QUEUE))
    return s


async def _claim(job_id: int, **request) -> DeepJobRow:
    """A job of the Office as the dispatcher claims it: a new one, or one that came back."""
    now = datetime.now(UTC).replace(tzinfo=None)
    async with get_session() as s:
        if await s.get(ProjectRow, qa.PROJECT) is None:
            s.add(ProjectRow(id=qa.PROJECT, name="vera", project_key_hash="h", project_key_prefix="p",
                             allowed_scopes=["llm:chat", "llm:agent"]))
    async with get_session() as s:
        if (job := await s.get(DeepJobRow, job_id)) is None:
            s.add(DeepJobRow(id=job_id, project_id=qa.PROJECT, capability="chat:smart", status="running",
                             retry_count=0, request={**REVIEW, **request}, started_at=now))
        else:
            assert job.status == "pending"
            job.status, job.started_at = "running", now
    return await _job(job_id)


async def _job(job_id: int) -> DeepJobRow:
    async with get_session() as s:
        return await s.get(DeepJobRow, job_id)


async def _dispatch(job_id: int, **request) -> str | None:
    """One pass of the job queue: the subscription model the job was handed to."""
    await job_queue._execute(await _claim(job_id, **request))
    return ((await _job(job_id)).request.get("client_job") or {}).get("model")


def _outcomes(job: DeepJobRow) -> list[tuple[str, str]]:
    return [(s["model"], s["outcome"]) for s in job.result_meta["route"]["steps"]]


# ─── who gets it ─────────────────────────────────────────────────────────────


async def test_a_review_is_answered_by_opencode(signed_in, on, cfg, tmp_path) -> None:  # noqa: F811
    await signed_in(lines=ANSWER)
    assert await _dispatch(901) == OPENCODE
    assert await oc.run_next(cfg) is True
    job = await _job(901)
    assert (job.status, job.result_text) == ("done", VERDICT)
    route = job.result_meta["route"]
    assert (route["queue"], route["version"]) == (qa.QUEUE, 7)
    assert route["chosen"] == {"provider": "opencode-sub", "model": OPENCODE}
    calls = _calls(tmp_path)
    assert calls.startswith("run opencode-go/kimi ") and "Review the pull request." in calls


@pytest.mark.parametrize("request_", [
    {"workflow": "server-dispatcher"},                                  # the dispatcher's second look
    {"queue": "agent.office"},
    {"key_tier": "subscription"},
    {"model": SONNET},
    {"subscription_models": [SONNET]},
    {"tools": [{"type": "function"}]},
    {"response_format": None},
    {"messages": [{"role": "user", "content": [{"type": "image_url"}]}]},
])
def test_no_other_request_gets_it(on, request_) -> None:
    assert qa.for_request(QUEUE, qa.PROJECT, REVIEW | {"key_tier": "auto", "no_paid": True}) is QUEUE
    assert qa.for_request(QUEUE, qa.PROJECT, REVIEW | request_) == BASE


def test_only_the_stored_chain_decides(on) -> None:
    """Nothing is added to a chain without the step, and the owner chooses its place."""
    assert qa.for_request(BASE, qa.PROJECT, REVIEW) is BASE
    assert qa.for_request(QUEUE, 21, REVIEW) == BASE
    last = replace(BASE, steps=(*BASE.steps, QUEUE.steps[0]))
    assert qa.for_request(last, qa.PROJECT, REVIEW) is last


async def test_the_order_of_the_chain_is_kept(on, monkeypatch) -> None:
    last = replace(QUEUE, steps=(*BASE.steps, QUEUE.steps[0]))
    monkeypatch.setattr(route_queues, "resolve", AsyncMock(return_value=last))
    assert await _dispatch(901) == SONNET
    await append_event(901, RunFailed(error_class="worker_error", message="x"))
    assert await _dispatch(901) == SOL
    await append_event(901, RunFailed(error_class="worker_error", message="x"))
    assert await _dispatch(901) == OPENCODE


async def test_the_dispatcher_still_starts_with_sonnet(signed_in, on) -> None:  # noqa: F811
    await signed_in(lines=ANSWER)
    assert await _dispatch(901, workflow="server-dispatcher") == SONNET
    assert (await _job(901)).request["client_job"]["response_format"] == {"type": "json_object"}


@pytest.mark.parametrize(("name", "value"), [
    ("AGENT_OPENCODE_ENABLED", False), ("AGENT_OPENCODE_RUNS_ENABLED", False),
    ("AGENT_OPENCODE_QA_MODEL", ""), ("AGENT_OPENCODE_QA_MODEL", " "),
    ("AGENT_OPENCODE_QA_MODEL", "openai/gpt"), ("AGENT_OPENCODE_QA_MODEL", "glm 5"),
])
async def test_without_a_switch_or_a_model_the_step_is_skipped(on, monkeypatch, name, value) -> None:
    monkeypatch.setattr(on, name, value)
    assert not queues.problems(QUEUE) and qa.chain_models(qa.QUEUE) == []       # the chain itself stays valid
    assert await _dispatch(901) == SONNET


def test_it_is_off_by_default_and_only_the_review_chain_can_name_it() -> None:
    fields = Settings.model_fields
    assert fields["AGENT_OPENCODE_QA_MODEL"].default == ""
    assert fields["AGENT_OPENCODE_ENABLED"].default is fields["AGENT_OPENCODE_RUNS_ENABLED"].default is False
    assert not queues.problems(QUEUE)
    for bad in (replace(QUEUE, name="agent.office"), replace(QUEUE, steps=QUEUE.steps[:1]), _stored(model="opencode-sub/"),
                _stored(model="kimi"), replace(QUEUE, steps=(replace(QUEUE.steps[0], follow_latest=True), *BASE.steps))):
        assert queues.problems(bad)


@pytest.mark.parametrize("name", ["glm-5.3", "opencode-go/glm-5.3", " opencode-go/glm-5.3 "])
def test_the_model_comes_from_the_setting(on, monkeypatch, name) -> None:
    monkeypatch.setattr(on, "AGENT_OPENCODE_QA_MODEL", name)
    monkeypatch.setattr(on, "AGENT_OPENCODE_QA_TIMEOUT_S", 90)
    [offered] = qa.chain_models(qa.QUEUE)
    assert (offered["id"], offered["owned_by"], offered["timeout_ms"]) == ("opencode-sub/glm-5.3", "opencode-sub", 90_000)
    assert qa.chain_models("agent.office") == []


# ─── every refusal goes on to Sonnet, then Sol ───────────────────────────────


@pytest.mark.parametrize(("plan", "error"), [
    ({"limits": limits(weekly=meter(100, True))}, "quota_exhausted"),
    ({"lines": [{"type": "error", "error": {"type": "provider.go-limit"}}], "exit": 1}, "quota_exhausted"),
    ({"lines": [text("Looks good."), step()]}, "invalid_json"),
    ({"lines": [text('{"approved": "yes", "reason": "ok"}'), step()]}, "invalid_json"),
    ({"lines": [text('{"approved": true, "reason": " "}'), step()]}, "invalid_json"),
    ({"lines": [text('{"approved": true}'), step()]}, "invalid_json"),
])
async def test_a_refused_or_useless_run_goes_on_to_sonnet_then_sol(
        signed_in, on, cfg, tmp_path, plan, error) -> None:  # noqa: F811
    await signed_in(**{"lines": ANSWER, **plan})
    assert await _dispatch(901) == OPENCODE
    await oc.run_next(cfg)
    job = await _job(901)
    assert (job.status, job.capability) == ("pending", "chat:smart")
    assert job.run_after <= datetime.now(UTC).replace(tzinfo=None)      # no wait for a reset
    assert job.request["subscription_tried"]["error"].startswith(error)
    assert job.request["response_format"] == REVIEW["response_format"]
    runs = _calls(tmp_path).count("run ")
    assert await _dispatch(901) == SONNET
    await append_event(901, RunFailed(error_class="worker_error", message="x"))
    assert await _dispatch(901) == SOL
    await append_event(901, RunFailed(error_class="worker_error", message="x"))
    assert await oc.run_next(cfg) is False and _calls(tmp_path).count("run ") == runs
    assert _outcomes(await _job(901)) == [(OPENCODE, "failed"), (SONNET, "failed"), (SOL, "failed")]


async def test_a_signed_out_account_goes_on_to_sonnet(on, cfg, make) -> None:  # noqa: F811
    make("ok")
    assert await _dispatch(901) == OPENCODE           # no report about the login yet: the run finds out
    await oc.run_next(cfg)
    assert (await _job(901)).request["subscription_tried"]["error"].startswith("auth_failed")
    assert await _dispatch(901) == SONNET


async def test_the_time_limit_goes_on_to_sonnet(signed_in, on, cfg, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(route_queues, "resolve", AsyncMock(return_value=_stored(2)))
    await signed_in(lines=[text("a")], hang=True)
    assert await _dispatch(901) == OPENCODE
    await asyncio.wait_for(oc.run_next(cfg), 50)
    assert _outcomes(await _job(901)) == [(OPENCODE, "timeout")]
    assert await _dispatch(901) == SONNET


async def test_a_restarted_container_goes_on_to_sonnet(signed_in, on, cfg, make, tmp_path) -> None:  # noqa: F811
    box = await signed_in(lines=[text("a")], hang=True)
    assert await _dispatch(901) == OPENCODE
    lane = asyncio.create_task(oc.run_next(cfg))
    for _ in range(600):
        if "message.delta" in await _events(901):
            break
        await asyncio.sleep(0.05)
    make("ok")
    await asyncio.wait_for(lane, 30)
    assert (await _job(901)).request["subscription_tried"]["error"].startswith("worker_lost")
    assert await _dispatch(901) == SONNET
    assert _calls(tmp_path).count("run ") == 1
    await box.cancel_run(box.run.id)


@pytest.mark.parametrize(("change", "error"), [
    ({"AGENT_OPENCODE_RUNS_ENABLED": False}, "route_disabled"),
    ({"AGENT_OPENCODE_QA_MODEL": ""}, "opencode_not_allowed"),
    ({"AGENT_OPENCODE_QA_MODEL": "glm-5.3"}, "opencode_not_allowed"),
])
async def test_switched_off_after_the_hand_off(
        signed_in, on, cfg, monkeypatch, tmp_path, change, error) -> None:  # noqa: F811
    await signed_in(lines=ANSWER)
    assert await _dispatch(901) == OPENCODE
    for name, value in change.items():
        monkeypatch.setattr(on, name, value)
    await oc.run_next(cfg)
    assert (await _job(901)).request["subscription_tried"]["error"].startswith(error)
    assert await _dispatch(901) == SONNET and _calls(tmp_path) == ""


async def test_a_run_nobody_takes_goes_on_to_sonnet(on) -> None:
    assert await _dispatch(901) == OPENCODE
    now = datetime.now(UTC).replace(tzinfo=None)
    assert await subscription_primary.expire_overdue(now + timedelta(seconds=5)) == 0
    assert await subscription_primary.expire_overdue(now + timedelta(seconds=25)) == 1
    assert await _dispatch(901) == SONNET


async def test_a_model_already_left_is_never_asked_again(on, monkeypatch) -> None:
    """Also with the switches off or another model by now."""
    for model in ("kimi", "glm-5.3", ""):
        monkeypatch.setattr(on, "AGENT_OPENCODE_QA_MODEL", model)
        assert await subscription_chain.choose(
            ProjectRow(id=qa.PROJECT), (OPENCODE,), frozenset({OPENCODE}), AsyncMock()) == \
            subscription_chain.Choice(skipped=[f"{OPENCODE}: already tried"])


# ─── OpenCode cannot take it now: Sonnet at once ─────────────────────────────


async def _skipped(job_id: int = 901) -> None:
    assert await _dispatch(job_id) == SONNET
    assert "subscription_tried" not in (await _job(job_id)).request


async def test_the_only_place_is_taken(signed_in, on, cfg) -> None:  # noqa: F811
    await signed_in(lines=ANSWER)
    first = await _submit()
    await _skipped()
    await oc.run_next(cfg)
    job = await _job(first)
    assert job.status == "done", job.error_message
    assert await _dispatch(902) == OPENCODE


async def test_a_task_that_waits_for_its_reset_does_not_take_the_place(on) -> None:
    waiting = await _submit()
    async with get_session() as s:
        (await s.get(DeepJobRow, waiting)).run_after = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1)
    assert await _dispatch(901) == OPENCODE


async def test_a_sign_in_is_going_on(on, monkeypatch) -> None:
    monkeypatch.setattr(ls, "latest_session", AsyncMock(return_value=type("S", (), {
        "state": next(iter(ls.ACTIVE))})()))
    await _skipped()


async def test_the_account_is_signed_out(on) -> None:
    now = datetime.now(UTC).replace(tzinfo=None)
    async with get_session() as s:
        s.add(AgentLoginStatusRow(provider="opencode-sub", account_id="owner", logged_in=False, checked_at=now, changed_at=now))
    await _skipped()


async def test_a_known_limit_is_not_asked_again_before_its_reset(on) -> None:
    waiting = await _submit()
    reset = datetime.fromtimestamp(SOON / 1000, UTC).replace(tzinfo=None)
    await append_event(waiting, RunWaitingQuota(not_before=reset.isoformat(), attempt=1, reset_reported=True))
    async with get_session() as s:
        (await s.get(DeepJobRow, waiting)).run_after = reset
    await _skipped()


async def _until_text(run_id: int = 901) -> None:
    for _ in range(600):
        if "message.delta" in await _events(run_id):
            return
        await asyncio.sleep(0.05)
    raise AssertionError("the task did not start")


@pytest.mark.parametrize("stop", ["deadline", "cancel"])
async def test_a_stopped_run_leaves_opencode_free_for_the_next_review(
        signed_in, on, cfg, monkeypatch, stop) -> None:  # noqa: F811
    monkeypatch.setattr(route_queues, "resolve", AsyncMock(return_value=_stored(3 if stop == "deadline" else 60)))
    await signed_in(lines=[text("a")], hang=True)
    assert await _dispatch(901) == OPENCODE
    lane = asyncio.create_task(oc.run_next(cfg))
    if stop == "cancel":
        await _until_text()
        await cancel_run(901, qa.PROJECT)
    await asyncio.wait_for(lane, 50)
    events = await _events(901)
    assert ("run.timed_out" if stop == "deadline" else "run.cancelled") in events and "run.failed" not in events
    assert await _dispatch(902) == OPENCODE


@pytest.mark.parametrize("plan", [
    {"lines": [text(VERDICT), step(0.01)]},
    {"lines": [text("Looks good."), step()]},                                           # no verdict
    {"lines": [{"type": "error", "error": {"type": "x"}}], "exit": 1},                  # the model failed
])
async def test_the_next_review_asks_opencode_again(signed_in, on, cfg, plan) -> None:  # noqa: F811
    await signed_in(**plan)
    assert await _dispatch(901) == OPENCODE
    await oc.run_next(cfg)
    assert await _dispatch(902) == OPENCODE


async def test_an_unreadable_state_or_a_closed_project(on, monkeypatch) -> None:
    monkeypatch.setattr(qa, "quota_resets", AsyncMock(side_effect=OSError))
    await _skipped()
    monkeypatch.setattr(qa, "project_allowed", lambda pid: False)
    await _skipped(902)


# ─── the grant and the client's wait ─────────────────────────────────────────


async def test_the_grant_covers_only_a_review(signed_in, on, cfg, tmp_path) -> None:  # noqa: F811
    await signed_in(lines=ANSWER)
    assert await _dispatch(901) == OPENCODE
    async with get_session() as s:
        job = await s.get(DeepJobRow, 901)
        client = job.request["client_job"]
        original = client["fallback_request"] | {"workflow": "server-dispatcher"}
        job.request = {**job.request, "client_job": {**client, "fallback_request": original}}
    await oc.run_next(cfg)
    assert (await _job(901)).request["subscription_tried"]["error"].startswith("opencode_not_allowed")
    assert _calls(tmp_path) == ""


async def test_the_lane_lock_keeps_one_run_at_a_time(on, cfg) -> None:  # noqa: F811
    assert await _dispatch(901) == OPENCODE
    async with session_lock(*oc.LANE):
        assert await oc.run_next(cfg) is False
    assert (await _job(901)).capability == OPENCODE_CAPABILITY


async def _client():
    key = generate_project_key()
    async with get_session() as s:
        s.add(ProjectRow(id=qa.PROJECT, name="vera", project_key_hash=hash_project_key(key),
                         project_key_prefix=key[:12], allowed_scopes=["llm:chat", "llm:agent"], is_active=True))
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"X-Project-Key": key})


async def test_the_submit_answer_counts_the_extra_step(on) -> None:
    waits = {}
    async with await _client() as client:
        for workflow in (qa.WORKFLOW, "server-dispatcher"):
            reply = await client.post(f"/v1/jobs?queue={qa.QUEUE}", json={
                "messages": REVIEW["messages"], "workflow": workflow, "response_format": {"type": "json_object"}})
            assert reply.status_code == 202, reply.text
            waits[workflow] = reply.json()["wait_s"]
    assert waits[qa.WORKFLOW] - waits["server-dispatcher"] == 300


async def test_the_client_reads_the_verdict_and_who_gave_it(signed_in, on, cfg) -> None:  # noqa: F811
    """The fields Vera checks before she accepts a verdict."""
    await signed_in(lines=ANSWER)
    async with await _client() as client:
        assert await _dispatch(901) == OPENCODE
        await oc.run_next(cfg)
        body = (await client.get("/v1/jobs/901")).json()
    assert (body["status"], json.loads(body["text"])["approved"]) == ("done", True)
    assert (body["provider"], body["model"]) == ("opencode-sub", OPENCODE)
    assert body["route"]["chosen"] == {"provider": "opencode-sub", "model": OPENCODE}
    assert body["model_served"] in (None, "kimi")
