"""An interactive job in backoff runs as soon as its key is free, without extra calls while keys cool."""
from __future__ import annotations

import asyncio
import os
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import Engine, event

from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import ApiKeyModelCooldownRow, ApiKeyRow, DeepJobRow, ProjectRow
from aibroker.routing.chains import chain_for, scope_for
from aibroker.routing.queues import QueueStep, QueueVersion
from aibroker.services import early_retry, job_queue, llm_service, route_queues
from aibroker.services.attempt import AttemptResult, Flow

ON_SQLITE = "sqlite" in os.environ.get("DATABASE_URL", "")
PID = 970001
PROVIDER = chain_for("chat:fast")[0]


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


@pytest.fixture(autouse=True)
def _clean_state():
    state = (early_retry._running, early_retry._tried, early_retry._cooling, early_retry._recovered)
    for part in state:
        part.clear()
    yield
    for part in state:
        part.clear()


async def _seed(*jobs: dict, cooldown: timedelta | None, tier: str = "free") -> None:
    async with get_session() as s:
        s.add(ProjectRow(id=PID, name="early", project_key_hash="h", project_key_prefix="pk_e",
                         allowed_scopes=["llm:chat"]))
        s.add(ApiKeyRow(id=PID, provider=PROVIDER, label="early", tier=tier, scopes=["llm:chat"],
                        token_encrypted="x", cooldown_until=_now() + cooldown if cooldown else None))
        await s.flush()
        for n, over in enumerate(jobs):
            # Failed 100 s ago for the 8th time: the regular schedule wakes it in 200 s.
            s.add(DeepJobRow(**{
                "id": PID + n, "project_id": PID, "capability": "chat:fast", "status": "pending",
                "priority": 0, "retry_count": 8, "created_at": _now() - timedelta(minutes=10 - n),
                "run_after": _now() + timedelta(seconds=200),
                "request": {"messages": [{"role": "user", "content": "hi"}], "model": None,
                            "max_tokens": 64, "temperature": 0.7, "response_format": None,
                            "workflow": "t"}, **over}))


async def _claim() -> int | None:
    row = await early_retry.claim(job_queue._backoff_s)
    return None if row is None else row.id - PID


async def _cool(until: datetime | None) -> None:
    async with get_session() as s:
        (await s.get(ApiKeyRow, PID)).cooldown_until = until


async def test_a_live_job_runs_when_its_key_came_back():
    await _seed({}, cooldown=timedelta(seconds=-30))
    assert await _claim() == 0
    async with get_session() as s:
        assert (await s.get(DeepJobRow, PID)).status == "running"


@pytest.mark.parametrize(("job", "cooldown", "tier"), [
    ({}, timedelta(minutes=5), "free"),                       # still cooling
    ({}, timedelta(seconds=-150), "free"),                    # was free at the last attempt already
    ({}, None, "free"),
    ({}, timedelta(seconds=-30), "paid"),
    ({"priority": 1}, timedelta(seconds=-30), "free"),
    ({"retry_count": 1}, timedelta(seconds=-30), "free"),
    ({"capability": "vision"}, timedelta(seconds=-30), "free"),
])
async def test_everything_else_keeps_its_backoff(job, cooldown, tier):
    await _seed(job, cooldown=cooldown, tier=tier)
    assert await _claim() is None


async def test_one_attempt_per_recovery_and_one_at_a_time():
    await _seed({}, {}, cooldown=timedelta(seconds=-30))
    assert await _claim() == 0
    assert await _claim() is None, "the first early attempt is still running"

    # It met a 429: the key cools again, so the second job is not sent after it.
    early_retry.finished(PID)
    await _cool(_now() + timedelta(minutes=2))
    assert [await _claim() for _ in range(5)] == [None] * 5

    # A success elsewhere clears the cooldown before its time: the next live job goes.
    await _cool(None)
    assert await _claim() == 1
    early_retry.finished(PID + 1)
    assert [await _claim() for _ in range(5)] == [None] * 5


async def test_a_failure_without_a_cooldown_is_not_repeated():
    await _seed({}, cooldown=timedelta(seconds=-30))
    assert await _claim() == 0
    early_retry.finished(PID)
    async with get_session() as s:
        row = await s.get(DeepJobRow, PID)
        row.status, row.started_at = "pending", None
    assert [await _claim() for _ in range(5)] == [None] * 5


async def test_a_recovered_model_wakes_the_job_too():
    await _seed({}, cooldown=None)
    async with get_session() as s:
        s.add(ApiKeyModelCooldownRow(api_key_id=PID, model="m", cooldown_until=_now() - timedelta(seconds=30)))
    assert await _claim() == 0


async def _early_row() -> DeepJobRow:
    row = await early_retry.claim(job_queue._backoff_s)
    assert row is not None
    return row


