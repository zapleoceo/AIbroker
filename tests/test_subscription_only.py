"""`key_tier: "subscription"`: no API key, free or paid, ever gets the payload of such a job."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text, update

from aibroker.agent import failover
from aibroker.agent.events import RunCompleted, RunFailed, RunTimedOut
from aibroker.agent.runs import append_event
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import DeepJobRow, ProjectRow
from aibroker.db.queue_models import RouteQueueVersionRow
from aibroker.main import app
from aibroker.routes import proxy
from aibroker.routing.key_tier import normalize
from aibroker.routing.queues import QueueStep, QueueVersion
from aibroker.scripts import reroute_to_batch
from aibroker.services import job_queue, route_queues, subscription_chain, subscription_only
from tests.test_job_queue import ON_SQLITE
from tests.test_queue_subscription_steps import (  # noqa: F401 - subscriptions is a fixture
    subscription_account_block,
    subscriptions,
)
from tests.test_route_queues import _store
from tests.test_routes_proxy import _make_project

SONNET, SOL, HAIKU = ("claude-sub/claude-sonnet-5-5", "codex-sub/gpt-6.1-sol",
                      "claude-sub/claude-haiku-5-5")
QUEUE = "agent.financier"
SUBS = [{"provider": "claude-sub", "model": SONNET, "timeout_ms": 60_000},
        {"provider": "codex-sub", "model": SOL, "timeout_ms": 60_000}]
FREE = {"provider": "gemini", "tier": "free", "timeout_ms": 10_000}
PAID = {"provider": "gemini", "tier": "paid", "timeout_ms": 10_000}
BODY = {"messages": [{"role": "user", "content": "private ledger"}], "key_tier": "subscription",
        "subscription_models": [SONNET, SOL]}
URL = f"/v1/jobs?queue={QUEUE}"
CODE = subscription_only.UNAVAILABLE
client = TestClient(app)


@pytest.fixture
async def api(subscriptions, monkeypatch):  # noqa: F811
    """The financier queue with two subscriptions; every API walk is recorded in `run_chat`."""
    route_queues.clear_cache()
    monkeypatch.setattr(get_settings(), "ROUTE_QUEUES_ENABLED", True)
    monkeypatch.setattr(proxy, "project_allowed", lambda _: True)
    run_chat = AsyncMock(return_value=None)
    monkeypatch.setattr(job_queue, "run_chat", run_chat)
    await _store(QUEUE, SUBS, deadline_ms=300_000)
    key, _ = await _make_project(["llm:chat", "llm:agent"])
    yield SimpleNamespace(headers={"X-Project-Key": key}, run_chat=run_chat)
    route_queues.clear_cache()


async def _set_steps(steps: list[dict]) -> None:
    async with get_session() as s:
        await s.execute(update(RouteQueueVersionRow).where(RouteQueueVersionRow.name == QUEUE)
                        .values(steps=steps))


def _submit(api, **changes) -> int:
    r = client.post(URL, headers=api.headers, json={**BODY, **changes})
    assert r.status_code == 202, r.text
    return r.json()["job_id"]


async def _get(job_id: int) -> DeepJobRow:
    async with get_session() as s:
        return await s.get(DeepJobRow, job_id)


async def _claim(job_id: int, retry: int | None = None) -> DeepJobRow:
    """What the dispatcher does with a pending row; returns the row after the run."""
    async with get_session() as s:
        row = await s.get(DeepJobRow, job_id)
        row.status, row.started_at = "running", datetime.now(UTC).replace(tzinfo=None)
        if retry is not None:
            row.retry_count = retry
    await job_queue._execute(row)
    return await _get(job_id)


def _ended(api, job: DeepJobRow) -> None:
    api.run_chat.assert_not_awaited()
    assert job.status == "error" and job.error_message.startswith(CODE), job.error_message
    polled = client.get(f"/v1/jobs/{job.id}", headers=api.headers).json()
    assert polled["error_code"] == CODE and polled["text"] is None


# --- admission ----------------------------------------------------------------


async def test_a_queue_changed_to_free_before_the_submit_is_refused(api):
    path = f"/v1/queues/{QUEUE}/readiness?key_tier=subscription&subscription_models={SOL}"
    ready = client.get(path, headers=api.headers).json()
    assert ready["ready"] is True and ready["key_tier"] == "subscription"
    await _set_steps([FREE, PAID])
    r = client.post(URL, headers=api.headers, json=BODY)
    assert r.status_code == 409 and r.json()["error"] == {"type": CODE, "stage": "before_job"}
    ready = client.get(path, headers=api.headers).json()
    assert (ready["ready"], ready["reason"]) == (False, "subscription_required")
    async with get_session() as s:
        assert not (await s.execute(select(DeepJobRow.id))).first()


@pytest.mark.parametrize("change", [
    {"key_tier": "subscriptions"}, {"key_tier": "auto"}, {"subscription_models": []},
    {"subscription_models": [SONNET, "gemini/gemini-2.5-flash"]},
    {"subscription_models": ["claude-sub/unknown"]}, {"subscription_models": SONNET},
    {"subscription_model": SONNET}, {"model": "gemini/gemini-2.5-flash"}, {"model": HAIKU},
])
async def test_unsupported_values_are_a_422(api, change):
    assert client.post(URL, headers=api.headers, json={**BODY, **change}).status_code == 422


async def test_other_refusals_before_a_job_exists(api):
    tool = {"type": "function", "function": {"name": "f", "parameters": {
        "type": "object", "properties": {}, "required": [], "additionalProperties": False}}}
    r = client.post(URL, headers=api.headers, json={**BODY, "tools": [tool]})
    assert r.status_code == 400, r.text
    r = client.post(URL, headers=api.headers, json={**BODY, "subscription_models": [HAIKU]})
    assert r.status_code == 409
    r = client.post("/v1/jobs?capability=chat:smart", headers=api.headers, json=BODY)
    assert r.status_code == 409             # the lane has no subscription for this project
    key, _ = await _make_project(["llm:chat"])
    assert client.post(URL, headers={"X-Project-Key": key}, json=BODY).status_code == 403
    for query in ("subscription_models=" + SONNET, "key_tier=subscription&subscription_models=x",
                  "key_tier=free"):
        r = client.get(f"/v1/queues/{QUEUE}/readiness?{query}", headers=api.headers)
        assert r.status_code == 422


async def test_ordinary_requests_still_ignore_unknown_fields(api):
    await _set_steps([FREE])
    r = client.post(URL, headers=api.headers, json={"messages": BODY["messages"], "nonsense": 1})
    assert r.status_code == 202
    row = await _get(r.json()["job_id"])
    assert row.request["max_tokens"] and "key_tier" not in row.request


async def test_a_pinned_model_keeps_its_list_for_a_quota_failover(api, monkeypatch):
    monkeypatch.setattr(proxy, "subscription_model_verified", lambda _: True)
    monkeypatch.setattr(proxy, "policy_for", lambda _: None)
    monkeypatch.setattr(proxy, "policy_violation", lambda *a, **k: None)
    monkeypatch.setattr(proxy, "wake_worker", AsyncMock())
    create = AsyncMock(return_value=(77, True))
    monkeypatch.setattr(proxy, "create_run", create)
    r = client.post("/v1/jobs?capability=chat:smart", headers=api.headers,
                    json={**BODY, "model": SOL})
    assert r.status_code == 202, r.text
    stored = create.await_args.kwargs["client_job"]
    assert (stored["key_tier"], stored["subscription_models"]) == ("subscription", [SONNET, SOL])
    monkeypatch.setattr(failover, "subscription_model_verified", lambda _: True)
    job = SimpleNamespace(request={"client_job": stored}, project_id=1)
    assert failover.compatibility_problem(job, SONNET) is None
    assert "subscription_models" in failover.compatibility_problem(job, HAIKU)
    assert reroute_to_batch.batch_request({"prompt": "p", "client_job": stored}, 100) is None


# --- execution ----------------------------------------------------------------


async def test_a_queue_changed_to_free_after_admission_ends_the_job(api):
    job_id = _submit(api)
    await _set_steps([FREE, PAID])
    _ended(api, await _claim(job_id))


@pytest.mark.parametrize("steps", [[FREE, *SUBS, PAID], [SUBS[0], FREE, SUBS[1]]])
async def test_api_steps_are_skipped_wherever_they_stand(api, steps):
    await _set_steps(steps)
    job_id = _submit(api)
    for event, model in ((RunFailed(error_class="quota_exhausted", message="limit"), SONNET),
                         (RunTimedOut(limit="deadline"), SOL)):
        job = await _claim(job_id)
        sent = job.request["client_job"]
        assert job.capability.startswith("agent:") and sent["model"] == model
        assert job.request["accept_paid_continuation_risk"] is False
        await append_event(job_id, event)
        assert (await _get(job_id)).request["key_tier"] == "subscription"
    _ended(api, await _claim(job_id))


async def test_a_failed_subscription_meets_a_queue_that_became_free(api):
    job_id = _submit(api)
    await _claim(job_id)
    await append_event(job_id, RunTimedOut(limit="deadline"))      # also what a dead worker leaves
    await _set_steps([FREE, PAID])
    _ended(api, await _claim(job_id))


async def test_the_answer_names_the_exact_model(api):
    job_id = _submit(api, subscription_models=[SOL])
    job = await _claim(job_id)
    assert job.request["client_job"]["model"] == SOL               # the first step is not listed
    await append_event(job_id, RunCompleted(final_text="ok"))
    job = await _get(job_id)
    assert job.status == "done" and job.result_meta["model"] == SOL
    assert job.result_meta["route"]["chosen"] == {"provider": "codex-sub", "model": SOL}
    api.run_chat.assert_not_awaited()


@pytest.mark.parametrize("retry", [0, job_queue._MAX_RETRIES - 1])
async def test_a_busy_subscription_is_waited_for_even_on_the_last_retry(api, monkeypatch, retry):
    monkeypatch.setattr(subscription_chain, "account_block", AsyncMock(return_value="paused"))
    requeue = AsyncMock()
    monkeypatch.setattr(job_queue, "_requeue_or_fail", requeue)
    await _claim(_submit(api), retry)
    api.run_chat.assert_not_awaited()
    assert requeue.await_args.args[2].startswith(f"{CODE}: ") and "paused" in requeue.await_args.args[2]


async def test_no_paid_continuation_when_the_owner_did_not_confirm_it_off(api, monkeypatch):
    job_id = _submit(api)
    monkeypatch.setattr(subscription_chain, "account_block", subscription_account_block)
    for flag in ("AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF", "AGENT_PAID_CONTINUATION_VERIFIED_OFF"):
        monkeypatch.setattr(get_settings(), flag, False)
    requeue = AsyncMock()
    monkeypatch.setattr(job_queue, "_requeue_or_fail", requeue)
    job = await _claim(job_id, job_queue._MAX_RETRIES - 1)
    api.run_chat.assert_not_awaited()
    assert job.capability == "chat:fast" and "billing gate" in requeue.await_args.args[2]


async def test_a_short_queue_does_not_wait(api, monkeypatch):
    async with get_session() as s:
        await s.execute(update(RouteQueueVersionRow).values(
            deadline_ms=45_000, steps=[{**step, "timeout_ms": 20_000} for step in SUBS]))
    monkeypatch.setattr(subscription_chain, "account_block", AsyncMock(return_value="paused"))
    _ended(api, await _claim(_submit(api)))


async def test_a_lane_without_a_queue_uses_the_project_list_only(api, monkeypatch):
    async with get_session() as s:
        pid = await s.scalar(select(ProjectRow.id).order_by(ProjectRow.id.desc()).limit(1))
    monkeypatch.setattr(get_settings(), "SUBSCRIPTION_PRIMARY", json.dumps(
        {str(pid): {"model": SOL, "capabilities": ["chat:smart"]}}))
    r = client.post("/v1/jobs?capability=chat:smart", headers=api.headers, json=BODY)
    assert r.status_code == 202, r.text
    monkeypatch.setattr(get_settings(), "SUBSCRIPTION_PRIMARY", "{}")
    _ended(api, await _claim(r.json()["job_id"]))


async def test_a_rolled_back_dispatcher_cannot_walk_api_keys(api):
    """An older version reads max_tokens for its API walk and ends the job without it."""
    row = await _get(_submit(api))
    assert "max_tokens" not in row.request and KeyError in job_queue._DETERMINISTIC_ERRORS
    with pytest.raises(ValueError, match="may not use an API key"):
        normalize(row.request["key_tier"])


@pytest.mark.skipif(ON_SQLITE, reason="make_interval / SKIP LOCKED: Postgres only")
async def test_a_reclaim_after_a_restart_meets_a_free_queue(api):
    job_id = _submit(api)
    async with get_session() as s:
        await s.execute(
            text("UPDATE deep_jobs SET status='running', "
                 "started_at = now() - make_interval(secs => :old) WHERE id = :id"),
            {"old": job_queue._STALE_RUNNING_S + 60, "id": job_id})
    await _set_steps([FREE, PAID])
    await job_queue._requeue_stale_running()
    async with get_session() as s:
        row = await s.get(DeepJobRow, job_id)
        assert (row.status, row.request["key_tier"]) == ("pending", "subscription")
        row.run_after = None
    assert await job_queue.drain_once() == 1
    _ended(api, await _get(job_id))


async def test_a_listed_pin_is_not_replaced_by_a_newer_model(subscriptions, monkeypatch):  # noqa: F811
    newer = "claude-sub/claude-sonnet-5-6"
    monkeypatch.setattr(subscription_chain, "verified_subscription_ids", lambda: frozenset({newer}))
    monkeypatch.setattr(subscription_chain, "route_configured", lambda *a: True)
    monkeypatch.setattr(subscription_chain, "queue_model_proofs", AsyncMock(return_value={}))
    queue = QueueVersion(name=QUEUE, version=1, capability="chat:fast", deadline_ms=300_000, steps=(
        QueueStep("claude-sub", SONNET, timeout_ms=60_000, follow_latest=True),))
    for listed, expected in ((None, (newer,)), ([SONNET], (SONNET,)), ([SOL], ())):
        req = {"key_tier": "subscription", "subscription_models": listed}
        found = await subscription_only.routes(ProjectRow(id=1), "chat:fast", req, queue)
        assert found.models == expected
