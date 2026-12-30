"""Quota failover between subscription providers (agent/failover.py): whoever has quota takes
the queued job; exactly one executor; pinned runs never move."""
from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from aibroker.agent import failover, worker
from aibroker.agent.project_access import refresh_access
from aibroker.config import Settings, get_settings
from aibroker.db import get_session
from aibroker.db.models import (
    AgentLoginStatusRow,
    AgentRunEventRow,
    AgentRunRow,
    DeepJobRow,
    ProjectRow,
)

PID = 991201
CODEX = "codex-sub/gpt-6.1-sol"
HAIKU = "claude-sub/claude-haiku-5-5"


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


@pytest.fixture
async def setup(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "AGENT_QUOTA_FAILOVER", json.dumps(
        {str(PID): {"codex-sub": HAIKU, "claude-sub": CODEX}}))
    monkeypatch.setattr(s, "AGENT_SUBSCRIPTION_MODELS", json.dumps(
        {"claude-sub": ["claude-haiku-5-5"], "codex-sub": ["gpt-6.1-sol"]}))
    monkeypatch.setattr(s, "AGENT_SUBSCRIPTION_CODEX_ENABLED", True)
    for flag in ("AGENT_PAID_CONTINUATION_VERIFIED_OFF", "AGENT_CLAUDE2_PAID_CONTINUATION_VERIFIED_OFF",
                 "AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF"):
        monkeypatch.setattr(s, flag, True)
    monkeypatch.setattr(s, "AGENT_LOGIN_ENABLED", True)
    monkeypatch.setattr(failover, "wake_worker", AsyncMock())
    monkeypatch.setattr(failover, "audit", AsyncMock())
    now = _now()
    async with get_session() as ses:
        ses.add(ProjectRow(id=PID, name=f"qf-{PID}", project_key_hash="h", project_key_prefix="pk_q",
                           allowed_scopes=["llm:chat", "llm:agent"], agent_enabled=True,
                           agent_models=["@accounts-v1"],
                           agent_accounts=["claude-sub/owner", "claude-sub/claude-2",
                                           "codex-sub/owner"]))
        for provider, account in (("claude-sub", "owner"), ("claude-sub", "claude-2"),
                                  ("codex-sub", "owner")):
            ses.add(AgentLoginStatusRow(provider=provider, account_id=account, logged_in=True,
                                        checked_at=now, changed_at=now - timedelta(days=1)))
    await refresh_access()


async def _job(job_id: int, capability: str = "agent:codex", account: str = "owner",
               *, model: str = CODEX, quota_wait: bool = True, client: dict | None = None,
               extra_events: tuple[str, ...] = ()) -> None:
    """A /v1/jobs subscription run; `quota_wait` = its account hit the limit and parked it."""
    now = _now()
    cli = model.split("/", 1)[1]
    client_job = {"capability": "chat:smart", "provider": model.split("/")[0], "model": model,
                  "response_format": None, "tools": [], "tool_choice": None,
                  "terminal_tools": [], **(client or {})}
    async with get_session() as s:
        s.add(DeepJobRow(id=job_id, project_id=PID, capability=capability, status="pending",
                         request={"prompt": "p", "task_id": "jobs", "account_id": account,
                                  "session_id": None, "model": cli, "deadline_s": 21600,
                                  "attachments": [], "run_mode": "autonomous",
                                  "client_job": client_job},
                         result_meta={"model_observations": [
                             {"model": cli, "kind": "thread_config", "source": "x"}]},
                         run_after=now + timedelta(minutes=30) if quota_wait else None))
        await s.flush()                 # parent -> child: deep_jobs, agent_runs, then events
        events = (["run.started", "billing.attested", "session.assigned", "run.waiting_quota"]
                  if quota_wait else []) + list(extra_events)
        s.add(AgentRunRow(run_id=job_id, project_id=PID, capability=capability, task_id="jobs",
                          account_id=account, model=cli, session_id="thread-1" if quota_wait else None,
                          resume_session_id="thread-1" if quota_wait else None,
                          quota_waits=1 if quota_wait else 0, last_seq=len(events)))
        await s.flush()
        for seq, kind in enumerate(events, 1):
            payload = ({"not_before": (now + timedelta(minutes=30)).isoformat(), "attempt": 1,
                        "reset_reported": False, "reason": "usage limit"}
                       if kind == "run.waiting_quota" else {})
            s.add(AgentRunEventRow(run_id=job_id, seq=seq, ts=now, type=kind, payload=payload))


