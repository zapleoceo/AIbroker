"""One check per account while its usage limit holds (agent/quota_wait.py). Fake CLI only."""
from __future__ import annotations

import asyncio
import itertools
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, insert, select, update

from aibroker.agent import accounts, executor, lock, quota_wait, runs, worker
from aibroker.agent import events as ev
from aibroker.agent.executor import ExecConfig, execute_run
from aibroker.agent.fake import FakeAgentCLI
from aibroker.agent.parsers import parse_reset_at, parse_reset_estimate
from aibroker.agent.quota_wait import Backoff, Refusal, account_check, fold, pool_limit
from aibroker.agent.registry import clear_adapters, register_adapter
from aibroker.agent.runs import cancel_run, create_run, list_events
from aibroker.auth import generate_project_key, hash_project_key
from aibroker.db import get_session
from aibroker.db.models import AgentRunRow, AgentSessionLeaseRow, DeepJobRow, ProjectRow

CAP = "agent:claude"      # the lane without a billing setting; the logic does not depend on it
_PID = itertools.count(9900)
BACKOFF = Backoff(60, 1800)
T0 = datetime(2026, 12, 25, 8, 0)
WORDING = "You've hit your usage limit. Visit the page or try again at Dec 27th, 2026 10:40 AM."


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    for module in (accounts, executor, lock, quota_wait, runs, worker):
        monkeypatch.setattr(module, "_now", c)
    return c


@pytest.fixture(autouse=True)
def _adapters():
    clear_adapters()
    yield
    clear_adapters()


@pytest.fixture
def cfg(tmp_path):
    return ExecConfig(workspace_root=str(tmp_path / "ws"), cancel_poll_s=0.05, env={},
                      paid_continuation_verified_off=True)


def _refusal(wording: str = WORDING) -> ev.RunFailed:
    now = T0.replace(tzinfo=UTC)
    return ev.RunFailed(error_class="quota_exhausted", message=wording,
                        reset_at=parse_reset_at(wording, now),
                        reset_estimate=parse_reset_estimate(wording, now))


async def _new(clock, account="owner", deadline_s=6 * 3600, client=None) -> int:
    pid = next(_PID)
    plain = generate_project_key()
    async with get_session() as s:
        await s.execute(insert(ProjectRow).values(
            id=pid, name=f"qw_{pid}", project_key_hash=hash_project_key(plain),
            project_key_prefix=plain[:12], allowed_scopes=["llm:agent"], is_active=True, notes=""))
    rid, _ = await create_run(
        project=SimpleNamespace(id=pid), capability=CAP, prompt="p", task_id="t", account_id=account,
        session_id=None, idempotency_key=None, wall_timeout_s=30, idle_timeout_s=30,
        allowed_tools=[], deadline_s=deadline_s)
    async with get_session() as s:
        job = await s.get(DeepJobRow, rid)
        job.created_at = clock.now
        if client:
            job.request = {**job.request, "client_job": client}
    return rid


async def _job(rid) -> DeepJobRow:
    async with get_session() as s:
        return await s.get(DeepJobRow, rid)


async def _outcome(rid) -> str | None:
    async with get_session() as s:
        return (await s.get(AgentRunRow, rid)).outcome


def _cli(*script) -> list[FakeAgentCLI]:
    """Every start of the CLI gets this script -> the CLIs made so far."""
    made: list[FakeAgentCLI] = []

    def make() -> FakeAgentCLI:
        made.append(FakeAgentCLI(list(script)))
        return made[-1]

    register_adapter(CAP, make)
    return made


def _started(made) -> int:
    return sum(1 for cli in made if cli.started is not None)


async def _tick(clock, cfg) -> None:
    """One worker pass: the claimable runs in claim order."""
    async with get_session() as s:
        ids = (await s.scalars(select(DeepJobRow.id).where(
            DeepJobRow.capability == CAP, DeepJobRow.status == "pending",
            DeepJobRow.run_after.is_(None) | (DeepJobRow.run_after < clock.now))
            .order_by(DeepJobRow.id))).all()
        for rid in ids:
            job = await s.get(DeepJobRow, rid)
            job.status, job.started_at = "running", clock.now
    for rid in ids:
        await execute_run(rid, cfg)


