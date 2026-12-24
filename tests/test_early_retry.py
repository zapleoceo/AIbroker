"""An interactive job in backoff runs as soon as its key is free, without extra calls while keys cool."""
from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from aibroker.db import get_session
from aibroker.db.models import ApiKeyModelCooldownRow, ApiKeyRow, DeepJobRow, ProjectRow
from aibroker.routing.chains import chain_for
from aibroker.routing.queues import QueueStep, QueueVersion
from aibroker.services import early_retry, job_queue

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
    row = await early_retry.claim(job_queue._backoff_s, job_queue._MAX_RETRIES)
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


async def test_an_early_attempt_is_never_the_paid_one():
    await _seed({}, cooldown=timedelta(seconds=-30))
    row = await early_retry.claim(job_queue._backoff_s, job_queue._MAX_RETRIES)
    with patch.object(job_queue, "run_chat", AsyncMock(return_value=None)) as walk, \
         patch.object(job_queue, "_requeue_or_fail", AsyncMock()):
        await job_queue._execute(row)
    assert walk.await_args.kwargs["paid_only"] is False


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
