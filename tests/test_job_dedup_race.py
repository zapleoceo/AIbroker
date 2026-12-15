"""Simultaneous identical submits create ONE job: keyless by payload hash inside the dedup window,
keyed by (project, Idempotency-Key). The races need real concurrent PostgreSQL sessions; the
behaviour around them also runs on SQLite."""
from __future__ import annotations

import asyncio
import os
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from aibroker.agent import runs
from aibroker.agent.runs import RunConflict, create_run
from aibroker.db import get_session
from aibroker.db.models import DeepJobRow, ProjectRow
from aibroker.services import deep_jobs
from aibroker.services.deep_jobs import IdempotencyConflict, SubmitOutcome, submit_job_ex

ON_SQLITE = "sqlite" in os.environ.get("DATABASE_URL", "")
_RACE = 4


async def _project(cap: int | None = None) -> ProjectRow:
    async with get_session() as s:
        row = ProjectRow(name=f"race-{os.urandom(4).hex()}", project_key_hash=os.urandom(8).hex(),
                         project_key_prefix="pk_x", allowed_scopes=["llm:chat"],
                         total_request_cap=cap)
        s.add(row)
    return row


async def _submit(project: ProjectRow, content: str = "hi", **kwargs: Any) -> SubmitOutcome:
    args: dict[str, Any] = {
        "project": project, "capability": "chat:fast",
        "messages": [{"role": "user", "content": content}], "model": None, "max_tokens": 64,
        "temperature": 0.7, "response_format": None, "workflow": "t", "charge_request": True}
    return await submit_job_ex(**{**args, **kwargs})


async def _jobs(project: ProjectRow) -> list[int]:
    async with get_session() as s:
        return list((await s.execute(select(DeepJobRow.id).where(
            DeepJobRow.project_id == project.id))).scalars())


async def _spent(project: ProjectRow) -> int:
    async with get_session() as s:
        return (await s.get(ProjectRow, project.id)).total_requests_used


def _race(monkeypatch, name: str) -> None:
    """The first `_RACE` calls of the lookup all answer before anyone writes; a later miss stays
    open long enough for the others to miss too, unless look-then-insert makes them take turns."""
    real, all_looked, calls = getattr(deep_jobs, name), asyncio.Barrier(_RACE), []

    async def raced(*args):
        calls.append(1)
        first = len(calls) <= _RACE
        found = await real(*args)
        if first:
            await all_looked.wait()
        elif found is None:
            await asyncio.sleep(0.2)
        return found

    monkeypatch.setattr(deep_jobs, name, raced)


async def _at_once(*submits) -> list:
    return await asyncio.wait_for(asyncio.gather(*submits, return_exceptions=True), timeout=30)


# ─── PostgreSQL races ────────────────────────────────────────────────────────


@pytest.mark.skipif(ON_SQLITE, reason="needs real concurrent Postgres sessions")
@pytest.mark.parametrize("cap", [None, 1])
async def test_concurrent_keyless_submits_create_one_job(monkeypatch, cap):
    """With one unit of the request cap left, the losers join instead of being refused."""
    project = await _project(cap)
    _race(monkeypatch, "_select_inflight")
    outcomes = await _at_once(*(_submit(project) for _ in range(_RACE)))
    jobs = await _jobs(project)
    assert len(jobs) == 1
    assert outcomes == [(jobs[0], False)] * _RACE
    assert await _spent(project) == (1 if cap else 0)


@pytest.mark.skipif(ON_SQLITE, reason="needs real concurrent Postgres sessions")
async def test_concurrent_different_payloads_are_not_merged():
    project = await _project(_RACE)
    outcomes = await _at_once(*(_submit(project, f"q{i}") for i in range(_RACE)))
    assert sorted(o.job_id for o in outcomes) == sorted(await _jobs(project))
    assert len(set(outcomes)) == _RACE and await _spent(project) == _RACE


@pytest.mark.skipif(ON_SQLITE, reason="needs real concurrent Postgres sessions")
@pytest.mark.parametrize("media", [False, True])
async def test_concurrent_keyed_submits_create_one_job(monkeypatch, media):
    project = await _project(1)
    _race(monkeypatch, "replayed_job_id")
    kwargs: dict[str, Any] = {"idempotency_key": "k"}
    if media:
        kwargs |= {"capability": "video", "keyed_admission": True}
    outcomes = await _at_once(*(_submit(project, **kwargs) for _ in range(_RACE)))
    jobs = await _jobs(project)
    assert len(jobs) == 1
    assert sorted(outcomes) == [(jobs[0], False)] + [(jobs[0], True)] * (_RACE - 1)
    assert await _spent(project) == 1


@pytest.mark.skipif(ON_SQLITE, reason="needs real concurrent Postgres sessions")
async def test_concurrent_keyed_submits_with_other_payloads_conflict(monkeypatch):
    project = await _project(_RACE)
    _race(monkeypatch, "replayed_job_id")
    outcomes = await _at_once(*(_submit(project, f"q{i}", idempotency_key="k")
                                for i in range(_RACE)))
    jobs = await _jobs(project)
    assert len(jobs) == 1
    assert [o.job_id for o in outcomes if isinstance(o, SubmitOutcome)] == jobs
    refused = [o for o in outcomes if isinstance(o, IdempotencyConflict)]
    assert len(refused) == _RACE - 1 and {o.existing_job_id for o in refused} == set(jobs)
    assert await _spent(project) == 1


# ─── behaviour (SQLite and PostgreSQL) ───────────────────────────────────────


async def test_a_missed_first_look_still_joins_the_job_before_inserting(monkeypatch):
    """What the loser of a race does: the look inside the insert transaction finds the winner."""
    project = await _project(5)
    first = await _submit(project)
    monkeypatch.setattr(deep_jobs, "_find_inflight_duplicate", AsyncMock(return_value=None))
    notify = AsyncMock()
    monkeypatch.setattr(deep_jobs, "_notify_dispatcher", notify)
    assert await _submit(project) == (first.job_id, False)
    assert await _jobs(project) == [first.job_id]
    assert await _spent(project) == 1 and notify.await_count == 0


async def test_a_finished_job_or_another_payload_is_not_joined():
    project = await _project()
    first = (await _submit(project)).job_id
    assert (await _submit(project, "bye")).job_id != first
    async with get_session() as s:
        (await s.get(DeepJobRow, first)).status = "done"
    assert (await _submit(project)).job_id != first
    assert len(await _jobs(project)) == 3


async def test_a_run_key_lost_to_another_payload_is_a_conflict(monkeypatch):
    """/v1/agent/runs: the loser of a key race must not be handed the other request's run."""
    project = await _project()
    args: dict[str, Any] = {
        "project": project, "capability": "agent:codex", "task_id": "t", "account_id": "owner",
        "session_id": None, "idempotency_key": "k", "wall_timeout_s": 60, "idle_timeout_s": 30,
        "allowed_tools": []}
    run_id, _ = await create_run(prompt="a", **args)
    real, calls = runs._find_by_idempotency, []

    async def blind_first(*a):
        calls.append(1)
        return None if len(calls) == 1 else await real(*a)

    monkeypatch.setattr(runs, "_find_by_idempotency", blind_first)
    with pytest.raises(RunConflict):
        await create_run(prompt="b", **args)
    assert await _jobs(project) == [run_id]