async def _pass(clock, cfg, **step) -> None:
    clock.now += timedelta(**step)
    await _tick(clock, cfg)
    await worker.expire_overdue_waiting()


async def _until(clock, cfg, end: datetime) -> None:
    """Pass the time to `end`, stopping whenever a waiting run becomes claimable."""
    while clock.now < end:
        async with get_session() as s:
            due = await s.scalar(select(func.min(DeepJobRow.run_after)).where(
                DeepJobRow.status == "pending"))
        clock.now = min(end, (due or end) + timedelta(milliseconds=1))
        await _tick(clock, cfg)
        await worker.expire_overdue_waiting()


async def test_twenty_runs_make_one_check_per_interval_in_four_hours(clock, cfg):
    made = _cli(_refusal())
    ids = [await _new(clock) for _ in range(20)]
    await _tick(clock, cfg)
    await _until(clock, cfg, T0 + timedelta(hours=4))
    assert _started(made) == 12          # at 0, 1, 3, 7, 15, 31 minutes, then every half hour
    waits = [e for rid in ids for e in await list_events(rid) if e.type == "run.waiting_quota"]
    assert len(waits) < 60               # the waiting runs are postponed, not woken for every check


async def test_an_answered_check_releases_every_waiting_run(clock, cfg):
    _cli(_refusal())
    ids = [await _new(clock) for _ in range(5)]
    await _tick(clock, cfg)
    assert "owner" in await accounts.quota_resets(["owner"], CAP)
    clock.now += timedelta(seconds=61)
    made = _cli(ev.MessageDelta(text="hi"), ev.RunCompleted(final_text="ok"))
    await _tick(clock, cfg)              # the one due check
    assert _started(made) == 1 and await pool_limit("owner", CAP, BACKOFF) is None
    assert await accounts.quota_resets(["owner"], CAP) == {}
    await _pass(clock, cfg, seconds=1)
    assert [await _outcome(rid) for rid in ids] == ["completed"] * 5


async def test_an_early_reset_is_found_long_before_the_announced_time(clock, cfg):
    made = _cli(_refusal())
    rid = await _new(clock, deadline_s=7 * 24 * 3600)
    await _tick(clock, cfg)
    await _until(clock, cfg, T0 + timedelta(hours=5))
    assert await _outcome(rid) is None and _started(made) > 5
    _cli(ev.RunCompleted(final_text="ok"))
    await _until(clock, cfg, clock.now + timedelta(minutes=31))
    assert await _outcome(rid) == "completed"


async def test_a_job_with_no_check_left_is_refused_at_once_with_the_reset_time(clock, cfg):
    _cli(_refusal())
    await _new(clock)
    await _tick(clock, cfg)
    await _until(clock, cfg, T0 + timedelta(minutes=32))    # the next check is 30 minutes ahead
    made = _cli(_refusal())
    late = await _new(clock, deadline_s=600)
    await _tick(clock, cfg)
    job = await _job(late)
    assert _started(made) == 0 and job.status == "error"
    assert job.error_message.startswith("quota_exhausted:")
    assert "the reset is expected at 2026-12-27 10:40 (an estimate" in job.error_message


async def test_a_waiting_job_is_refused_when_the_next_check_moves_past_its_deadline(clock, cfg):
    _cli(_refusal())
    await _new(clock)
    short = await _new(clock, deadline_s=20 * 60)
    await _tick(clock, cfg)
    await _until(clock, cfg, T0 + timedelta(minutes=14))
    assert await _outcome(short) is None
    await _until(clock, cfg, T0 + timedelta(minutes=16))    # the check at 15 set the next to 31
    assert await _outcome(short) == "failed"
    assert "2026-12-27 10:40 (an estimate" in (await _job(short)).error_message


async def test_two_workers_race_for_one_check(clock):
    await _store_refusal(clock)
    clock.now += timedelta(seconds=61)
    async with account_check("owner", CAP, 1, BACKOFF) as first:
        async with account_check("owner", CAP, 2, BACKOFF) as second:
            assert first is None and second.in_flight
            assert second.next_check - clock.now == quota_wait.IN_FLIGHT_DELAY
        async with account_check("claude-2", CAP, 3, BACKOFF) as other:
            assert other is None
    async with account_check("owner", CAP, 2, BACKOFF) as after:
        assert after is None                            # the first gave no answer: check again