async def _other_run(rid: int, account: str, event: str, ts: datetime,
                     payload: dict | None = None, capability: str = "agent:claude") -> None:
    """A finished run of another job on `account` that left one `event` (parent rows first)."""
    async with get_session() as s:
        s.add(DeepJobRow(id=rid, project_id=PID, capability=capability, status="done",
                         request={}))
        await s.flush()
        s.add(AgentRunRow(run_id=rid, project_id=PID, capability=capability, task_id="jobs",
                          account_id=account, last_seq=1,
                          outcome="completed" if event == "run.completed" else None))
        await s.flush()
        s.add(AgentRunEventRow(run_id=rid, seq=1, ts=ts, type=event, payload=payload or {}))


def _waiting(hours: float) -> dict:
    return {"not_before": (_now() + timedelta(hours=hours)).isoformat(), "attempt": 1}


async def _rows(job_id: int) -> tuple[DeepJobRow, AgentRunRow]:
    async with get_session() as s:
        return await s.get(DeepJobRow, job_id), await s.get(AgentRunRow, job_id)


async def test_codex_out_of_quota_moves_to_a_free_claude_account(setup):
    await _job(1)
    assert await failover.failover_waiting_runs() == 1
    job, run = await _rows(1)
    assert job.capability == "agent:claude" and job.status == "pending"
    assert run.capability == "agent:claude" and run.model == "claude-haiku-5-5"
    assert run.account_id in ("owner", "claude-2")
    assert (run.session_id, run.resume_session_id, run.quota_waits) == (None, None, 0)
    assert job.run_after <= _now()
    assert "model_observations" not in (job.result_meta or {})     # no codex evidence left
    rec = job.request["failover"]
    assert (rec["from_provider"], rec["to_model"], rec["reason"]) == ("codex-sub", HAIKU,
                                                                      "quota_wait")
    assert rec["original_model"] == CODEX and len(rec["hops"]) == 1
    assert job.request["client_job"]["model"] == HAIKU
    async with get_session() as s:
        last = (await s.execute(select(AgentRunEventRow).where(AgentRunEventRow.run_id == 1)
                                .order_by(AgentRunEventRow.seq.desc()))).scalars().first()
    assert last.type == "run.failover" and last.seq == run.last_seq
    failover.wake_worker.assert_awaited_once_with("agent:claude", 1)


@pytest.mark.parametrize("configured", [Settings.model_fields["AGENT_QUOTA_FAILOVER"].default, "default"])
async def test_codex_out_of_quota_moves_to_claude_without_any_setting(setup, monkeypatch, configured):
    """What a server without AGENT_QUOTA_FAILOVER in its .env does ("default" is what Compose passes)."""
    s = get_settings()
    monkeypatch.setattr(s, "AGENT_QUOTA_FAILOVER", configured)
    for name in ("AGENT_SUBSCRIPTION_MODELS", "AGENT_SUBSCRIPTION_VERIFIED_MODELS"):
        monkeypatch.setattr(s, name, "default")
    await _job(1)
    assert await failover.failover_waiting_runs() == 1
    job, run = await _rows(1)
    assert (job.capability, job.status, run.model) == ("agent:claude", "pending", "claude-sonnet-5-5")
    monkeypatch.setattr(s, "AGENT_ACCOUNT_ID", run.account_id)
    assert await worker.claim_agent_runs("agent:codex", 1) == []
    assert await worker.claim_agent_runs("agent:claude", 1) == [1]      # Claude serves it at once


async def test_a_claude_login_without_the_billing_confirmation_is_no_target(setup, monkeypatch):
    """Its worker would end the run; it keeps waiting for Codex instead."""
    monkeypatch.setattr(get_settings(), "AGENT_PAID_CONTINUATION_VERIFIED_OFF", False)
    await _job(1)
    assert await failover.failover_waiting_runs() == 1
    assert (await _rows(1))[1].account_id == "claude-2"
    monkeypatch.setattr(get_settings(), "AGENT_CLAUDE2_PAID_CONTINUATION_VERIFIED_OFF", False)
    await _job(2)
    assert await failover.failover_waiting_runs() == 0
    assert (await _rows(2))[0].capability == "agent:codex"


