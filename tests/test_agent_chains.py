"""Agent chains: the owner sets models, order and timeouts; the total time and the lane follow."""
from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

import aibroker.services.llm_service as svc
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import DeepJobRow
from aibroker.main import app
from aibroker.providers.subscriptions import subscription_model
from aibroker.routing.queues import NIGHTLY, QueueStep, QueueVersion, on_lane, problems
from aibroker.services import job_queue, route_queues, subscription_primary
from aibroker.services.attempt import AttemptResult, Flow
from tests.test_early_retry import (  # noqa: F401
    _clean_state,
    _early_row,
    _record_calls,
    _recovered_gemini,
)
from tests.test_queue_admin import PATH, _save_body, console  # noqa: F401
from tests.test_queue_subscription_steps import _job, subscriptions  # noqa: F401
from tests.test_route_queues import (  # noqa: F401
    MSGS,
    PROJECT,
    _fresh_cache,
    _pool,
    _store,
    _stub_attempts,
)
from tests.test_routes_proxy import _make_project

TERRA, HAIKU = "codex-sub/gpt-6.1-terra", "claude-sub/claude-haiku-5-5"
LITE = "gemini/gemini-3.1-flash-lite"
SNIFFER = QueueVersion(
    name="agent.sniffer", version=6, capability="chat:sales", kind="agent", deadline_ms=180_000,
    steps=(QueueStep("codex-sub", TERRA, timeout_ms=90_000),
           QueueStep("claude-sub", HAIKU, timeout_ms=60_000),
           QueueStep("gemini", LITE, tier="free", timeout_ms=30_000)))
PNG = ("data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA"
       "60e6kgAAAABJRU5ErkJggg==")
BLIND = "groq/openai/gpt-oss-120b"
IMAGE = [{"role": "user", "content": [
    {"type": "text", "text": "read"},
    {"type": "image_url", "image_url": {"url": PNG}}]}]
PDF = [{"role": "user", "content": [
    {"type": "text", "text": "read"},
    {"type": "file", "file": {"file_data": "data:application/pdf;base64,JVBERi0xLjQK"}}]}]


# ─── the total time ─────────────────────────────────────────────────────────


def test_total_time_is_the_steps_plus_bounded_service_time():
    assert SNIFFER.run_deadline_ms == 210_000 and SNIFFER.deadline_ms == 180_000
    assert SNIFFER.longest_run_ms == 300_000            # still bounded by the chain
    assert replace(SNIFFER, deadline_ms=400_000).run_deadline_ms == 400_000   # never below the row
    assert replace(SNIFFER, deadline_ms=1).run_deadline_ms == 210_000
    assert not problems(replace(SNIFFER, deadline_ms=1))
    lane = replace(SNIFFER, kind="request_type", deadline_ms=100_000)
    assert lane.run_deadline_ms == 100_000
    assert "sum of step timeout_ms exceeds deadline_ms" in problems(lane)
    assert NIGHTLY.deadline_ms == 480_000 and not problems(NIGHTLY)


@pytest.mark.parametrize("kind,wall", [("agent", 60), ("request_type", 50)])
async def test_a_started_subscription_step_keeps_its_own_timeout(subscriptions, kind, wall):  # noqa: F811
    row, project = await _job(991101)
    row.created_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=160)
    queue = replace(SNIFFER, kind=kind)
    assert await subscription_primary.hand_off(
        row, project, dict(row.request), models=(HAIKU,), budgets={HAIKU: 60},
        queue_deadline_s=210, full_step=queue.is_agent)
    async with get_session() as s:
        job = await s.get(DeepJobRow, row.id)
    assert abs(job.request["wall_timeout_s"] - wall) <= 1
    assert abs(job.request["idle_timeout_s"] - wall) <= 1
    assert job.request["deadline_s"] <= 211        # the START is still bounded
    assert job.request["client_job"]["queue_timeout_s"] <= 20


async def test_no_step_starts_after_the_chain_time(subscriptions):  # noqa: F811
    row, project = await _job(991102)
    row.created_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=211)
    assert not await subscription_primary.hand_off(
        row, project, dict(row.request), models=(HAIKU,), budgets={HAIKU: 60},
        queue_deadline_s=210, full_step=True)


async def _walk(queue, trace, **kw):
    return await svc.run_chat(
        project=PROJECT, capability=queue.capability, messages=MSGS, model=None, max_tokens=64,
        temperature=0.2, response_format=None, workflow="t", queue=queue, trace=trace, **kw)


@pytest.mark.parametrize("kind,outcomes", [
    ("agent", ["timeout", "ok"]), ("request_type", ["timeout", "deadline"])])
