"""Long-poll job delivery: GET /v1/jobs/{id}?wait and POST /v1/jobs/wait (services/job_wait)."""
from __future__ import annotations

import asyncio
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from aibroker.db import get_session
from aibroker.db.models import DeepJobFileRow, DeepJobRow
from aibroker.main import app
from aibroker.services import job_wait
from aibroker.services.deep_jobs import _finish, get_jobs
from tests.test_routes_proxy import _make_project

client = TestClient(app)
_MSGS = [{"role": "user", "content": "hi"}]


@pytest.fixture(autouse=True)
def _no_redis(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setattr(job_wait, "SWEEP_S", 0.05)


def _submit(plain: str, n: int = 1) -> list[int]:
    ids = []
    for i in range(n):
        r = client.post("/v1/jobs?capability=structured", headers={"X-Project-Key": plain},
                        json={"messages": _MSGS, "workflow": f"wait-{time.time_ns()}-{i}"})
        assert r.status_code == 202, r.text
        ids.append(r.json()["job_id"])
    return ids


async def _stop_job_wait() -> None:
    """Let the sweep leave by itself (nobody waits any more) before cancelling what is left.
    Cancelling it in the middle of an aiosqlite query leaves SQLAlchemy's connection close
    waiting forever, so the test's event loop never closes and the whole run hangs."""
    if job_wait._tasks:
        await asyncio.wait(job_wait._tasks, timeout=0.5)
    await job_wait.stop()


async def test_wait_any_returns_at_once_for_a_terminal_job():
    plain, pid = await _make_project(["llm:chat"])
    [job] = _submit(plain)
    await _finish(job, status="done", result_text="{}")
    t0 = time.monotonic()
    await job_wait.wait_any(pid, [job], 5)
    assert time.monotonic() - t0 < 1


async def test_finish_wakes_a_waiter_without_waiting_for_the_timeout():
    plain, pid = await _make_project(["llm:chat"])
    [job] = _submit(plain)
    monkey_sweep = job_wait.SWEEP_S
    job_wait.SWEEP_S = 60          # only the publish path may wake it
    try:
        waiter = asyncio.create_task(job_wait.wait_any(pid, [job], 10))
        await asyncio.sleep(0.2)
        t0 = time.monotonic()
        await _finish(job, status="error", error_message="x")
        await asyncio.wait_for(waiter, 2)
        assert time.monotonic() - t0 < 0.5
    finally:
        job_wait.SWEEP_S = monkey_sweep
        await _stop_job_wait()


async def test_sweep_catches_a_transition_that_did_not_publish():
    plain, pid = await _make_project(["llm:chat"])
    [job] = _submit(plain)
    waiter = asyncio.create_task(job_wait.wait_any(pid, [job], 10))
    await asyncio.sleep(0.1)
    async with get_session() as s:      # e.g. the stale-run reaper's raw UPDATE
        await s.execute(update(DeepJobRow).where(DeepJobRow.id == job).values(status="error"))
    await asyncio.wait_for(waiter, 2)
    await _stop_job_wait()


async def test_wait_any_times_out_and_cleans_up():
    plain, pid = await _make_project(["llm:chat"])
    [job] = _submit(plain)
    t0 = time.monotonic()
    await job_wait.wait_any(pid, [job], 0.3)
    assert 0.25 < time.monotonic() - t0 < 2
    assert job not in job_wait._waiters and pid not in job_wait._per_project
    await _stop_job_wait()


async def test_waiter_cap_per_project(monkeypatch):
    monkeypatch.setattr(job_wait, "MAX_WAITERS_PER_PROJECT", 1)
    plain, pid = await _make_project(["llm:chat"])
    [job] = _submit(plain)
    first = asyncio.create_task(job_wait.wait_any(pid, [job], 5))
    await asyncio.sleep(0.1)
    with pytest.raises(job_wait.TooManyWaiters):
        await job_wait.wait_any(pid, [job], 5)
    await _finish(job, status="done", result_text="{}")
    await asyncio.wait_for(first, 2)
    await _stop_job_wait()


async def test_get_wait_returns_pending_after_the_wait_and_done_at_once():
    plain, _ = await _make_project(["llm:chat"])
    h = {"X-Project-Key": plain}
    [job] = _submit(plain)
    t0 = time.monotonic()
    r = client.get(f"/v1/jobs/{job}?wait=0.3", headers=h)
    assert r.status_code == 200 and r.json()["status"] == "pending"
    assert time.monotonic() - t0 >= 0.25
    await _finish(job, status="done", result_text='{"a": 1}')
    t0 = time.monotonic()
    r = client.get(f"/v1/jobs/{job}?wait=20", headers=h)
    assert r.json()["status"] == "done" and r.json()["text"] == '{"a": 1}'
    assert time.monotonic() - t0 < 2


async def test_batch_wait_splits_done_pending_and_unknown():
    plain, _ = await _make_project(["llm:chat"])
    other, _ = await _make_project(["llm:chat"])
    a, b = _submit(plain, 2)
    [foreign] = _submit(other)
    await _finish(a, status="done", result_text="{}")
    r = client.post("/v1/jobs/wait", headers={"X-Project-Key": plain},
                    json={"ids": [a, str(b), foreign, "nope", 999999999, a], "wait": 5})
    assert r.status_code == 200, r.text
    body = r.json()
    assert [d["job_id"] for d in body["done"]] == [a]
    assert body["done"][0] == client.get(f"/v1/jobs/{a}", headers={"X-Project-Key": plain}).json()
    assert body["pending"] == [b]
    assert sorted(body["unknown"]) == sorted([str(foreign), "nope", "999999999"])


async def test_batch_wait_times_out_with_everything_pending():
    plain, _ = await _make_project(["llm:chat"])
    ids = _submit(plain, 2)
    t0 = time.monotonic()
    r = client.post("/v1/jobs/wait", headers={"X-Project-Key": plain},
                    json={"ids": ids, "wait": 0.3})
    assert r.json() == {"done": [], "pending": ids, "unknown": [], "deferred": []}
    assert time.monotonic() - t0 >= 0.25


async def test_batch_wait_limits():
    plain, _ = await _make_project(["llm:chat"])
    h = {"X-Project-Key": plain}
    assert client.post("/v1/jobs/wait", headers=h,
                       json={"ids": list(range(1, 102))}).status_code == 422
    assert client.post("/v1/jobs/wait", headers=h, json={"ids": []}).status_code == 422
    assert client.post("/v1/jobs/wait", headers=h,
                       json={"ids": [1], "wait": -1}).status_code == 422
    assert client.post("/v1/jobs/wait", json={"ids": [1]}).status_code in (401, 403)


async def test_too_many_waiters_is_a_429_with_retry_after(monkeypatch):
    plain, pid = await _make_project(["llm:chat"])
    monkeypatch.setattr(job_wait, "MAX_WAITERS_PER_PROJECT", 0)
    [job] = _submit(plain)
    r = client.get(f"/v1/jobs/{job}?wait=1", headers={"X-Project-Key": plain})
    assert r.status_code == 429 and r.headers["retry-after"] == str(job_wait.RETRY_AFTER_S)
    r = client.post("/v1/jobs/wait", headers={"X-Project-Key": plain},
                    json={"ids": [job], "wait": 1})
    assert r.status_code == 429


async def test_new_waiters_do_not_restart_the_shared_sweep():
    plain, pid = await _make_project(["llm:chat"])
    [job] = _submit(plain)
    waiters = [asyncio.create_task(job_wait.wait_any(pid, [job], 10))]
    await asyncio.sleep(0.02)
    sweeps = [t for t in job_wait._tasks if t.get_name() == "job-wait-sweep"]
    waiters.append(asyncio.create_task(job_wait.wait_any(pid, [job], 10)))
    await asyncio.sleep(0.02)
    assert [t for t in job_wait._tasks if t.get_name() == "job-wait-sweep"] == sweeps
    assert not sweeps[0].done() and not sweeps[0].cancelling()
    await _finish(job, status="done", result_text="{}")
    await asyncio.wait_for(asyncio.gather(*waiters), 2)
    await _stop_job_wait()


async def test_sweep_fires_while_new_waiters_keep_arriving(monkeypatch):
    monkeypatch.setattr(job_wait, "SWEEP_S", 0.2)
    plain, pid = await _make_project(["llm:chat"])
    job, busy = _submit(plain, 2)
    first = asyncio.create_task(job_wait.wait_any(pid, [job], 10))
    await asyncio.sleep(0.05)
    async with get_session() as s:      # no publish: only the sweep can see it
        await s.execute(update(DeepJobRow).where(DeepJobRow.id == job).values(status="error"))
    others = []
    for _ in range(30):                 # one new waiter every 50 ms, faster than SWEEP_S
        if first.done():
            break
        others.append(asyncio.create_task(job_wait.wait_any(pid, [busy], 10)))
        await asyncio.sleep(0.05)
    assert first.done()
    await _finish(busy, status="done", result_text="{}")
    await asyncio.wait_for(asyncio.gather(*others), 2)
    await _stop_job_wait()


async def _done(plain: str, *sizes: int) -> list[int]:
    ids = _submit(plain, len(sizes))
    for job, size in zip(ids, sizes, strict=True):
        await _finish(job, status="done", result_text="x" * size)
    return ids


def _wait(plain: str, ids: list[int]) -> dict:
    r = client.post("/v1/jobs/wait", headers={"X-Project-Key": plain},
                    json={"ids": ids, "wait": 0})
    assert r.status_code == 200, r.text
    return r.json()


async def test_batch_wait_defers_results_over_the_response_budget(monkeypatch):
    monkeypatch.setattr(job_wait, "MAX_RESPONSE_BYTES", 2500)
    plain, _ = await _make_project(["llm:chat"])
    a, b, c = await _done(plain, 1000, 1000, 1000)
    [waiting] = _submit(plain)
    body = _wait(plain, [a, b, c, waiting])
    assert [d["job_id"] for d in body["done"]] == [a, b]
    assert body["deferred"] == [c] and body["pending"] == [c, waiting]
    assert body["unknown"] == []
    body = _wait(plain, body["pending"])              # the documented client loop gets it next
    assert [d["job_id"] for d in body["done"]] == [c] and body["done"][0]["text"] == "x" * 1000
    assert body["deferred"] == [] and body["pending"] == [waiting]


async def test_batch_wait_always_delivers_one_result_even_over_budget(monkeypatch):
    monkeypatch.setattr(job_wait, "MAX_RESPONSE_BYTES", 100)
    plain, _ = await _make_project(["llm:chat"])
    a, b = await _done(plain, 5000, 5000)
    body = _wait(plain, [a, b])
    assert [d["job_id"] for d in body["done"]] == [a] and body["done"][0]["text"] == "x" * 5000
    assert body["deferred"] == [b]
    one = client.get(f"/v1/jobs/{b}", headers={"X-Project-Key": plain}).json()
    assert one["status"] == "done" and one["text"] == "x" * 5000


async def test_batch_wait_gives_the_budget_to_the_oldest_finished_job(monkeypatch):
    """Newer completions listed first must not starve an older big result."""
    monkeypatch.setattr(job_wait, "MAX_RESPONSE_BYTES", 1500)
    plain, _ = await _make_project(["llm:chat"])
    older, newer = await _done(plain, 1000, 1000)
    body = _wait(plain, [newer, older])
    assert [d["job_id"] for d in body["done"]] == [older] and body["deferred"] == [newer]


@pytest.mark.parametrize("where", ["meta", "table"])
async def test_batch_wait_budget_counts_file_bytes(monkeypatch, where):
    monkeypatch.setattr(job_wait, "MAX_RESPONSE_BYTES", 3000)
    plain, _ = await _make_project(["llm:chat"])
    a, b = _submit(plain, 2)
    for job in (a, b):
        files = [{"path": "f.png", "content_b64": "A" * 4000 if where == "meta" else None}]
        await _finish(job, status="done", result_text="ok", result_meta={"files": files})
        if where == "table":
            async with get_session() as s:
                s.add(DeepJobFileRow(job_id=job, idx=0, sha256="0" * 64, mime="image/png",
                                     size=3000, data=b"x" * 3000))
    body = _wait(plain, [a, b])
    assert [d["job_id"] for d in body["done"]] == [a] and body["deferred"] == [b]


async def test_get_jobs_can_leave_the_stored_result_unloaded():
    plain, pid = await _make_project(["llm:chat"])
    [job] = await _done(plain, 100)
    row = (await get_jobs([job], pid, results=False))[job]
    assert (row.status, row.result_text, row.result_meta) == ("done", None, None)
    assert (await get_jobs([job], pid))[job].result_text == "x" * 100


async def test_the_status_query_stays_under_the_drivers_parameter_limit(monkeypatch):
    """asyncpg refuses more than 32767 bind parameters; one sweep may watch more ids."""
    seen: list[int] = []

    class _Rows:
        def __init__(self, ids):
            self.ids = ids

        def all(self):
            return self.ids

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def scalars(self, statement):
            params = statement.compile().params
            ids = next(v for v in params.values() if len(v) > len(job_wait.TERMINAL_STATUSES))
            seen.append(len(ids) + len(job_wait.TERMINAL_STATUSES))
            return _Rows([ids[0], ids[-1]])

    monkeypatch.setattr(job_wait, "get_session", _Session)
    ids = list(range(1, 45_001))
    found = await job_wait.terminal_ids(ids)
    assert len(seen) > 1 and max(seen) <= 32767
    assert {1, 45_000} <= found