async def test_claude_out_of_quota_moves_to_codex(setup):
    await _job(2, "agent:claude", "owner", model=HAIKU)
    # the other Claude login is out of quota too
    await _other_run(3, "claude-2", "run.waiting_quota", _now(), _waiting(2))
    assert await failover.failover_waiting_runs() == 1
    job, run = await _rows(2)
    assert (job.capability, run.account_id, run.model) == ("agent:codex", "owner", "gpt-6.1-sol")
    assert job.request["failover"]["from_provider"] == "claude-sub"


async def test_no_failover_while_the_primary_has_quota(setup):
    await _job(4, quota_wait=False)
    assert await failover.failover_waiting_runs() == 0
    assert (await _rows(4))[0].capability == "agent:codex"


async def test_no_failover_when_the_other_side_has_no_quota_either(setup):
    await _job(5)
    for rid, account in ((6, "owner"), (7, "claude-2")):
        await _other_run(rid, account, "run.waiting_quota", _now(), _waiting(1))
    assert await failover.failover_waiting_runs() == 0
    assert (await _rows(5))[0].capability == "agent:codex"


@pytest.mark.parametrize("client", [{"strict_provider": True}, {"subscription_first": True}])
async def test_pinned_runs_never_move(setup, client):
    await _job(8, client=client)
    assert await failover.failover_waiting_runs() == 0
    assert (await _rows(8))[0].capability == "agent:codex"


async def test_agent_api_runs_never_move(setup):
    await _job(9)
    async with get_session() as s:
        job = await s.get(DeepJobRow, 9)
        job.request = {**job.request, "client_job": None}
    assert await failover.failover_waiting_runs() == 0


async def test_a_run_that_did_work_never_moves(setup):
    await _job(10, extra_events=("message.delta",))
    assert await failover.failover_waiting_runs() == 0
    assert (await _rows(10))[0].capability == "agent:codex"