async def test_the_last_step_is_not_cut_by_the_outer_deadline(monkeypatch, kind, outcomes):
    """The first step used up the time: the last one of an agent chain still gets all of its own."""
    _stub_attempts(monkeypatch, hanging=_pool("groq"))
    timeouts = {}
    real = svc._chat_call

    def spy(**kw):
        timeouts[kw["provider"]] = kw["timeout"]
        return real(**kw)

    monkeypatch.setattr(svc, "_chat_call", spy)
    queue = QueueVersion("agent.t", 1, "chat:fast", kind=kind, deadline_ms=30_000, steps=(
        QueueStep("groq", timeout_ms=300), QueueStep("gemini", timeout_ms=90_000)))
    trace: list[dict] = []
    await _walk(queue, trace, deadline_at=time.monotonic() + (0.4 if kind == "agent" else 0.3))
    assert [t["outcome"] for t in trace] == outcomes
    if kind == "agent":
        assert timeouts["gemini"] == pytest.approx(90, abs=1)       # above the 60 s general cap


async def test_an_agent_walk_stops_starting_steps_after_the_deadline(monkeypatch):
    _stub_attempts(monkeypatch, hanging=_pool("groq"))
    queue = QueueVersion("agent.t", 1, "chat:fast", kind="agent", deadline_ms=1000, steps=(
        QueueStep("groq", timeout_ms=300), QueueStep("gemini", timeout_ms=300)))
    trace: list[dict] = []
    assert await _walk(queue, trace, deadline_at=time.monotonic() + 0.1) is None
    assert [t["outcome"] for t in trace] == ["timeout", "deadline"]


async def test_the_slot_wait_leaves_the_steps_their_time(monkeypatch):
    """A full queue: the wait ends while every API step still fits, then says `queue_busy`."""
    waits = []

    async def busy(name, limit, holder, ttl_s):
        waits.append(ttl_s)
        return False

    monkeypatch.setattr(route_queues, "_try_take", busy)
    monkeypatch.setattr("aibroker.routing.queues.AGENT_SERVICE_MS", 300)
    queue = QueueVersion("agent.t", 1, "chat:fast", kind="agent", deadline_ms=1, max_concurrency=1,
                         steps=(QueueStep("groq", timeout_ms=60_000),))
    trace: list[dict] = []
    t0 = time.monotonic()
    assert await job_queue._walk_on_queue(queue, trace, project=PROJECT) is None
    assert time.monotonic() - t0 < 5
    assert trace[-1]["outcome"] == "queue_busy"
    assert waits[0] >= 120                                  # a lease outlives the walk it guards


# ─── the lane of a request ──────────────────────────────────────────────────


async def _submit(query, body=None, scopes=("llm:chat", "llm:vision")):
    key, _ = await _make_project(list(scopes))
    reply = TestClient(app).post(f"/v1/jobs?{query}", headers={"X-Project-Key": key},
                                 json={"messages": MSGS, "max_tokens": 64, **(body or {})})
    row = None
    if reply.status_code == 202:
        async with get_session() as s:
            row = await s.get(DeepJobRow, reply.json()["job_id"])
    return reply, row


async def test_queue_alone_runs_the_chain_and_says_how_long_to_wait():
    await _store("agent.t", [{"provider": "groq", "timeout_ms": 90_000},
                             {"provider": "gemini", "timeout_ms": 60_000}])
    reply, row = await _submit("queue=agent.t")
    assert reply.status_code == 202, reply.text
    assert row.capability == "chat:fast" and "no_paid" not in row.request
    assert reply.json()["wait_s"] == 150 + 30 + 90
    same, row = await _submit("queue=agent.t&capability=chat:fast")
    assert same.status_code == 202 and "no_paid" not in row.request
    plain, _ = await _submit("capability=chat:fast")
    assert plain.json()["wait_s"] is None


async def test_another_capability_runs_the_chain_without_paid_steps():
    """This request ended with 400 before: the chain decides now, and nothing billed may answer."""
    await _store("agent.t", [{"provider": "groq", "timeout_ms": 1000},
                             {"provider": "gemini", "tier": "paid", "timeout_ms": 1000}])
    reply, row = await _submit("queue=agent.t&capability=chat:smart")
    assert reply.status_code == 202, reply.text
    assert row.capability == "chat:fast" and row.request["no_paid"] is True
    paid, _ = await _submit("queue=agent.t&capability=chat:smart", {"key_tier": "paid"})
    assert paid.status_code == 400