async def _recovered_gemini(capability: str, queue: str | None = None) -> None:
    await _seed({"capability": capability, "retry_count": 3, "run_after": _now() + timedelta(seconds=10)},
                cooldown=timedelta(seconds=-1))
    async with get_session() as s:
        key = await s.get(ApiKeyRow, PID)
        key.provider, key.scopes = "gemini", [scope_for(capability)]
        if queue:
            job = await s.get(DeepJobRow, PID)
            job.request = {**job.request, "queue": queue}


@contextmanager
def _record_calls(calls: list[tuple[str, str]]):
    """The real walk over fake keys: every provider has a working paid key and it is offered first,
    gemini has a free one too. (The selector's own SQL runs on Postgres only.)"""
    async def pick(provider, scope, require_tier=None, **_):
        tiers = ("paid", "free") if provider == "gemini" else ("paid",)
        tier = next((t for t in tiers if require_tier in (None, "any", t)), None)
        return tier and SimpleNamespace(id=PID, label="k", tier=tier, provider=provider)

    async def attempt(a):
        calls.append((a.provider, a.key.tier))
        return AttemptResult(flow=Flow.NEXT_KEY, error=RuntimeError("429"))

    async def first(pool, *_):
        return pool[0]

    with patch.multiple(llm_service, pick_and_reserve=pick, run_attempt=attempt, _rotate_model=first):
        yield


@pytest.mark.parametrize(("capability", "queue"), [
    ("chat:sales", None), ("chat:smart", None), ("chat:batch", None), ("chat:code", None),
    ("chat:edit", None), ("structured", None), ("chat:smart", "with-paid")])
async def test_an_early_attempt_never_calls_a_paid_key(capability, queue):
    """The regular attempt of the same job does reach a paid key; the early one must not."""
    steps = QueueVersion(name="with-paid", version=1, capability="chat:smart", deadline_ms=60_000,
                         steps=(QueueStep("deepseek", None, tier="paid"), QueueStep("gemini", None),
                                QueueStep("anthropic", None, tier="any")))
    await _recovered_gemini(capability, queue)
    early: list[tuple[str, str]] = []
    regular: list[tuple[str, str]] = []
    settings = get_settings()
    with patch.object(job_queue, "_requeue_or_fail", AsyncMock()), \
         patch.object(settings, "ROUTE_QUEUES_ENABLED", queue is not None), \
         patch.object(route_queues, "resolve", AsyncMock(return_value=steps)):
        row = await _early_row()
        with _record_calls(early):
            await job_queue._run_claimed(row)
        assert early_retry.due(PID) is None
        with _record_calls(regular):
            await job_queue._run_claimed(row)
    assert early and set(early) == {("gemini", "free")}
    assert "paid" in {tier for _, tier in regular}


async def test_a_job_without_free_providers_is_not_started_early():
    await _recovered_gemini("chat:sales")
    with patch.object(early_retry, "chain_for", lambda _: ["anthropic", "deepseek"]):
        assert await _claim() is None


@pytest.mark.parametrize("verdict", [
    None, llm_service.BUDGET_EXHAUSTED, llm_service.CONTENT_FAILED,
    llm_service.RequestRejected("gemini", "too long"), RuntimeError("boom")])
async def test_a_free_only_verdict_does_not_end_the_job(verdict):
    """Paid steps are still ahead in the regular schedule: only they may give up."""
    await _seed({}, cooldown=timedelta(seconds=-30))
    walk = AsyncMock(side_effect=verdict) if isinstance(verdict, Exception) else AsyncMock(return_value=verdict)
    with patch.object(job_queue, "run_chat", walk), \
         patch.object(job_queue, "_finish", AsyncMock()) as finish, \
         patch.object(job_queue, "_requeue_or_fail", AsyncMock()) as requeue:
        await job_queue._run_claimed(await _early_row())
    finish.assert_not_awaited()
    requeue.assert_awaited_once()


@pytest.mark.parametrize("dispatch", ["drain", "loop"])
async def test_a_failed_claim_does_not_strand_the_early_job(dispatch):
    await _seed({}, cooldown=timedelta(seconds=-30))
    ran = asyncio.Event()

    async def early(row):
        assert row.id == PID
        ran.set()

    nothing = AsyncMock(return_value=None)
    with patch.object(job_queue, "_claim_batch", AsyncMock(side_effect=RuntimeError("db"))), \
         patch.object(job_queue, "_execute_early", early), \
         patch.multiple(job_queue, _requeue_stale_running=nothing, _sweep_subscription_first=nothing,
                        _sweep_quota_failover=nothing, _sweep_disabled_agent_runs=nothing,
                        _dialect_name=AsyncMock(return_value="sqlite")):
        if dispatch == "drain":
            with pytest.raises(RuntimeError):
                await job_queue.drain_once()
        else:
            stop, inflight = asyncio.Event(), set()
            loop = asyncio.create_task(job_queue._dispatch(stop, inflight))
            await asyncio.wait_for(ran.wait(), timeout=5)
            stop.set()
            await asyncio.wait_for(loop, timeout=5)
            await asyncio.gather(*inflight)
    assert ran.is_set()
    assert early_retry.due(PID) is None