async def test_off_without_setting(setup, monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_QUOTA_FAILOVER", "{}")
    await _job(11)
    assert await failover.failover_waiting_runs() == 0


async def test_missing_catalog_target_or_disabled_client_tools_block_the_move(setup, monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_SUBSCRIPTION_CLAUDE_TOOLS_ENABLED", False)
    await _job(12, client={"tools": [{"type": "function", "function": {"name": "f"}}]})
    assert await failover.failover_waiting_runs() == 0      # tools not accepted on Haiku
    monkeypatch.setattr(get_settings(), "AGENT_SUBSCRIPTION_MODELS",
                        json.dumps({"claude-sub": [], "codex-sub": ["gpt-6.1-sol"]}))
    await _job(13)
    assert await failover.failover_waiting_runs() == 0


async def test_two_sweeps_race_one_move(setup):
    await _job(14)
    results = await asyncio.gather(failover.failover_waiting_runs(),
                                   failover.failover_waiting_runs())
    assert sum(results) == 1
    job, run = await _rows(14)
    assert job.capability == "agent:claude" and len(job.request["failover"]["hops"]) == 1
    async with get_session() as s:
        moves = (await s.execute(select(AgentRunEventRow).where(
            AgentRunEventRow.run_id == 14, AgentRunEventRow.type == "run.failover"))).all()
    assert len(moves) == 1


async def test_claim_and_move_race_exactly_one_executor(setup, monkeypatch):
    """A codex worker claiming the run and the failover racing: one of them wins, never both.
    On SQLite (one connection) the two calls run one after the other, so this pins the outcome
    rules only; the real concurrent race is the test_postgres_* tests (CI, AIBROKER_TEST_PG_URL)."""
    await _job(15)
    async with get_session() as s:                 # retry time reached: the codex lane may claim
        (await s.get(DeepJobRow, 15)).run_after = _now() - timedelta(seconds=1)
    monkeypatch.setattr(get_settings(), "AGENT_ACCOUNT_ID", "")
    claimed, moved = await asyncio.gather(worker.claim_agent_runs("agent:codex", 1),
                                          failover.failover_waiting_runs())
    job, run = await _rows(15)
    assert (claimed == [15]) != (moved == 1)
    if claimed:
        assert (job.capability, job.status) == ("agent:codex", "running")
    else:
        assert (job.capability, job.status) == ("agent:claude", "pending")
        assert await worker.claim_agent_runs("agent:codex", 1) == []


async def test_a_moved_run_is_claimed_only_by_the_target_account(setup, monkeypatch):
    await _job(16)
    assert await failover.failover_waiting_runs() == 1
    _, run = await _rows(16)
    other = "claude-2" if run.account_id == "owner" else "owner"
    monkeypatch.setattr(get_settings(), "AGENT_ACCOUNT_ID", other)
    assert await worker.claim_agent_runs("agent:claude", 1) == []
    monkeypatch.setattr(get_settings(), "AGENT_ACCOUNT_ID", run.account_id)
    assert await worker.claim_agent_runs("agent:claude", 1) == [16]
    assert await worker.claim_agent_runs("agent:codex", 1) == []


def test_target_model_rules(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "AGENT_QUOTA_FAILOVER", json.dumps(
        {"*": {"codex-sub": HAIKU}, "7": {"claude-sub": CODEX}}))
    assert failover.target_model(1, "codex-sub") == HAIKU
    assert failover.target_model(7, "codex-sub") is None        # own entry replaces "*"
    assert failover.target_model(7, "claude-sub") == CODEX
    monkeypatch.setattr(s, "AGENT_QUOTA_FAILOVER", json.dumps({"*": {"codex-sub": CODEX}}))
    assert failover.target_model(1, "codex-sub") is None        # same provider: no move
    monkeypatch.setattr(s, "AGENT_QUOTA_FAILOVER", "not json")
    assert failover.target_model(1, "codex-sub") is None


def test_poll_shows_the_failover_and_keeps_the_requested_pin():
    from types import SimpleNamespace

    from aibroker.routes.proxy import _job_response
    request = {"account_id": "claude-2", "model": "claude-haiku-5-5",
               "client_job": {"provider": "claude-sub", "model": HAIKU},
               "failover": {"from_provider": "codex-sub", "to_model": HAIKU,
                            "reason": "quota_wait", "original_model": CODEX, "hops": [{}]}}
    row = SimpleNamespace(id=1, status="pending", request=request, result_meta={},
                          created_at=_now(), started_at=None, completed_at=None, run_after=None,
                          trace_id=None, labels=None, priority=1, error_message=None,
                          cancel_requested=False)
    out = _job_response(row)
    assert out.requested_model == CODEX
    assert out.evidence.failover["reason"] == "quota_wait"
    assert out.evidence.model_requested == HAIKU and out.account_id == "claude-2"


def _race(monkeypatch, mutate):
    """Run `mutate` right after the sweep checked "did no work", i.e. between its read and the
    move (a worker claiming the run, working and parking it again)."""
    original = failover._did_work_now

    async def racing(run_id):
        result = await original(run_id)
        await mutate(run_id)
        return result
    monkeypatch.setattr(failover, "_did_work_now", racing)
    return original


async def _claim_work_park(run_id: int, *, output: bool) -> None:
    """pending -> running -> pending on the SAME capability; `output`: the attempt wrote text."""
    async with get_session() as s:
        job = await s.get(DeepJobRow, run_id)
        job.status, job.started_at = "running", _now()
    async with get_session() as s:
        job = await s.get(DeepJobRow, run_id)
        run = await s.get(AgentRunRow, run_id)
        if output:
            run.last_seq += 1
            s.add(AgentRunEventRow(run_id=run_id, seq=run.last_seq, ts=_now(),
                                   type="message.delta", payload={"text": "half an answer"}))
        else:
            job.retry_count += 1          # requeued before the CLI started (session busy)
        job.status, job.started_at = "pending", None
        job.run_after = _now() + timedelta(minutes=30)


async def test_race_claim_with_output_then_back_to_pending_never_moves(setup, monkeypatch):
    await _job(20)

    async def mutate(run_id):
        await _claim_work_park(run_id, output=True)
    original = _race(monkeypatch, mutate)
    assert await failover.failover_waiting_runs() == 0
    monkeypatch.setattr(failover, "_did_work_now", original)
    assert await failover.failover_waiting_runs() == 0          # the work is seen now
    job, run = await _rows(20)
    assert (job.capability, run.account_id, run.model) == ("agent:codex", "owner", "gpt-6.1-sol")
    assert "failover" not in job.request


async def test_race_claim_without_output_moves_only_on_a_fresh_read(setup, monkeypatch):
    await _job(21)

    async def mutate(run_id):
        await _claim_work_park(run_id, output=False)
    original = _race(monkeypatch, mutate)
    assert await failover.failover_waiting_runs() == 0          # stale version: aborted
    assert (await _rows(21))[0].capability == "agent:codex"
    monkeypatch.setattr(failover, "_did_work_now", original)
    assert await failover.failover_waiting_runs() == 1          # fresh read, same state: moves
    job, _ = await _rows(21)
    assert job.capability == "agent:claude" and job.retry_count == 1


async def test_race_cancel_after_the_read_aborts_the_move(setup, monkeypatch):
    await _job(22)

    async def mutate(run_id):
        async with get_session() as s:
            (await s.get(AgentRunRow, run_id)).cancel_requested = True
    _race(monkeypatch, mutate)
    assert await failover.failover_waiting_runs() == 0
    assert (await _rows(22))[0].capability == "agent:codex"


async def test_login_probes_off_needs_a_proven_target_pool(setup, monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_LOGIN_ENABLED", False)
    await _job(23)
    assert await failover.failover_waiting_runs() == 0          # nothing proves Claude can serve
    await _other_run(24, "claude-2", "run.completed", _now() - timedelta(hours=1))
    assert await failover.failover_waiting_runs() == 1
    assert (await _rows(23))[1].account_id == "claude-2"


# ---- real Postgres: row locks, two connections (the test engine opens one per session) ----

ON_SQLITE = "sqlite" in os.environ.get("DATABASE_URL", "")


@pytest.mark.skipif(ON_SQLITE, reason="needs real Postgres row locks")
async def test_postgres_a_claim_holding_the_row_wins_and_the_move_backs_off(setup):
    """A worker transaction has locked and claimed the row but not committed yet: the failover
    (another connection) must skip it, never wait and overwrite it afterwards."""
    from sqlalchemy.ext.asyncio import AsyncSession

    import aibroker.db.engine as engine_mod
    await _job(30)
    async with get_session() as s:
        (await s.get(DeepJobRow, 30)).run_after = _now() - timedelta(seconds=1)
    maker = engine_mod._sessionmaker
    assert maker is not None
    claim: AsyncSession = maker()
    try:
        locked = (await claim.execute(select(DeepJobRow).where(DeepJobRow.id == 30)
                                      .with_for_update())).scalar_one()
        locked.status, locked.started_at = "running", _now()
        await claim.flush()                                    # locked, not committed
        assert await asyncio.wait_for(failover.failover_waiting_runs(), 10) == 0
        await claim.commit()
    finally:
        await claim.close()
    job, run = await _rows(30)
    assert (job.capability, job.status, run.account_id) == ("agent:codex", "running", "owner")
    assert "failover" not in job.request


@pytest.mark.skipif(ON_SQLITE, reason="needs real Postgres row locks")
async def test_postgres_claim_vs_move_exactly_one_winner_per_run(setup, monkeypatch):
    """Many runs, a codex worker claim and the failover sweep started together on separate
    connections: every run ends up either claimed by codex or moved to Claude, never both, and
    no run gets two failover events."""
    ids = list(range(40, 52))
    for rid in ids:
        await _job(rid)
    async with get_session() as s:
        for rid in ids:
            (await s.get(DeepJobRow, rid)).run_after = _now() - timedelta(seconds=1)
    monkeypatch.setattr(get_settings(), "AGENT_ACCOUNT_ID", "")
    for _ in range(3):
        claimed, moved = await asyncio.gather(
            worker.claim_agent_runs("agent:codex", len(ids)), failover.failover_waiting_runs())
        assert set(claimed).isdisjoint({rid for rid in ids
                                        if (await _rows(rid))[0].capability == "agent:claude"})
    await worker.claim_agent_runs("agent:codex", len(ids))    # whatever is left: the lane takes it
    async with get_session() as s:
        moves = (await s.execute(select(AgentRunEventRow.run_id).where(
            AgentRunEventRow.run_id.in_(ids), AgentRunEventRow.type == "run.failover"))).all()
    per_run = [m[0] for m in moves]
    assert len(per_run) == len(set(per_run))
    for rid in ids:
        job, run = await _rows(rid)
        if job.capability == "agent:claude":
            assert job.status == "pending" and run.capability == "agent:claude"
            assert rid in per_run
        else:
            assert job.status == "running" and rid not in per_run


# ---- independent review #12835: pool attribution, no_shell, second hop ----

async def _park_on_current_pool(run_id: int, until: datetime) -> None:
    """The run hits the limit again on the pool it is on now (an unstamped quota wait)."""
    async with get_session() as s:
        job = await s.get(DeepJobRow, run_id)
        run = await s.get(AgentRunRow, run_id)
        run.quota_waits += 1
        run.last_seq += 1
        s.add(AgentRunEventRow(run_id=run_id, seq=run.last_seq, ts=_now(), type="run.waiting_quota",
                               payload={"not_before": until.isoformat(), "attempt": 1}))
        job.run_after = until


async def test_a_moved_run_leaves_its_quota_pause_with_the_old_pool(setup):
    from aibroker.agent.accounts import quota_resets
    await _job(60)
    assert await failover.failover_waiting_runs() == 1
    assert "owner" in await quota_resets(["owner"], "agent:codex")          # codex still paused
    assert await quota_resets(["owner", "claude-2"], "agent:claude") == {}  # claude is not
    async with get_session() as s:                  # the move pinned the old wait to its pool
        wait = (await s.execute(select(AgentRunEventRow).where(
            AgentRunEventRow.run_id == 60, AgentRunEventRow.type == "run.waiting_quota"))
        ).scalars().one()
    assert (wait.payload["pool_account_id"], wait.payload["pool_capability"]) == (
        "owner", "agent:codex")
    await _job(61, "agent:claude", "owner", model=HAIKU, quota_wait=False)  # a normal Claude job
    assert await failover.failover_waiting_runs() == 0                      # stays on Claude
    assert (await _rows(61))[0].capability == "agent:claude"


async def test_a_claude_to_codex_move_does_not_pull_codex_jobs_to_claude(setup):
    """The reverse direction of #12835 item 1: after claude -> codex the Claude pause stays on
    Claude, codex is not paused, and an ordinary Codex job is left where it is."""
    from aibroker.agent.accounts import quota_resets
    await _job(67, "agent:claude", "owner", model=HAIKU)
    await _other_run(68, "claude-2", "run.waiting_quota", _now(), _waiting(2))
    assert await failover.failover_waiting_runs() == 1                      # claude -> codex
    assert await quota_resets(["owner"], "agent:codex") == {}
    assert "owner" in await quota_resets(["owner"], "agent:claude")
    await _job(69, quota_wait=False)                                        # a normal Codex job
    assert await failover.failover_waiting_runs() == 0
    assert (await _rows(69))[0].capability == "agent:codex"


async def test_stamped_quota_signals_count_for_their_own_pool(setup):
    from aibroker.agent.accounts import quota_resets
    await _job(62, quota_wait=False)
    async with get_session() as s:
        run = await s.get(AgentRunRow, 62)
        run.last_seq += 1
        s.add(AgentRunEventRow(run_id=62, seq=run.last_seq, ts=_now(), type="run.waiting_quota",
                               payload={**_waiting(1), "pool_account_id": "claude-2",
                                        "pool_capability": "agent:claude"}))
    assert await quota_resets(["owner"], "agent:codex") == {}
    assert "claude-2" in await quota_resets(["claude-2"], "agent:claude")


async def test_a_no_shell_job_never_moves_to_claude(setup):
    await _job(63, client={"no_shell": True})
    assert await failover.failover_waiting_runs() == 0
    assert (await _rows(63))[0].capability == "agent:codex"
    job, _ = await _rows(63)
    assert failover.compatibility_problem(job, HAIKU) == "no_shell is not enforced on claude-sub"


async def test_second_hop_back_then_max_hops(setup):
    await _job(64)
    assert await failover.failover_waiting_runs() == 1                      # codex -> claude
    later = _now() + timedelta(hours=1)                                     # codex pause is over
    async with get_session() as s:                                          # workers kept probing
        for row in (await s.execute(select(AgentLoginStatusRow))).scalars():
            row.checked_at = later
    await _park_on_current_pool(64, _now() + timedelta(hours=3))            # now claude is out
    async with get_session() as s:                                          # both Claude logins
        run = await s.get(AgentRunRow, 64)
    other = "claude-2" if run.account_id == "owner" else "owner"
    await _other_run(65, other, "run.waiting_quota", _now(), _waiting(3))
    assert await failover.failover_waiting_runs(now=later) == 1             # claude -> codex
    job, run = await _rows(64)
    assert (job.capability, run.account_id) == ("agent:codex", "owner")
    assert len(job.request["failover"]["hops"]) == 2
    assert job.request["failover"]["original_model"] == CODEX
    strict = failover.strict_reason(job, run)
    assert strict == "moved too often"                                      # no third hop