async def test_a_paid_only_chain_still_refuses_another_capability():
    await _store("agent.t", [{"provider": "gemini", "tier": "paid", "timeout_ms": 1000}])
    reply, _ = await _submit("queue=agent.t&capability=chat:smart")
    assert reply.status_code == 400 and "serves chat:fast" in reply.json()["detail"]


async def test_the_no_paid_walk_never_calls_a_paid_step(monkeypatch):
    calls = []
    _stub_attempts(monkeypatch, hanging=set())
    real = svc.pick_and_reserve

    async def pick(provider, **kw):
        calls.append((provider, kw["require_tier"]))
        return None if provider == "groq" else await real(provider, **kw)

    monkeypatch.setattr(svc, "pick_and_reserve", pick)
    queue = QueueVersion("agent.t", 1, "chat:fast", kind="agent", deadline_ms=1000, steps=(
        QueueStep("groq", timeout_ms=300), QueueStep("gemini", tier="paid", timeout_ms=300)))
    trace: list[dict] = []
    assert await _walk(queue, trace, no_paid=True) is None
    assert calls == [("groq", "free")]
    assert [(t["provider"], t["outcome"]) for t in trace] == [("gemini", "skipped:tier"),
                                                             ("groq", "no_key")]


async def test_inline_media_runs_on_the_steps_that_read_it():
    chain = [{"provider": "codex-sub", "model": TERRA, "timeout_ms": 1000},
             {"provider": "groq", "timeout_ms": 1000}, {"provider": "gemini", "timeout_ms": 1000}]
    await _store("agent.t", chain)
    reply, row = await _submit("queue=agent.t", {"messages": PDF})
    assert reply.status_code == 202, reply.text
    assert row.capability == "vision" and row.request["no_paid"] is True
    queue, error = await job_queue._job_queue_version(row, row.request)
    assert error is None and queue.capability == "vision"
    assert [s.provider for s in queue.steps] == ["gemini"]
    refused, _ = await _submit("queue=agent.t", {"messages": PDF}, scopes=("llm:chat",))
    assert refused.status_code == 403                       # project access is still checked


async def test_media_without_a_model_that_reads_it_is_refused():
    await _store("agent.t", [{"provider": "groq", "timeout_ms": 1000}])
    reply, _ = await _submit("queue=agent.t", {"messages": PDF})
    assert reply.status_code == 400
    assert on_lane(SNIFFER, "chat:sales") is SNIFFER


@pytest.mark.parametrize("query,messages,no_paid", [
    ("queue=agent.t&capability=vision", IMAGE, True),        # 400 before: stays unpaid
    ("queue=agent.t&capability=vision", MSGS, True),
    ("queue=agent.t&capability=chat:smart", IMAGE, True),
    ("queue=agent.t&capability=chat:fast", IMAGE, True),     # 202 before, but groq answered first
    ("queue=agent.t", IMAGE, True)])
async def test_an_image_runs_only_on_the_steps_with_vision(query, messages, no_paid):
    await _store("agent.t", [{"provider": "groq", "model": BLIND, "timeout_ms": 1000},
                             {"provider": "gemini", "timeout_ms": 1000}])
    reply, row = await _submit(query, {"messages": messages})
    assert reply.status_code == 202, reply.text
    assert row.capability == "vision" and row.request.get("no_paid") is no_paid
    queue, error = await job_queue._job_queue_version(row, row.request)
    assert error is None and [s.provider for s in queue.steps] == ["gemini"]


@pytest.mark.parametrize("query,messages", [
    ("queue=agent.t&capability=vision", IMAGE), ("queue=agent.t&capability=vision", MSGS),
    ("queue=agent.t", IMAGE), ("queue=agent.t&capability=nonsense", MSGS),
    ("queue=agent.t&capability=nonsense", IMAGE)])
async def test_no_vision_step_or_an_unknown_capability_is_refused(query, messages):
    await _store("agent.t", [{"provider": "groq", "model": BLIND, "timeout_ms": 1000}])
    reply, _ = await _submit(query, {"messages": messages})
    assert reply.status_code == 400, reply.text


PAID_GEMINI = {"provider": "gemini", "tier": "paid", "timeout_ms": 50_000}
CODEX_STEP = {"provider": "codex-sub", "model": TERRA, "timeout_ms": 50_000}


@pytest.mark.parametrize("sub_sees", [False, True])
@pytest.mark.parametrize("before,accepted", [
    ([], False),                                             # the paid tail alone is left: 400
    ([{"provider": "gemini", "tier": "free", "timeout_ms": 50_000}], True),
    ([{"provider": "gemini", "timeout_ms": 50_000}], True)])
