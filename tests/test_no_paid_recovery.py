"""A `no_paid` job never reaches a paid key after its subscription failed or its worker died."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text

from aibroker.agent.events import RunFailed, RunTimedOut
from aibroker.agent.runs import append_event
from aibroker.db import get_session
from aibroker.db.models import DeepJobRow
from aibroker.services import job_queue, subscription_primary
from tests.test_job_queue import ON_SQLITE, _enqueue, _make_project
from tests.test_subscription_primary import (  # noqa: F401 - primary_on is a fixture
    _REQ,
    _project,
    _running_job,
    primary_on,
)

FREE_ONLY = ("free", False, True)      # key_tier, paid_only, no_paid of the walk


def _recorder(seen: list[tuple]):
    async def fake_run_chat(**kw):
        seen.append((kw["key_tier"], kw["paid_only"], kw["no_paid"]))

    return fake_run_chat


@pytest.mark.parametrize("retry", [0, job_queue._MAX_RETRIES - 1])
@pytest.mark.parametrize("event", [
    RunFailed(error_class="quota_exhausted", message="limit reached"),
    RunTimedOut(limit="deadline"),
])
async def test_a_failed_subscription_leaves_only_free_keys(primary_on, event, retry):  # noqa: F811
    project = await _project(["llm:chat", "llm:agent"])
    row = await _running_job(990950)
    assert await subscription_primary.hand_off(row, project, {**_REQ, "no_paid": True})
    await append_event(990950, event)
    async with get_session() as s:
        job = await s.get(DeepJobRow, 990950)
    assert job.capability == "chat:smart" and job.request["no_paid"] is True
    assert job.request["subscription_tried"]["model"]

    job.retry_count = retry      # the last retry is where an ordinary job may escalate to paid
    seen: list[tuple] = []
    with patch.object(job_queue, "run_chat", _recorder(seen)), \
         patch.object(job_queue, "_requeue_or_fail", AsyncMock()):
        await job_queue._execute(job)
    assert seen == [FREE_ONLY]


@pytest.mark.skipif(ON_SQLITE, reason="make_interval / SKIP LOCKED: Postgres only")
async def test_a_reclaimed_job_leaves_only_free_keys():
    pid = await _make_project(["llm:chat"])
    jid = await _enqueue(pid)
    async with get_session() as s:
        row = await s.get(DeepJobRow, jid)
        row.request = {**row.request, "no_paid": True}
    async with get_session() as s:
        await s.execute(
            text("UPDATE deep_jobs SET status='running', "
                 "started_at = now() - make_interval(secs => :old) WHERE id = :id"),
            {"old": job_queue._STALE_RUNNING_S + 60, "id": jid})
    await job_queue._requeue_stale_running()
    async with get_session() as s:
        row = await s.get(DeepJobRow, jid)
        assert (row.status, row.retry_count, row.request["no_paid"]) == ("pending", 1, True)
        row.run_after = None
    seen: list[tuple] = []
    with patch.object(job_queue, "run_chat", _recorder(seen)):
        assert await job_queue.drain_once() == 1
    assert seen == [FREE_ONLY]
