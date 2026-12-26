"""An OpenCode step works in any chain and as a pinned model, and a job never gets stuck there: the common
subscription route on the fake CLI (docs/opencode-login.md, "Models")."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from aibroker.agent import opencode_cli as oc
from aibroker.agent import opencode_qa as qa
from aibroker.agent.constants import OPENCODE_CAPABILITY
from aibroker.agent.events import RunFailed, RunWaitingQuota
from aibroker.agent.lock import session_lock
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
from aibroker.services import (
    job_queue,
    model_refresh,
    route_queues,
    subscription_chain,
    subscription_primary,
)
from tests.test_agent_opencode import (  # noqa: F401 - the fixtures `cfg`, `make` and `signed_in`
    SOON,
    _calls,
    _events,
    _give,
    _last,
    _submit,
    cfg,
    limits,
    make,
    meter,
    signed_in,
    step,
    text,
)
from tests.test_queue_subscription_steps import (  # noqa: F401 - a fixture
    PID,
    _sniffer_request,
    subscriptions,
)
from tests.test_queue_subscription_steps import (
    _job as _new_job,
)
from tests.test_subscription_jobs import _image_block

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


ACCOUNT_BLOCK = subscription_chain.account_block


@pytest.fixture
async def on(cfg, subscriptions, monkeypatch):  # noqa: F811
    """Everything switched on; claude-sub and codex-sub are free to take a run."""
    s = get_settings()
    for name in ("AGENT_OPENCODE_ENABLED", "ROUTE_QUEUES_ENABLED"):
        monkeypatch.setattr(s, name, True)
    pick = subscription_chain._account

    async def account(project_id, provider):
        return "owner" if provider == "opencode-sub" else await pick(project_id, provider)

    async def block(provider, account, **kw):
        return await ACCOUNT_BLOCK(provider, account, **kw) if provider == "opencode-sub" else None

    monkeypatch.setattr(subscription_chain, "_account", account)
    monkeypatch.setattr(subscription_chain, "account_block", block)
    monkeypatch.setattr(route_queues, "resolve", AsyncMock(return_value=QUEUE))
    await model_refresh.sync_offered("opencode-sub", {"kimi": 200_000, "glm-5.3": None})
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


async def test_another_chain_and_project_get_it_too(signed_in, on, cfg, tmp_path, monkeypatch) -> None:  # noqa: F811
    """The answer keeps the format the caller asked for: only a PR review is a verdict."""
    queue = replace(QUEUE, name="agent.office", steps=(replace(QUEUE.steps[0], model="opencode-sub/glm-5.3"), *BASE.steps))
    assert not queues.problems(queue)
    monkeypatch.setattr(route_queues, "resolve", AsyncMock(return_value=queue))
    await signed_in(lines=[text("Hello."), step()])
    assert await _dispatch(901, queue="agent.office", workflow="chat", response_format=None) == "opencode-sub/glm-5.3"
    assert await oc.run_next(cfg) is True
    job = await _job(901)
    assert (job.status, job.result_text) == ("done", "Hello.")
    assert _calls(tmp_path).startswith("run opencode-go/glm-5.3 ")


async def test_the_sniffer_answers_with_its_tools(signed_in, on, cfg, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(on, "SNIFFER_SUBSCRIPTION_PROJECT_ID", PID)
    monkeypatch.setattr(oc, "TOOL_S", 0.05)
    await signed_in(lines=[], after=[step()], calls=[["catalog_search", {}]])
    request = _sniffer_request()
    row, project = await _new_job(990980, request, "chat:sales")
    assert subscription_primary.wants_subscription(PID, row.capability, request, (OPENCODE,))
    assert await subscription_primary.hand_off(row, project, request, models=(OPENCODE,))
    lane = asyncio.create_task(oc.run_next(cfg))
    assert await _give(row.id, "two flats") == "catalog_search"
    await asyncio.wait_for(lane, 30)
    job = await _job(row.id)
    assert (job.status, job.capability) == ("done", OPENCODE_CAPABILITY) and "two flats" in job.result_text


@pytest.mark.parametrize("change", [
    {}, {"name": "agent.office"}, {"steps": QUEUE.steps[:1]}, {"steps": (*BASE.steps, QUEUE.steps[0])}])
async def test_any_chain_may_name_any_offered_model(on, change) -> None:
    assert not queues.problems(replace(QUEUE, **change))


@pytest.mark.parametrize("step_", [
    {"model": "opencode-sub/not-offered"}, {"model": "opencode-sub/"}, {"model": "kimi"}, {"follow_latest": True}])
async def test_a_chain_names_only_offered_models(on, step_) -> None:
    assert queues.problems(replace(QUEUE, steps=(replace(QUEUE.steps[0], **step_), *BASE.steps)))


async def test_a_stored_chain_survives_until_the_list_is_read(on) -> None:
    """Right after the release the table has no OpenCode model yet: the step is skipped, the chain works."""
    from aibroker.providers import model_table

    model_table.reset()
    assert not queues.problems(QUEUE)
    assert queues.problems(_stored(model="opencode-sub/"))
    subscription_chain.subscription_model_verified = lambda m: m != OPENCODE        # restored by `subscriptions`
    assert await _dispatch(901) == SONNET


async def test_an_image_goes_to_the_models_that_see_it(on, monkeypatch) -> None:
    image = [{"type": "text", "text": "what is it"}, _image_block()]
    seeing = json.dumps({"claude-sub": [SONNET.split("/")[1]], "codex-sub": [SOL.split("/")[1]]})
    for name in ("MODELS", "VERIFIED_MODELS", "VISION_VERIFIED_MODELS"):
        monkeypatch.setattr(on, f"AGENT_SUBSCRIPTION_{name}", seeing)
    model_refresh.reset()
    await model_refresh.refresh(seed=True)
    assert await _dispatch(901, messages=[{"role": "user", "content": image}]) == SONNET


async def test_the_order_of_the_chain_is_kept(on, monkeypatch) -> None:
    last = replace(QUEUE, steps=(*BASE.steps, QUEUE.steps[0]))
    monkeypatch.setattr(route_queues, "resolve", AsyncMock(return_value=last))
    assert await _dispatch(901) == SONNET
    await append_event(901, RunFailed(error_class="worker_error", message="x"))
    assert await _dispatch(901) == SOL
    await append_event(901, RunFailed(error_class="worker_error", message="x"))
    assert await _dispatch(901) == OPENCODE


async def test_the_quick_second_look_starts_with_sonnet(signed_in, on) -> None:  # noqa: F811
    """The dispatcher waits under 9 s, less than the CLI needs."""
    await signed_in(lines=ANSWER)
    assert await _dispatch(901, workflow="server-dispatcher") == SONNET
    client_job = (await _job(901)).request["client_job"]
    assert client_job["response_format"] == {"type": "json_object"}
    route = client_job["route"]
    assert [step["model"] for step in route["plan"]["steps"]] == [SONNET, SOL]
    assert route["skipped_steps"] == [{"provider": "opencode-sub", "model": OPENCODE,
                                       "reason": "dispatcher_quick", "timeout_ms": 300_000}]


async def test_a_go_only_chain_refuses_the_quick_second_look(signed_in, on, monkeypatch) -> None:  # noqa: F811
    await signed_in(lines=ANSWER)
    go_only = replace(QUEUE, steps=QUEUE.steps[:1])
    resolve = AsyncMock(return_value=QUEUE)
    monkeypatch.setattr(route_queues, "resolve", resolve)
    async with await _client() as client:
        url = f"/v1/jobs?queue={qa.QUEUE}"
        payload = {"messages": REVIEW["messages"], "workflow": qa.QUICK_WORKFLOW}
        headers = {"Idempotency-Key": "quick-before-route-change"}
        accepted = await client.post(url, json=payload, headers=headers)
        assert accepted.status_code == 202
        resolve.return_value = go_only
        replay = await client.post(url, json=payload, headers=headers)
        assert replay.status_code == 200 and replay.json()["job_id"] == accepted.json()["job_id"]
        submit = await client.post(url, json=payload)
        assert submit.status_code == 503 and submit.json()["detail"] == qa.QUICK_NO_ROUTE
        assert await _dispatch(901, workflow=qa.QUICK_WORKFLOW) is None
        job = (await client.get("/v1/jobs/901")).json()
        assert job["status"] == "error"
        assert job["route"] == {"queue": qa.QUEUE, "version": go_only.version, "steps": [], "chosen": None}
        assert (await _job(901)).result_meta["route"] == {
            "queue": qa.QUEUE, "version": go_only.version, "steps": [], "chosen": None,
            "plan": {"deadline_ms": qa.for_request(go_only, {"workflow": qa.QUICK_WORKFLOW}).run_deadline_ms,
                     "steps": []},
            "skipped_steps": [{"provider": "opencode-sub", "model": OPENCODE,
                               "reason": "dispatcher_quick", "timeout_ms": 300_000}],
        }
        assert await _dispatch(902) == OPENCODE


@pytest.mark.parametrize("name", ["AGENT_OPENCODE_ENABLED", "AGENT_OPENCODE_RUNS_ENABLED"])
async def test_without_a_switch_the_step_is_skipped(on, monkeypatch, name) -> None:
    monkeypatch.setattr(on, name, False)
    assert not queues.problems(QUEUE)       # the chain itself stays valid
    assert await _dispatch(901) == SONNET
    assert Settings.model_fields[name].default is False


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
    await box.cancel_run(_last(box).id)


async def test_switched_off_after_the_hand_off(signed_in, on, cfg, monkeypatch, tmp_path) -> None:  # noqa: F811
    await signed_in(lines=ANSWER)
    assert await _dispatch(901) == OPENCODE
    monkeypatch.setattr(on, "AGENT_OPENCODE_RUNS_ENABLED", False)
    await oc.run_next(cfg)
    assert (await _job(901)).request["subscription_tried"]["error"].startswith("route_disabled")
    assert await _dispatch(901) == SONNET and _calls(tmp_path) == ""


async def test_a_run_nobody_takes_goes_on_to_sonnet(on) -> None:
    assert await _dispatch(901) == OPENCODE
    now = datetime.now(UTC).replace(tzinfo=None)
    assert await subscription_primary.expire_overdue(now + timedelta(seconds=50)) == 0
    assert await subscription_primary.expire_overdue(now + timedelta(seconds=65)) == 1
    assert await _dispatch(901) == SONNET


# ─── OpenCode cannot take it now: Sonnet at once ─────────────────────────────


async def _skipped(job_id: int = 901) -> None:
    assert await _dispatch(job_id) == SONNET
    assert "subscription_tried" not in (await _job(job_id)).request


async def test_a_review_waits_for_its_turn(signed_in, on, cfg) -> None:  # noqa: F811
    """One task runs at a time: the next one waits a minute for it, then another model answers."""
    await signed_in(lines=ANSWER)
    first = await _submit()
    assert await _dispatch(901) == OPENCODE
    assert await oc.run_next(cfg) and await oc.run_next(cfg)
    assert {(await _job(i)).status for i in (first, 901)} == {"done"}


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


async def test_an_unreadable_state(on, monkeypatch) -> None:
    monkeypatch.setattr(subscription_chain, "quota_resets", AsyncMock(side_effect=OSError))
    await _skipped()


# ─── the lane and the client's wait ─────────────────────────────────────────


async def test_a_lane_another_worker_holds_is_left_alone(on, cfg) -> None:  # noqa: F811
    assert await _dispatch(901) == OPENCODE
    async with session_lock(*oc._lane(0)):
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


async def test_a_pinned_model_is_a_plain_request(signed_in, on, cfg, tmp_path, monkeypatch) -> None:  # noqa: F811
    """`model: opencode-sub/<name>` without any chain, as for Claude and Codex."""
    await signed_in(lines=[text("Hello."), step()])
    async with await _client() as client:
        listed = {m["id"]: m for m in (await client.get("/v1/models")).json()["data"]}
        assert listed["opencode-sub/glm-5.3"]["available"] is True and OPENCODE in listed
        body = {"model": "opencode-sub/glm-5.3", "messages": [{"role": "user", "content": "hi"}]}
        reply = await client.post("/v1/jobs?capability=chat:smart", json=body)
        assert reply.status_code == 202, reply.text
        assert await oc.run_next(cfg) is True
        done = (await client.get(f"/v1/jobs/{reply.json()['job_id']}")).json()
        assert (done["status"], done["text"], done["provider"]) == ("done", "Hello.", "opencode-sub")
        monkeypatch.setattr(on, "AGENT_OPENCODE_RUNS_ENABLED", False)
        assert (await client.post("/v1/jobs?capability=chat:smart", json=body)).status_code == 503
    assert _calls(tmp_path).startswith("run opencode-go/glm-5.3 ")