async def test_an_image_on_a_text_chain_never_reaches_a_paid_key(
        subscriptions, monkeypatch, before, accepted, sub_sees):  # noqa: F811
    """On master: "deadline elapsed" at 205 s, one pass and an error, a free key. No new paid call."""
    if sub_sees:
        real = subscription_model
        monkeypatch.setattr("aibroker.providers.subscriptions.subscription_model", lambda m, **kw: (
            replace(spec, capabilities=spec.capabilities | {"vision"}) if (spec := real(m, **kw)) else None))
    await _store("agent.t", [*before, CODEX_STEP, PAID_GEMINI], deadline_ms=200_000)
    reply, row = await _submit("queue=agent.t", {"messages": IMAGE})
    assert reply.status_code == (202 if accepted or sub_sees else 400), reply.text
    paid, _ = await _submit("queue=agent.t", {"messages": IMAGE, "key_tier": "paid"})
    assert paid.status_code == 400
    if row is None:
        return
    assert row.request["no_paid"] is True
    monkeypatch.setattr(get_settings(), "ROUTE_QUEUES_ENABLED", True)
    monkeypatch.setattr(subscription_primary, "hand_off", AsyncMock(return_value=False))
    monkeypatch.setattr(job_queue, "_requeue_or_fail", AsyncMock())
    calls = _tiers(monkeypatch, free_works=False)
    for age in (0, 205):                                      # the first pass and a late retry
        row = await _claimed(row.id)
        row.created_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=age)
        await job_queue._execute(row)
    assert {tier for _, tier in calls} <= {"free"} and bool(calls) is accepted


async def test_two_chains_do_not_share_the_answer_to_one_image(monkeypatch):
    _stub_attempts(monkeypatch, hanging=set())
    seen = []
    real = svc.call_llm

    async def call(**kw):
        seen.append(kw["model"])
        return await real(**kw)

    monkeypatch.setattr(svc, "call_llm", call)
    for name, model in (("agent.a", LITE), ("agent.b", "gemini/gemini-3.5-flash-lite")):
        chain = on_lane(QueueVersion(name, 1, "chat:fast", kind="agent", deadline_ms=1000,
                                     steps=(QueueStep("gemini", model, timeout_ms=1000),)), "vision")
        assert await svc.run_chat(project=PROJECT, capability="vision", messages=IMAGE, model=None, max_tokens=64,
                                  temperature=0.0, response_format=None, workflow="t", queue=chain, trace=[])
    assert len(set(seen)) == 2


async def test_a_waiting_image_job_is_not_sent_to_a_chain_that_lost_its_vision_step():
    await _store("agent.t", [{"provider": "groq", "model": BLIND, "timeout_ms": 1000}])
    row = DeepJobRow(id=1, capability="vision", request={"queue": "agent.t", "messages": IMAGE})
    queue, error = await job_queue._job_queue_version(row, row.request)
    assert not queue.steps and "no model for vision" in error
    route = job_queue._route_meta(queue, [])
    assert route["version"] == 1 and route["steps"] == [] and route["chosen"] is None
    assert route["skipped_steps"] == [{"provider": "groq", "model": BLIND, "timeout_ms": 1000,
                                       "reason": "media_capability"}]


def test_a_subscription_with_vision_reads_images_but_not_a_pdf(monkeypatch):
    spec = replace(subscription_model(TERRA), capabilities=frozenset({"chat:sales", "vision"}))
    monkeypatch.setattr("aibroker.providers.subscriptions.subscription_model",
                        lambda model, **_: spec if model == TERRA else None)
    assert [s.model for s in on_lane(SNIFFER, "vision").steps] == [TERRA, LITE]
    assert [s.model for s in on_lane(SNIFFER, "vision", inline_media=True).steps] == [LITE]


# ─── one time limit for the whole claim ─────────────────────────────────────