async def test_the_answer_stored_by_the_previous_holder_is_read_again(clock, monkeypatch):
    """The second worker read the state before the first stored its refusal and freed the lease."""
    rid = await _store_refusal(clock)
    clock.now += timedelta(seconds=61)
    take = quota_wait.acquire_lease

    async def late(*args):
        await runs.park_for_quota(rid, clock.now + timedelta(seconds=120), reason=WORDING,
                                  reset_estimate="2026-12-27T10:40:00+00:00", account_refused=True)
        return await take(*args)

    monkeypatch.setattr(quota_wait, "acquire_lease", late)
    async with account_check("owner", CAP, 2, BACKOFF) as limit:
        assert limit is not None and limit.refusals == 2


async def _store_refusal(clock) -> int:
    rid = await _new(clock)
    await runs.park_for_quota(rid, clock.now + timedelta(seconds=60), reason=WORDING,
                              reset_estimate="2026-12-27T10:40:00+00:00", account_refused=True)
    return rid


async def test_a_worker_killed_during_its_check_blocks_nobody_for_long(clock):
    await _store_refusal(clock)
    clock.now += timedelta(seconds=61)
    assert await lock.acquire_lease("owner", f"__quota_check__:{CAP}", 1, quota_wait.CHECK_LEASE_S)
    async with account_check("owner", CAP, 2, BACKOFF) as limit:
        assert limit.in_flight
    async with get_session() as s:       # PostgreSQL judges a lease by its own clock, not by `clock`
        await s.execute(update(AgentSessionLeaseRow).where(
            AgentSessionLeaseRow.session_id == f"__quota_check__:{CAP}")
            .values(lease_until=T0 - timedelta(days=30)))
    async with account_check("owner", CAP, 2, BACKOFF) as limit:
        assert limit is None


async def test_a_cancelled_checker_is_replaced_by_a_waiting_run(clock, cfg):
    _cli(_refusal())
    checker, backup = await _new(clock), await _new(clock)
    await _tick(clock, cfg)
    async with get_session() as s:
        pid = (await s.get(AgentRunRow, checker)).project_id
    await cancel_run(checker, pid)
    _cli(ev.RunCompleted(final_text="ok"))
    await _pass(clock, cfg, seconds=121)
    assert (await _outcome(checker), await _outcome(backup)) == ("cancelled", "completed")


async def test_a_run_parked_while_the_limit_was_lifted_is_not_left_waiting(clock, cfg, monkeypatch):
    _cli(_refusal())
    checker = await _new(clock)
    await _tick(clock, cfg)
    late = await _new(clock)
    park = executor.park_for_quota

    async def lifted_first(*args, **kw):
        await runs.append_event(checker, ev.RunQuotaRecovered(pool_account_id="owner",
                                                              pool_capability=CAP))
        return await park(*args, **kw)

    monkeypatch.setattr(executor, "park_for_quota", lifted_first)
    clock.now += timedelta(seconds=5)
    await _tick(clock, cfg)
    assert (await _job(late)).run_after == clock.now


async def test_other_accounts_and_one_model_limits_are_not_affected(clock, cfg):
    _cli(_refusal())
    await _new(clock)
    await _tick(clock, cfg)
    made = _cli(ev.RunCompleted(final_text="ok"))
    other = await _new(clock, account="claude-2")
    await _tick(clock, cfg)
    assert await _outcome(other) == "completed" and _started(made) == 1
    for wording in ("You've hit your usage limit for X-Spark, try again at Dec 27th, 2026 10:40 AM",
                    "You've hit your opus limit, try again at Dec 27th, 2026 10:40 AM"):
        _cli(_refusal(wording))
        await _new(clock, account="claude-3")
        await _tick(clock, cfg)
        assert await pool_limit("claude-3", CAP, BACKOFF) is None