async def test_a_subscription_only_job_does_not_block_the_others():
    """No API key may serve it, so it is skipped; the next live job still runs early."""
    request = {"messages": [], "key_tier": "subscription"}
    await _seed({"request": request}, {}, cooldown=timedelta(seconds=-30))
    assert await _claim() == 1


async def test_a_restart_during_an_early_attempt_keeps_the_regular_schedule():
    await _seed({}, cooldown=timedelta(seconds=-30))
    async with get_session() as s:
        before = (await s.get(DeepJobRow, PID)).run_after
    started = asyncio.Event()

    async def walk(**_):
        started.set()
        await asyncio.Event().wait()

    with patch.object(job_queue, "run_chat", walk):
        task = asyncio.create_task(job_queue._execute_guarded(await _early_row()))
        await asyncio.wait_for(started.wait(), timeout=5)
        await job_queue._shutdown_inflight({task}, grace_s=0.01)
    async with get_session() as s:
        row = await s.get(DeepJobRow, PID)
    assert (row.status, row.retry_count, row.run_after) == ("pending", 8, before)
    assert early_retry.due(PID) is None


async def test_two_processes_do_not_run_one_job_twice():
    """The second API process has its own memory; the row is what keeps the job single."""
    await _seed({}, cooldown=timedelta(seconds=-30))
    assert await _claim() == 0
    early_retry._running.clear()
    early_retry._tried.clear()
    assert await _claim() is None


async def test_the_scan_does_not_read_prompts():
    await _seed({}, cooldown=timedelta(minutes=5))
    seen: list[str] = []

    def record(_conn, _cursor, statement, *_):
        seen.append(statement)

    event.listen(Engine, "before_cursor_execute", record)
    try:
        assert await _claim() is None
    finally:
        event.remove(Engine, "before_cursor_execute", record)
    jobs = [q.split("FROM")[0] for q in seen if "FROM deep_jobs" in q]
    assert jobs and all(" deep_jobs.request," not in q and "deep_jobs.result_text" not in q for q in jobs)
    assert not any("token_encrypted" in q for q in seen)


async def test_a_broken_early_check_does_not_stop_claiming():
    with patch.object(early_retry, "claim", AsyncMock(side_effect=RuntimeError("db"))):
        assert await job_queue._claim_early() == []


@pytest.mark.skipif(ON_SQLITE, reason="the requeue uses make_interval — Postgres only")
async def test_a_failed_early_attempt_leaves_the_regular_schedule():
    await _seed({}, cooldown=timedelta(seconds=-30))
    async with get_session() as s:
        before = (await s.get(DeepJobRow, PID)).run_after
    with patch.object(job_queue, "run_chat", AsyncMock(return_value=None)) as walk:
        assert await job_queue.drain_once() == 1
        assert await job_queue.drain_once() == 0
    walk.assert_awaited_once()
    async with get_session() as s:
        row = await s.get(DeepJobRow, PID)
    assert (row.status, row.retry_count, row.run_after) == ("pending", 8, before)
    assert early_retry.due(PID) is None


@pytest.mark.parametrize(("model", "claimed"), [("used", 0), ("other", None)])
async def test_a_route_queue_looks_only_at_its_own_models(model, claimed):
    """`agent.triage` and other queues: a model outside the steps recovering says nothing."""
    queue = QueueVersion(name="agent.triage", version=1, capability="chat:fast", deadline_ms=60_000,
                         steps=(QueueStep(PROVIDER, "used"), QueueStep("paid-only", "x", tier="paid")))
    await _seed({}, cooldown=None)
    async with get_session() as s:
        (await s.get(DeepJobRow, PID)).request = {"queue": queue.name, "messages": []}
        s.add(ApiKeyModelCooldownRow(api_key_id=PID, model=model, cooldown_until=_now() - timedelta(seconds=30)))
    settings = SimpleNamespace(ROUTE_QUEUES_ENABLED=True)
    with patch.object(early_retry, "get_settings", lambda: settings), \
         patch.object(early_retry.route_queues, "resolve", AsyncMock(return_value=queue)):
        assert await _claim() == claimed
        settings.ROUTE_QUEUES_ENABLED = False
        early_retry.finished(PID)
        assert await _claim() is None