async def test_all_api_blocks_of_a_claim_share_one_wall(subscriptions, monkeypatch):  # noqa: F811
    """API 900 s, an unavailable subscription, API 900 s: the claim ends before it counts as stale."""
    real, spent, calls = time.monotonic, [], []
    monkeypatch.setattr(time, "monotonic", lambda: real() + sum(spent))
    chain = QueueVersion("agent.t", 1, "chat:smart", kind="agent", deadline_ms=1_860_000, steps=(
        QueueStep("groq", timeout_ms=900_000), QueueStep("codex-sub", TERRA, timeout_ms=60_000),
        QueueStep("gemini", tier="paid", timeout_ms=900_000)))
    row, project = await _job(991104)
    row.started_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=30)

    async def hang(**kw):
        calls.append(kw["model"])
        spent.append(kw["timeout"])
        raise TimeoutError

    _stub_attempts(monkeypatch, hanging=set())
    monkeypatch.setattr(svc, "call_llm", hang)
    monkeypatch.setattr(subscription_primary, "hand_off", AsyncMock(return_value=False))
    start = time.monotonic()
    await job_queue._walk_ordered(
        row, chain, {}, [], [], start + chain.run_deadline_ms / 1000, wall_at=job_queue._wall_at(row),
        project=project, capability="chat:smart", messages=MSGS, model=None, max_tokens=64,
        temperature=0.2, response_format=None, workflow="t", should_stop=AsyncMock(return_value=False))
    assert len(calls) == 2 and spent[0] > 890
    assert sum(spent) + 30 <= svc._CHAT_WALL_DEADLINE_S + 1 < job_queue._STALE_RUNNING_S


# ─── saving a chain ─────────────────────────────────────────────────────────


def _chain(expected, *steps, **over):
    body = _save_body(expected, steps=list(steps), **over)
    del body["capability"], body["deadline_ms"]
    return body


async def test_an_agent_chain_is_saved_from_models_and_timeouts_alone(console):  # noqa: F811
    path = f"{PATH}/agent.new"
    made = await console.post(f"{path}/save", json=_chain(
        None, {"provider": "codex-sub", "model": TERRA, "timeout_ms": 90_000},
        {"provider": "gemini", "model": LITE, "timeout_ms": 30_000}))
    assert made.status_code == 200, made.text
    version = made.json()["versions"][-1]
    assert version["capability"] == "chat:smart" and version["deadline_ms"] == 120_000
    assert version["run_deadline_ms"] == 150_000 and version["problems"] == []


async def test_a_saved_chain_keeps_its_lane_and_its_model_checks(console):  # noqa: F811
    path = f"{PATH}/agent.pictures"
    first = await console.post(f"{path}/save", json=_save_body(
        None, capability="vision", steps=[{"provider": "gemini", "timeout_ms": 8000}]))
    assert first.status_code == 200, first.text
    again = await console.post(f"{path}/save", json=_chain(1, {"provider": "gemini", "timeout_ms": 9000}))
    assert again.json()["versions"][-1]["capability"] == "vision"
    blind = await console.post(f"{path}/save", json=_chain(2, {"provider": "groq", "timeout_ms": 9000}))
    assert blind.status_code == 422
    assert any("no model for vision" in p for p in blind.json()["detail"]["problems"])


@pytest.mark.parametrize("stored,old,new,kept", [
    (300_000, 150_000, 150_000, 300_000),    # a deadline above the steps is not cut
    (65_000, 65_000, 50_000, 60_001),        # agent.triage keeps its retries
    (150_000, 150_000, 100_000, 100_000),    # a deadline equal to the steps follows them
    (300_000, 150_000, 400_000, 400_000),
    (50_000, 50_000, 40_000, 40_000)])       # it had no retries before either
async def test_a_save_does_not_take_away_the_deadline_or_the_retries(console, stored, old, new, kept):  # noqa: F811
    path = f"{PATH}/agent.t/save"
    first = await console.post(path, json=_save_body(
        None, capability="chat:smart", deadline_ms=stored, steps=[{"provider": "gemini", "timeout_ms": old}]))
    assert first.status_code == 200, first.text
    saved = await console.post(path, json=_chain(1, {"provider": "gemini", "timeout_ms": new}))
    assert saved.status_code == 200, saved.text
    version = saved.json()["versions"][-1]
    assert version["deadline_ms"] == kept and version["run_deadline_ms"] == max(kept, new + 30_000)


async def test_saving_agent_triage_from_the_console_keeps_its_retries(console, monkeypatch):  # noqa: F811
    """65 s is deliberate there: at 60 s and less an unanswered job ends with an error at once."""
    def steps(*seconds):
        return [{"provider": p, "timeout_ms": s * 1000} for p, s in zip(("gemini", "groq"), seconds, strict=True)]

    path = f"{PATH}/agent.triage/save"
    first = await console.post(path, json=_save_body(None, capability="chat:fast", deadline_ms=65_000,
                                                     json_required=True, steps=steps(40, 25)))
    assert first.status_code == 200, first.text
    saved = await console.post(path, json=_chain(1, *steps(30, 20), json_required=True))
    assert saved.status_code == 200, saved.text

    row, _ = await _job(991105, {
        "messages": MSGS, "model": None, "max_tokens": 64, "temperature": 0.2,
        "response_format": None, "workflow": "t", "queue": "agent.triage"}, "chat:fast")
    monkeypatch.setattr(get_settings(), "ROUTE_QUEUES_ENABLED", True)
    monkeypatch.setattr(job_queue, "run_chat", AsyncMock(return_value=None))
    requeue, finish = AsyncMock(), AsyncMock()
    monkeypatch.setattr(job_queue, "_requeue_or_fail", requeue)
    monkeypatch.setattr(job_queue, "_finish", finish)
    await job_queue._execute(row)
    requeue.assert_awaited_once()
    finish.assert_not_awaited()