async def test_a_subscription_first_job_goes_back_without_starting_the_cli(clock, cfg):
    _cli(_refusal())
    await _new(clock)
    await _tick(clock, cfg)
    made = _cli(_refusal())
    first = await _new(clock, client={"subscription_first": True, "provider": "claude-sub",
                                      "model": "claude-sub/m"})
    with suppress(KeyError):             # what the API walk does next is not part of this test
        await _tick(clock, cfg)
    assert _started(made) == 0 and await _outcome(first) == "failed"


@pytest.mark.parametrize("deadline_s", [100, 210])     # ends 40 or 30 seconds after the next check
async def test_a_backup_checks_before_its_own_deadline(clock, cfg, deadline_s):
    _cli(_refusal())
    checker, backup = await _new(clock), await _new(clock, deadline_s=deadline_s)
    await _tick(clock, cfg)
    if deadline_s == 210:                # the second refused check postpones the backup
        await _pass(clock, cfg, seconds=61)
    async with get_session() as s:
        pid = (await s.get(AgentRunRow, checker)).project_id
    await cancel_run(checker, pid)
    made = _cli(ev.RunCompleted(final_text="ok"))
    await _until(clock, cfg, T0 + timedelta(seconds=deadline_s + 1))
    assert _started(made) == 1 and await _outcome(backup) == "completed"


@pytest.mark.parametrize(("refused_began", "lifted"), [(-60, True), (70, False)])
async def test_a_refusal_during_the_check_counts_only_if_its_run_began_later(
        clock, refused_began, lifted):
    checker = await _store_refusal(clock)
    other = await _new(clock)
    clock.now = T0 + timedelta(seconds=refused_began)
    await runs.append_event(other, ev.RunStarted(capability=CAP, account_id="owner"))
    clock.now = T0 + timedelta(seconds=80)
    await runs.park_for_quota(other, clock.now + timedelta(minutes=2), reason=WORDING,
                              reset_estimate="2026-12-27T10:40:00+00:00", account_refused=True)
    clock.now += timedelta(seconds=5)
    await quota_wait.note_answer(checker, "owner", CAP, T0 + timedelta(seconds=61), BACKOFF, None)
    assert (await pool_limit("owner", CAP, BACKOFF) is None) is lifted
    assert ((await _job(other)).run_after == clock.now) is lifted


async def test_a_run_started_before_the_limit_does_not_lift_it(clock):
    rid = await _store_refusal(clock)
    await quota_wait.note_answer(rid, "owner", CAP, T0 - timedelta(minutes=1), BACKOFF, None)
    assert await pool_limit("owner", CAP, BACKOFF) is not None
    await quota_wait.note_answer(rid, "owner", CAP, T0 + timedelta(minutes=1), BACKOFF, None)
    assert await pool_limit("owner", CAP, BACKOFF) is None


@pytest.mark.parametrize(("item", "proof"), [
    (ev.MessageDelta(text="hello"), True),
    (ev.MessageDelta(text="You've hit your weekly limit, resets Mon 12:00am"), False),
    (ev.Usage(input_tokens=0, output_tokens=0), False), (ev.Usage(output_tokens=3), True),
    (ev.SessionAssigned(session_id="S"), False),
    (ev.RunFailed(error_class="quota_exhausted"), False),
])
def test_only_a_model_answer_proves_the_quota(item, proof):
    assert quota_wait.proves_quota(item) is proof


def test_refusals_of_runs_in_flight_do_not_stretch_the_interval():
    late = [Refusal(T0 + timedelta(seconds=n), None, "") for n in range(7)]
    state = fold(late, BACKOFF)
    assert (state.refusals, state.next_check) == (1, T0 + timedelta(seconds=60))
    assert state.last_started == T0 + timedelta(seconds=6)


def test_the_check_is_not_later_than_the_announced_reset():
    at = [Refusal(T0, "2026-12-25T08:00:20+00:00", "")]
    assert fold(at, BACKOFF).next_check == T0 + timedelta(seconds=25)


async def test_a_cancelled_task_frees_the_check(clock):
    await _store_refusal(clock)
    clock.now += timedelta(seconds=61)
    inside = asyncio.Event()

    async def check():
        async with account_check("owner", CAP, 1, BACKOFF):
            inside.set()
            await asyncio.sleep(60)

    task = asyncio.create_task(check())
    await inside.wait()
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
    async with account_check("owner", CAP, 2, BACKOFF) as limit:
        assert limit is None
