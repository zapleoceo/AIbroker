"""While a deploy waits, no executor run is claimed; other runs are, and an expired pause ends by itself."""
from __future__ import annotations

import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import insert, text, update

from aibroker.agent import worker
from aibroker.agent.constants import AGENT_SCOPE
from aibroker.agent.deploy_gate import LEASE, deploy_waiting
from aibroker.agent.lock import acquire_lease
from aibroker.agent.runs import create_run
from aibroker.auth import generate_project_key, hash_project_key
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AgentSessionLeaseRow, DeepJobRow, ProjectRow

CAP = "agent:codex"
_PID = [98000]


@pytest.fixture(autouse=True)
def _codex_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_SUBSCRIPTION_CODEX_ENABLED", True)
    monkeypatch.setattr(get_settings(), "AGENT_ACCOUNT_ID", "gate")


async def _queued(key: str | None) -> int:
    _PID[0] += 1
    plain = generate_project_key()
    async with get_session() as s:
        await s.execute(insert(ProjectRow).values(
            id=_PID[0], name=f"gate_{_PID[0]}", project_key_hash=hash_project_key(plain),
            project_key_prefix=plain[:12], allowed_scopes=[AGENT_SCOPE], is_active=True, notes=""))
    rid, _ = await create_run(
        project=SimpleNamespace(id=_PID[0]), capability=CAP, prompt="p", task_id="T", account_id="gate",
        session_id=None, idempotency_key=None, wall_timeout_s=30, idle_timeout_s=30, allowed_tools=[],
        executor_project_key=key)
    return rid


async def _status(rid: int) -> str:
    async with get_session() as s:
        return (await s.get(DeepJobRow, rid)).status


async def test_a_waiting_deploy_holds_back_executor_runs_only():
    chat, executor = await _queued(None), await _queued("gate-one")
    assert await acquire_lease(*LEASE, 0, 0.0001) is not None       # a deploy that died: its lease ran out
    assert not await deploy_waiting()
    assert await acquire_lease(*LEASE, 0, 60) is not None
    assert await worker.claim_agent_runs(CAP, 5) == [chat]
    assert await _status(executor) == "pending"
    async with get_session() as s:                                  # longer than AGENT_PENDING_MAX_S
        await s.execute(update(DeepJobRow).where(DeepJobRow.id.in_([chat, executor]))
                        .values(created_at=worker._now().replace(year=2000), started_at=None, status="pending"))
    assert await worker.fail_unclaimed_runs() == 0
    async with get_session() as s:
        await s.execute(update(AgentSessionLeaseRow)
                        .values(lease_until=worker._now().replace(year=2000)))
    assert set(await worker.claim_agent_runs(CAP, 5)) == {chat, executor}


async def test_an_executor_claim_racing_the_deploy_is_undone(monkeypatch):
    chat, executor = await _queued(None), await _queued("gate-two")
    answers = iter([False, True])

    async def waiting() -> bool:
        return next(answers)

    monkeypatch.setattr(worker, "deploy_waiting", waiting)
    assert await worker.claim_agent_runs(CAP, 5) == [chat]
    assert (await _status(chat), await _status(executor)) == ("running", "pending")


SCRIPT = (Path(__file__).resolve().parents[1] / "infra/aibroker-deploy.sh").read_text(encoding="utf-8")


def _sql(name: str) -> str:
    return re.search(rf'^{name}="(.*)"$', SCRIPT, re.M).group(1).replace("$PAUSE_S", "300")


def test_the_deploy_script_writes_this_lease():
    assert re.search(r"VALUES \('([^']*)', '([^']*)'", _sql("PAUSE_SQL")).groups() == LEASE
    assert f"DELETE FROM agent_session_leases WHERE account_id = '{LEASE[0]}'" in SCRIPT


@pytest.mark.skipif("sqlite" in os.environ.get("TEST_DATABASE_URL", "sqlite"), reason="Postgres SQL of the script")
async def test_the_sql_of_the_script_holds_executor_runs_on_postgres():
    chat, executor = await _queued(None), await _queued("gate-pg")

    async def run(sql: str):
        async with get_session() as s:
            return await s.execute(text(sql))

    assert set(await worker.claim_agent_runs(CAP, 5)) == {chat, executor}
    assert (await run(_sql("RUNS_SQL"))).scalar_one() == 1
    await worker._unclaim([chat, executor])
    for _ in range(2):                       # the second one renews
        await run(_sql("PAUSE_SQL"))
    assert await deploy_waiting()
    assert await worker.claim_agent_runs(CAP, 5) == [chat]
    assert (await run(_sql("RUNS_SQL"))).scalar_one() == 0

    # an executor run left by a dead worker, without a lease: the usual sweep ends it, pause or not
    async with get_session() as s:
        await s.execute(update(DeepJobRow).where(DeepJobRow.id == executor).values(
            status="running", started_at=worker._now().replace(year=2000)))
    assert (await run(_sql("RUNS_SQL"))).scalar_one() == 1
    assert await worker.fail_stale_agent_runs() == 1
    assert (await run(_sql("RUNS_SQL"))).scalar_one() == 0