async def test_only_an_agent_may_leave_them_out(console):  # noqa: F811
    body = _chain(None, {"provider": "gemini", "timeout_ms": 9000}, kind="request_type")
    reply = await console.post(f"{PATH}/plain/save", json=body)
    assert reply.status_code == 422
    assert reply.json()["detail"]["problems"] == ["capability is required", "deadline_ms is required"]


async def test_a_saved_row_is_read_and_never_rewritten(console):  # noqa: F811
    await _store("agent.old", [{"provider": "groq", "timeout_ms": 90_000}], deadline_ms=90_000)
    before = (await console.get(f"{PATH}/agent.old")).json()["versions"][0]
    assert before["deadline_ms"] == 90_000 and before["run_deadline_ms"] == 120_000
    queue = await route_queues.resolve("agent.old", fresh=True)
    assert queue.deadline_ms == 90_000 and queue.run_deadline_ms == 120_000
    assert (await console.get(f"{PATH}/agent.old")).json()["versions"] == [before]


async def test_subscription_to_reserve_gives_every_step_its_time(subscriptions, monkeypatch):  # noqa: F811
    """90 + 60 + 30: both subscriptions timed out, the free reserve starts and runs its full 30 s."""
    row, _ = await _job(991103, {
        "messages": MSGS, "model": None, "max_tokens": 64, "temperature": 0.2,
        "response_format": None, "workflow": "t", "queue": "agent.sniffer",
        "subscription_tried_models": [TERRA, HAIKU]}, "chat:sales")
    row.created_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=185)
    seen = {}

    async def walk(**kw):
        seen["left"], seen["steps"] = kw["deadline_at"] - time.monotonic(), kw["queue"].steps
        return svc.ChatOutcome(text="ok", provider="gemini", model=LITE, tokens_in=1, tokens_out=1,
                               cost_usd=0.0, latency_ms=1, key_label="k", request_id=1)

    monkeypatch.setattr(job_queue, "_job_queue_version", AsyncMock(return_value=(SNIFFER, None)))
    monkeypatch.setattr(job_queue, "run_chat", walk)
    await job_queue._execute(row)
    async with get_session() as s:
        assert (await s.get(DeepJobRow, row.id)).status == "done"
    assert seen["left"] > 0 and seen["steps"][-1].timeout_ms == 30_000


# ─── no new spending ────────────────────────────────────────────────────────


def _tiers(monkeypatch, *, free_works=True):
    """Keys of the asked tier for every provider; returns the (provider, tier) of each call."""
    calls = []
    _stub_attempts(monkeypatch, hanging=set())

    async def pick(provider, scope, require_tier=None, **_):
        tier = "paid" if require_tier == "paid" or provider == "deepseek" else "free"
        return SimpleNamespace(id=1, label="k", tier=tier, provider=provider, token_encrypted="x", account_id=None)

    async def attempt(a):
        calls.append((a.provider, a.key.tier))
        if a.key.tier == "free" and not free_works:
            return AttemptResult(flow=Flow.NEXT_KEY, error=RuntimeError("429"))
        return AttemptResult(flow=Flow.SUCCESS, payload="ok", meta={
            "model": a.model, "tokens_in": 1, "tokens_out": 1, "cost_usd": 0.0, "latency_ms": 1})

    monkeypatch.setattr(svc, "pick_and_reserve", pick)
    monkeypatch.setattr(svc, "run_attempt", attempt)
    return calls


MEMORY = QueueVersion("agent.memory", 2, "chat:smart", kind="agent", deadline_ms=200_000, steps=(
    QueueStep("codex-sub", TERRA, timeout_ms=50_000), QueueStep("claude-sub", HAIKU, timeout_ms=50_000),
    QueueStep("groq", timeout_ms=50_000), QueueStep("gemini", tier="paid", timeout_ms=50_000)))


@pytest.mark.parametrize("age,expected,status", [
    (150, [("groq", "free"), ("gemini", "paid")], "done"),   # it started before: the same now
    (205, [("groq", "free")], "error")])                     # "deadline elapsed" before: no paid call now
