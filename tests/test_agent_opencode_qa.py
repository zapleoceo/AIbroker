"""PR reviews go to OpenCode Go first and never get stuck there: agent/opencode_qa.py on the fake CLI
(docs/opencode-login.md, "PR review")."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update

from aibroker.agent import login_sessions as ls
from aibroker.agent import opencode_cli as oc
from aibroker.agent import opencode_login as ol
from aibroker.agent import opencode_qa as qa
from aibroker.agent.adapter import AgentRunSpec
from aibroker.agent.constants import OPENCODE_CAPABILITY
from aibroker.agent.events import RunFailed, RunWaitingQuota
from aibroker.agent.lock import session_lock
from aibroker.agent.policy import ProjectPolicy
from aibroker.agent.runs import append_event, cancel_run
from aibroker.agent.worker import fail_stale_agent_runs
from aibroker.auth import generate_project_key, hash_project_key
from aibroker.config import Settings, get_settings
from aibroker.db import get_session
from aibroker.db.models import (
    AgentLoginStatusRow,
    AgentRunEventRow,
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
QUEUE = QueueVersion(name=qa.QUEUE, version=7, capability="chat:smart", kind="agent", deadline_ms=600_000, steps=(
    QueueStep("claude-sub", model=SONNET, timeout_ms=300_000),
    QueueStep("codex-sub", model=SOL, timeout_ms=300_000)))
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
    assert qa.lead(QUEUE, qa.PROJECT, REVIEW | {"key_tier": "auto", "no_paid": True}) is not QUEUE
    assert qa.lead(QUEUE, qa.PROJECT, REVIEW | request_) is QUEUE


def test_other_queues_and_projects_stay_as_they_are(on) -> None:
    for name in ("agent.office", "agent.office.dev", "chat-smart"):
        other = replace(QUEUE, name=name)
        assert qa.lead(other, qa.PROJECT, REVIEW) is other
    assert qa.lead(QUEUE, 21, REVIEW) is QUEUE
    mixed = replace(QUEUE, steps=(QueueStep("gemini", timeout_ms=1000), *QUEUE.steps))
    assert qa.lead(mixed, qa.PROJECT, REVIEW) is mixed


async def test_the_dispatcher_still_starts_with_sonnet(signed_in, on) -> None:  # noqa: F811
    await signed_in(lines=ANSWER)
    assert await _dispatch(901, workflow="server-dispatcher") == SONNET
    assert (await _job(901)).request["client_job"]["response_format"] == {"type": "json_object"}


@pytest.mark.parametrize(("name", "value"), [
    ("AGENT_OPENCODE_ENABLED", False), ("AGENT_OPENCODE_RUNS_ENABLED", False),
    ("AGENT_OPENCODE_QA_MODEL", ""), ("AGENT_OPENCODE_QA_MODEL", " "),
    ("AGENT_OPENCODE_QA_MODEL", "openai/gpt"), ("AGENT_OPENCODE_QA_MODEL", "glm 5"),
])
async def test_without_a_switch_or_a_model_nothing_changes(on, monkeypatch, name, value) -> None:
    monkeypatch.setattr(on, name, value)
    look = AsyncMock()
    monkeypatch.setattr(qa, "problem", look)
    assert qa.lead(QUEUE, qa.PROJECT, REVIEW) is QUEUE
    assert await _dispatch(901) == SONNET
    look.assert_not_awaited()


def test_it_is_off_by_default_and_no_stored_queue_can_name_it() -> None:
    fields = Settings.model_fields
    assert fields["AGENT_OPENCODE_QA_MODEL"].default == ""
    assert fields["AGENT_OPENCODE_ENABLED"].default is fields["AGENT_OPENCODE_RUNS_ENABLED"].default is False
    stored = replace(QUEUE, steps=(QueueStep("opencode-sub", model=OPENCODE, timeout_ms=1000), *QUEUE.steps))
    assert queues.problems(stored) and not queues.problems(QUEUE)


@pytest.mark.parametrize("name", ["glm-5.3", "opencode-go/glm-5.3", " opencode-go/glm-5.3 "])
def test_the_model_comes_from_the_setting(on, monkeypatch, name) -> None:
    monkeypatch.setattr(on, "AGENT_OPENCODE_QA_MODEL", name)
    monkeypatch.setattr(on, "AGENT_OPENCODE_QA_TIMEOUT_S", 90)
    led = qa.lead(QUEUE, qa.PROJECT, REVIEW)
    assert led.steps[0] == QueueStep("opencode-sub", model="opencode-sub/glm-5.3", timeout_ms=90_000)
    assert led.steps[1:] == QUEUE.steps
    assert led.run_deadline_ms == QUEUE.run_deadline_ms + 90_000          # the spare models lose nothing


# ─── every refusal goes on to Sonnet, then Sol ───────────────────────────────


@pytest.mark.parametrize(("plan", "error"), [
    ({"limits": limits(budgets=[{"limit": 5, "coverage": "all"}])}, "billing_mode_refused"),    # balance_open
    ({"limits": limits(weekly=meter(100, True))}, "quota_exhausted"),
    ({"lines": [{"type": "error", "error": {"type": "provider.go-limit"}}], "exit": 1}, "quota_exhausted"),
    ({"limits": None}, "quota_unknown"),
    ({"lines": [text(VERDICT), step(0.01)]}, "billing_mode_refused"),
    ({"cost": 0.5}, "billing_mode_refused"),
    ({"provider": "opencode"}, "billing_mode_refused"),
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
    monkeypatch.setattr(on, "AGENT_OPENCODE_QA_TIMEOUT_S", 2)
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
    """Also with the switches off or another model by now, and the spare models keep their whole time."""
    tried = REVIEW | {"subscription_tried": {"model": OPENCODE}, "subscription_tried_models": [OPENCODE]}
    route = {"steps": [{"model": OPENCODE, "ms": 400_000}]}
    for model in ("kimi", "glm-5.3", ""):
        monkeypatch.setattr(on, "AGENT_OPENCODE_QA_MODEL", model)
        led = qa.lead(QUEUE, qa.PROJECT, tried, route)
        assert [s.model for s in led.steps] == [OPENCODE, SONNET, SOL]
        assert led.run_deadline_ms == QUEUE.run_deadline_ms + 400_000
        assert await subscription_chain.choose(
            ProjectRow(id=qa.PROJECT), (OPENCODE,), frozenset({OPENCODE}), AsyncMock()) == \
            subscription_chain.Choice(skipped=[f"{OPENCODE}: already tried"])
    assert qa.lead(QUEUE, qa.PROJECT, REVIEW | {"subscription_tried_models": [SONNET]}) is QUEUE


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


async def test_one_charge_stops_the_reviews_on_opencode(signed_in, on, cfg, tmp_path, caplog) -> None:  # noqa: F811
    await signed_in(lines=[text(VERDICT), step(0.01)])
    assert await _dispatch(901) == OPENCODE
    await oc.run_next(cfg)
    await _skipped(902)
    assert _calls(tmp_path).count("run ") == 1 and "charged to the balance" in caplog.text


async def _spend(run_id: int = 901) -> list[str]:
    return [e["charged"] for e in (await _events(run_id)).get("run.spend", [])]


async def _until_text(run_id: int = 901) -> None:
    for _ in range(600):
        if "message.delta" in await _events(run_id):
            return
        await asyncio.sleep(0.05)
    raise AssertionError("the task did not start")


@pytest.mark.parametrize("stop", ["deadline", "cancel"])
@pytest.mark.parametrize(("cost", "charged"), [(0.5, "yes"), (0, "no")])
async def test_a_stopped_run_keeps_its_charge(
        signed_in, on, cfg, monkeypatch, stop, cost, charged) -> None:  # noqa: F811
    """Only the record of the CLI shows the charge, and the outcome of the run does not."""
    monkeypatch.setattr(on, "AGENT_OPENCODE_QA_TIMEOUT_S", 3 if stop == "deadline" else 60)
    await signed_in(lines=[text("a")], hang=True, cost=cost)
    assert await _dispatch(901) == OPENCODE
    lane = asyncio.create_task(oc.run_next(cfg))
    if stop == "cancel":
        await _until_text()
        await cancel_run(901, qa.PROJECT)
    await asyncio.wait_for(lane, 50)
    events = await _events(901)
    assert ("run.timed_out" if stop == "deadline" else "run.cancelled") in events and "run.failed" not in events
    assert await _spend() == [charged]
    if charged == "yes":
        await _skipped(902)
    else:
        assert await _dispatch(902) == OPENCODE


async def test_a_stop_without_an_answer_pauses_too(signed_in, on, cfg, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(on, "AGENT_OPENCODE_QA_TIMEOUT_S", 3)
    box = await signed_in(lines=[text("a")], hang=True)
    call = ol.call

    async def lost(method, path, *args, **kw):
        if path == "/v1/run/cancel":
            raise ol.BoxError("unavailable")
        return await call(method, path, *args, **kw)

    monkeypatch.setattr(ol, "call", lost)
    assert await _dispatch(901) == OPENCODE
    await asyncio.wait_for(oc.run_next(cfg), 50)
    assert await _spend() == ["unknown"]
    await _skipped(902)
    await box.cancel_run(box.run.id)


async def test_a_lost_executor_pauses_too(signed_in, on, cfg, make) -> None:  # noqa: F811
    """The api is restarted during the run: nobody reads the spend, the sweep ends the run."""
    box = await signed_in(lines=[text("a")], hang=True)
    assert await _dispatch(901) == OPENCODE
    lane = asyncio.create_task(oc.run_next(cfg))
    await _until_text()
    lane.cancel()
    await asyncio.wait({lane})
    async with get_session() as s:
        (await s.get(DeepJobRow, 901)).started_at = datetime(2020, 1, 1)
    assert await fail_stale_agent_runs() == 1
    assert (await _job(901)).request["subscription_tried"]["error"].startswith("worker_lost")
    assert await _spend() == []
    await _skipped(902)
    await box.cancel_run(box.run.id)


@pytest.mark.parametrize("plan", [{"provider": "opencode"}, {"lines": [text(VERDICT), step(None)]}])
async def test_an_unverified_spend_pauses_too(signed_in, on, cfg, plan) -> None:  # noqa: F811
    await signed_in(**{"lines": ANSWER, **plan})
    assert await _dispatch(901) == OPENCODE
    await oc.run_next(cfg)
    assert await _spend() == ["unknown"]
    await _skipped(902)


async def test_the_pause_ends_after_a_day(signed_in, on, cfg) -> None:  # noqa: F811
    await signed_in(lines=[text(VERDICT), step(0.01)])
    assert await _dispatch(901) == OPENCODE
    await oc.run_next(cfg)
    await _skipped(902)
    async with get_session() as s:
        await s.execute(update(AgentRunEventRow).values(ts=AgentRunEventRow.ts - qa.CHARGE_PAUSE))
    assert await _dispatch(903) == OPENCODE


@pytest.mark.parametrize("plan", [
    {"lines": ANSWER},
    {"lines": [text("Looks good."), step()]},                                           # no verdict
    {"lines": [{"type": "error", "error": {"type": "x"}}], "exit": 1},                  # the model failed
    {"limits": limits(budgets=[{"limit": 5, "coverage": "all"}])},                       # refused before the start
])
async def test_a_run_without_a_charge_gives_no_pause(signed_in, on, cfg, plan) -> None:  # noqa: F811
    await signed_in(**plan)
    assert await _dispatch(901) == OPENCODE
    await oc.run_next(cfg)
    assert await _spend() == ([] if "limits" in plan else ["no"])
    assert await _dispatch(902) == OPENCODE


async def test_a_refused_start_is_no_charge_and_a_lost_one_is_not_known(monkeypatch, tmp_path) -> None:
    for code, spend in (("busy", "no"), ("unavailable", "unknown"), ("internal", "unknown")):
        monkeypatch.setattr(ol, "call", AsyncMock(side_effect=ol.BoxError(code)))
        cli = oc.OpenCodeCLI()
        spec = AgentRunSpec(run_id=1, capability=OPENCODE_CAPABILITY, prompt="x", workspace=str(tmp_path),
                            account_id="owner", model="kimi")
        assert [e.type async for e in cli.start(spec)] == ["run.failed"]
        assert cli.spend == spend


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
    assert waits[qa.WORKFLOW] - waits["server-dispatcher"] == get_settings().AGENT_OPENCODE_QA_TIMEOUT_S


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