async def test_a_paid_tail_starts_only_within_the_stored_deadline(
        subscriptions, monkeypatch, age, expected, status):  # noqa: F811
    assert MEMORY.run_deadline_ms == 230_000                 # the sum plus 30 s does not help a paid step
    row, _ = await _job(991106, {
        "messages": MSGS, "model": None, "max_tokens": 64, "temperature": 0.2, "response_format": None,
        "workflow": "t", "queue": "agent.memory", "subscription_tried_models": [TERRA, HAIKU]})
    row.created_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=age)
    monkeypatch.setattr(job_queue, "_job_queue_version", AsyncMock(return_value=(MEMORY, None)))
    calls = _tiers(monkeypatch, free_works=False)
    await job_queue._execute(row)
    assert list(dict.fromkeys(calls)) == expected
    async with get_session() as s:
        assert (await s.get(DeepJobRow, row.id)).status == status    # and no retry with a fresh clock


@pytest.mark.parametrize("step", [
    QueueStep("gemini", tier="paid", timeout_ms=50_000), QueueStep("deepseek", timeout_ms=50_000)])
async def test_a_mixed_order_does_not_hide_the_paid_limit(subscriptions, monkeypatch, step):  # noqa: F811
    """API block, subscription, API block: the limit is the chain's, not that of the last block."""
    chain = replace(MEMORY, steps=(MEMORY.steps[2], MEMORY.steps[0], MEMORY.steps[1], step))
    req = {"messages": MSGS, "model": None, "max_tokens": 64, "temperature": 0.2, "response_format": None,
           "workflow": "t", "queue": "agent.memory", "_queue_next": 3, "_queue_version": 2}
    for n, (age, started) in enumerate(((150, True), (205, False))):
        row, _ = await _job(991107 + n, req)
        row.created_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=age)
        monkeypatch.setattr(job_queue, "_job_queue_version", AsyncMock(return_value=(chain, None)))
        calls = _tiers(monkeypatch)
        await job_queue._execute(row)
        assert bool(calls) is started


@pytest.mark.parametrize("tier,expected", [("paid", 20), ("free", 50)])
async def test_a_paid_call_is_cut_at_the_stored_deadline_and_a_free_one_is_not(monkeypatch, tier, expected):
    _tiers(monkeypatch)
    timeouts = []
    real = svc._chat_call
    monkeypatch.setattr(svc, "_chat_call", lambda **kw: timeouts.append(kw["timeout"]) or real(**kw))
    chain = replace(MEMORY, steps=(QueueStep("gemini", tier=tier, timeout_ms=50_000),))
    await _walk(chain, [], deadline_at=time.monotonic() + 50, paid_until=time.monotonic() + 20)
    assert timeouts == [pytest.approx(expected, abs=1)]


@pytest.mark.parametrize("tier,seconds,expected,first_s", [
    (None, 120, [("gemini", "free"), ("groq", "free")], 70),    # not the paid key of the same step
    ("paid", 120, [("gemini", "paid"), ("groq", "free")], 60),
    ("paid", 60, [("gemini", "paid"), ("groq", "free")], 60)])
async def test_a_long_step_makes_no_paid_call_after_the_general_timeout(
        monkeypatch, tier, seconds, expected, first_s):
    """The provider fails (503) at the 70th second. Before, every call was cut at 60 s and the walk
    went to the next step; a free call may now last longer, a paid one may not."""
    real, spent, calls, free_left = time.monotonic, [], [], ["gemini", "groq"]
    _stub_attempts(monkeypatch, hanging=set())
    monkeypatch.setattr(time, "monotonic", lambda: real() + sum(spent))

    async def pick(provider, scope, require_tier=None, **_):
        if require_tier != "paid" and provider in free_left:
            free_left.remove(provider)
            found = "free"
        elif require_tier != "free" and provider == "gemini":
            found = "paid"
        else:
            return None
        calls.append((provider, found))
        return SimpleNamespace(id=1, label="k", tier=found, provider=provider, token_encrypted="x", account_id=None)

    async def fail(**kw):
        spent.append(min(70, kw["timeout"]))
        raise TimeoutError if kw["timeout"] <= 70 else RuntimeError("503 unavailable")

    monkeypatch.setattr(svc, "pick_and_reserve", pick)
    monkeypatch.setattr(svc, "call_llm", fail)
    chain = QueueVersion("agent.t", 1, "chat:fast", kind="agent", deadline_ms=600_000, steps=(
        QueueStep("gemini", tier=tier, timeout_ms=seconds * 1000), QueueStep("groq", timeout_ms=50_000)))
    assert await _walk(chain, []) is None
    assert calls == expected and spent[0] == pytest.approx(first_s, abs=1)


async def test_after_the_stored_deadline_an_open_tier_step_uses_only_free_keys(monkeypatch):
    calls = _tiers(monkeypatch, free_works=False)
    chain = replace(MEMORY, steps=(QueueStep("gemini", timeout_ms=1000),))
    asked = []
    real = svc.pick_and_reserve

    async def pick(provider, scope, require_tier=None, **kw):
        asked.append(require_tier)
        return await real(provider, scope, require_tier, **kw)

    monkeypatch.setattr(svc, "pick_and_reserve", pick)
    await _walk(chain, [], deadline_at=time.monotonic() + 20, paid_until=time.monotonic() - 1)
    assert calls and set(asked) == {"free"}


# ─── the contract with a client ─────────────────────────────────────────────


async def _claimed(job_id):
    async with get_session() as s:
        row = await s.get(DeepJobRow, job_id)
        row.status, row.started_at = "running", datetime.now(UTC).replace(tzinfo=None)
    async with get_session() as s:
        return await s.get(DeepJobRow, job_id)


@pytest.mark.parametrize("own_budget", [True, False])
async def test_a_client_with_its_own_budget_leaves_and_a_patient_one_gets_the_last_answer(
        monkeypatch, own_budget):
    """The first model hangs. A client with a short budget cancels: no further model starts, and its
    repeat returns the same job. A client that waits `wait_s` gets the answer of the last model."""
    await _store("agent.t", [{"provider": "groq", "timeout_ms": 1500}, {"provider": "gemini", "timeout_ms": 1500}])
    key, _ = await _make_project(["llm:chat"])
    http = TestClient(app, headers={"X-Project-Key": key})

    def submit():
        return http.post("/v1/jobs?queue=agent.t", headers={"Idempotency-Key": "one"},
                         json={"messages": MSGS, "max_tokens": 64}).json()

    job = submit()
    assert job["wait_s"] == 35                               # 1.5 + 1.5 + 30 + the longest step, rounded up
    _stub_attempts(monkeypatch, hanging=_pool("groq"))
    called = []
    real = svc.call_llm

    async def call(**kw):
        called.append(kw["model"])
        return await real(**kw)

    monkeypatch.setattr(svc, "call_llm", call)
    t0 = time.monotonic()
    running = asyncio.create_task(job_queue._execute(await _claimed(job["job_id"])))
    while not called:
        await asyncio.sleep(0.01)
    if own_budget:
        assert http.get(f"/v1/jobs/{job['job_id']}").json()["status"] in ("pending", "running")
        assert http.post(f"/v1/jobs/{job['job_id']}/cancel").status_code == 200
    await running
    assert time.monotonic() - t0 < job["wait_s"]
    seen = http.get(f"/v1/jobs/{job['job_id']}").json()
    if own_budget:
        assert seen["status"] == "cancelled" and len(called) == 1
    else:
        assert seen["status"] == "done" and seen["text"] == "ok" and called[-1] in _pool("gemini")
    assert submit()["job_id"] == job["job_id"]               # a repeat never makes a second job


# ─── the early attempt of a waiting job (services/early_retry.py) ───────────


async def test_an_early_attempt_of_an_agent_chain_stays_on_free_keys():
    """The chain's own time and full step timeouts must not open its paid steps to the early walk."""
    chain = QueueVersion("agent.t", 1, "chat:smart", kind="agent", deadline_ms=180_000, steps=(
        QueueStep("codex-sub", TERRA, timeout_ms=90_000),
        QueueStep("deepseek", tier="paid", timeout_ms=60_000),
        QueueStep("gemini", timeout_ms=30_000), QueueStep("anthropic", timeout_ms=30_000)))
    await _recovered_gemini("chat:smart", "agent.t")
    early: list[tuple[str, str]] = []
    regular: list[tuple[str, str]] = []
    with patch.object(job_queue, "_requeue_or_fail", AsyncMock()), \
         patch.object(subscription_primary, "hand_off", AsyncMock(return_value=False)) as hand_off, \
         patch.object(get_settings(), "ROUTE_QUEUES_ENABLED", True), \
         patch.object(route_queues, "resolve", AsyncMock(return_value=chain)):
        row = await _early_row()
        with _record_calls(early):
            await job_queue._run_claimed(row)
        hand_off.assert_not_awaited()
        row.created_at = datetime.now(UTC).replace(tzinfo=None)
        with _record_calls(regular):
            await job_queue._run_claimed(row)
    assert early and set(early) == {("gemini", "free")}
    assert "paid" in {tier for _, tier in regular}
