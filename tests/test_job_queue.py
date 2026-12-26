"""Job queue dispatcher — backoff math + NOTIFY wake-up plumbing (SQLite) +
claim/execute/requeue loop (Postgres-only: the claim uses FOR UPDATE SKIP
LOCKED)."""
from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest

from aibroker.db import get_session
from aibroker.db.models import ApiKeyRow, DeepJobRow, ProjectRow
from aibroker.services import job_queue
from aibroker.services.deep_jobs import AUDIO_FIELD
from aibroker.services.job_queue import (
    _backoff_s,
    _dialect_name,
    _listen_dsn,
    _wait_stop_or_wake,
    drain_once,
)
from aibroker.services.llm_service import ChatOutcome

ON_SQLITE = "sqlite" in os.environ.get("DATABASE_URL", "")


def test_backoff_s_grows_and_caps():
    """5, 10, 20, 40, … capped at 300s. Guards the exponential-with-cap math."""
    assert _backoff_s(1) == 5
    assert _backoff_s(2) == 10
    assert _backoff_s(3) == 20
    assert _backoff_s(4) == 40
    assert _backoff_s(20) == 300           # capped
    assert _backoff_s(0) == 5              # floor guard (max(0, n-1))


# ─── NOTIFY wake-up plumbing (SQLite-runnable) ───────────────────────────────


def test_listen_dsn_strips_asyncpg_driver_suffix():
    assert _listen_dsn("postgresql+asyncpg://u:p@h:5/db") == "postgresql://u:p@h:5/db"


def test_listen_dsn_plain_dsn_unchanged():
    assert _listen_dsn("postgresql://u:p@h:5/db") == "postgresql://u:p@h:5/db"


async def test_wait_stop_or_wake_returns_immediately_on_wake():
    """A set wake Event (a NOTIFY arrived) must not wait out the poll timeout."""
    stop, wake = asyncio.Event(), asyncio.Event()
    wake.set()
    await asyncio.wait_for(_wait_stop_or_wake(stop, wake, timeout=30.0), timeout=1.0)


async def test_wait_stop_or_wake_returns_immediately_on_stop():
    stop, wake = asyncio.Event(), asyncio.Event()
    stop.set()
    await asyncio.wait_for(_wait_stop_or_wake(stop, wake, timeout=30.0), timeout=1.0)


async def test_wait_stop_or_wake_times_out_as_poll_fallback():
    """Neither event set → the timed poll fallback fires (a missed NOTIFY can
    never stall the queue)."""
    stop, wake = asyncio.Event(), asyncio.Event()
    await asyncio.wait_for(_wait_stop_or_wake(stop, wake, timeout=0.01), timeout=1.0)


async def test_execute_budget_exhausted_finishes_without_burning_retries():
    """A project/global cap block (run_chat → BUDGET_EXHAUSTED) fails the job
    honestly and immediately: an accurate error_message, NO retry burn (more
    retries can't create budget), and one throttled owner alert."""
    from aibroker.services.llm_service import BUDGET_EXHAUSTED

    pid = 990202
    async with get_session() as s:
        s.add(ProjectRow(id=pid, name="cap-fixture", project_key_hash="h",
                         project_key_prefix="pk_x", allowed_scopes=["llm:chat"]))

    async def fake_run_chat(**kw):
        return BUDGET_EXHAUSTED

    with patch.object(job_queue, "run_chat", fake_run_chat), \
         patch.object(job_queue, "_finish", AsyncMock()) as finish, \
         patch.object(job_queue, "_requeue_or_fail", AsyncMock()) as requeue, \
         patch.object(job_queue, "alert", AsyncMock()) as alert_mock:
        await job_queue._execute(_unclaimed_row(pid, retry_count=0))
    requeue.assert_not_called()            # no retry burn on a spent budget
    finish.assert_awaited_once()
    assert finish.await_args.kwargs["status"] == "error"
    assert "budget cap" in finish.await_args.kwargs["error_message"]
    alert_mock.assert_awaited_once()
    assert alert_mock.await_args.args[0] == f"budget:{pid}"
    assert alert_mock.await_args.kwargs["throttle_min"] == 24 * 60


@pytest.mark.parametrize("cap", [0.0, 5.0])
async def test_execute_budget_message_tells_zero_cap_from_spent_cap(cap):
    """Cap 0 = no paid models: nothing was spent and midnight changes nothing."""
    from aibroker.services.llm_service import BUDGET_EXHAUSTED

    pid = 990204
    async with get_session() as s:
        s.add(ProjectRow(id=pid, name="cap-zero", project_key_hash="h",
                         project_key_prefix="pk_z", allowed_scopes=["llm:chat"],
                         daily_cost_cap_usd=cap))
    with patch.object(job_queue, "run_chat", AsyncMock(return_value=BUDGET_EXHAUSTED)), \
         patch.object(job_queue, "_finish", AsyncMock()) as finish, \
         patch.object(job_queue, "_requeue_or_fail", AsyncMock()) as requeue, \
         patch.object(job_queue, "alert", AsyncMock()) as alert_mock:
        await job_queue._execute(_unclaimed_row(pid, retry_count=0))
    requeue.assert_not_called()
    done, (key, text) = finish.await_args.kwargs, alert_mock.await_args.args
    assert done["status"] == "error" and key == f"budget:{pid}"
    assert done["result_meta"]["error_class"] == "budget_exhausted"
    # Sniffer and Vera recognise the refusal by this exact substring.
    assert "daily budget cap reached" in done["error_message"]
    if cap:
        assert done["error_message"] == "daily budget cap reached — retry after 00:00 UTC"
        assert text == ("project <b>cap-zero</b> hit its daily budget cap — "
                        "jobs paused until 00:00 UTC")
    else:
        for said in (done["error_message"], text):
            assert "paid models are not allowed" in said and "no free model answered" in said
            assert "00:00 UTC" not in said and "paused" not in said


async def test_execute_monthly_budget_exhausted_says_monthly():
    """A spent MONTHLY cap must not tell clients to retry at 00:00 UTC."""
    from aibroker.services.llm_service import BUDGET_EXHAUSTED_MONTHLY

    pid = 990203
    async with get_session() as s:
        s.add(ProjectRow(id=pid, name="cap-fixture-m", project_key_hash="h",
                         project_key_prefix="pk_m", allowed_scopes=["llm:chat"]))

    async def fake_run_chat(**kw):
        return BUDGET_EXHAUSTED_MONTHLY

    with patch.object(job_queue, "run_chat", fake_run_chat),          patch.object(job_queue, "_finish", AsyncMock()) as finish,          patch.object(job_queue, "_requeue_or_fail", AsyncMock()) as requeue,          patch.object(job_queue, "alert", AsyncMock()) as alert_mock:
        await job_queue._execute(_unclaimed_row(pid, retry_count=0))
    requeue.assert_not_called()
    msg = finish.await_args.kwargs["error_message"]
    assert msg == ("monthly budget cap reached — retry after the 1st of next month, "
                   "00:00 UTC")
    assert "00:00 UTC" in msg and "daily" not in msg
    assert "monthly" in alert_mock.await_args.args[1]


@pytest.mark.skipif(not ON_SQLITE, reason="asserts the SQLite degradation path")
async def test_dispatcher_loop_sqlite_no_listener_and_clean_stop():
    """On SQLite the LISTEN task must never start (dialect guard) and the loop
    still polls and exits cleanly on the stop event — exactly the pre-NOTIFY
    behaviour the SQLite tests rely on."""
    assert await _dialect_name() == "sqlite"
    stop = asyncio.Event()
    with patch.object(job_queue, "_listen_for_jobs") as listener, \
         patch.object(job_queue, "_requeue_stale_running", AsyncMock()), \
         patch.object(job_queue, "_claim_batch", AsyncMock(return_value=[])):
        task = asyncio.create_task(job_queue.dispatcher_loop(stop))
        await asyncio.sleep(0.05)          # let it run at least one pass
        stop.set()
        await asyncio.wait_for(task, timeout=5)
    listener.assert_not_called()


@pytest.mark.skipif(ON_SQLITE, reason="pg_notify needs Postgres")
async def test_submit_job_fires_pg_notify():
    """submit_job must NOTIFY the dispatcher channel after the enqueue commits —
    asserted end-to-end via a real LISTEN connection (the same mechanism
    _listen_for_jobs uses)."""
    import asyncpg

    from aibroker.services.deep_jobs import JOBS_CHANNEL, submit_job

    got = asyncio.Event()
    conn = await asyncpg.connect(_listen_dsn(os.environ["TEST_DATABASE_URL"]))
    try:
        await conn.add_listener(JOBS_CHANNEL, lambda *_: got.set())
        pid = await _make_project(["llm:chat"])
        async with get_session() as s:
            project = await s.get(ProjectRow, pid)
        await submit_job(
            project=project, capability="chat:fast",
            messages=[{"role": "user", "content": "hi"}], model=None,
            max_tokens=64, temperature=0.7, response_format=None, workflow="t",
        )
        await asyncio.wait_for(got.wait(), timeout=5)
    finally:
        await conn.close()


async def _make_project(scopes: list[str]) -> int:
    async with get_session() as s:
        p = ProjectRow(
            name=f"jobq-{os.urandom(4).hex()}", project_key_hash="h",
            project_key_prefix="pk_x", allowed_scopes=scopes,
        )
        s.add(p)
        await s.flush()
        return p.id


async def _enqueue(project_id: int, capability: str = "chat:fast") -> int:
    async with get_session() as s:
        row = DeepJobRow(
            project_id=project_id, capability=capability, status="pending",
            request={"messages": [{"role": "user", "content": "hi"}], "model": None,
                     "max_tokens": 64, "temperature": 0.7, "response_format": None,
                     "workflow": "t"},
        )
        s.add(row)
        await s.flush()
        return row.id


# ─── final-retry paid escalation (SQLite-runnable: drives _execute directly) ─


def _unclaimed_row(pid: int, retry_count: int) -> DeepJobRow:
    """In-memory row (never persisted — SQLite can't autoincrement the
    BigInteger PK); _execute only reads its attributes, and run_chat /
    _requeue_or_fail are mocked so no job UPDATE is ever attempted."""
    return DeepJobRow(
        id=1, project_id=pid, capability="chat:smart", status="running",
        retry_count=retry_count,
        request={"messages": [{"role": "user", "content": "hi"}], "model": None,
                 "max_tokens": 64, "temperature": 0.7, "response_format": None,
                 "workflow": "t"},
    )


async def test_execute_final_attempt_escalates_to_paid_only():
    """The LAST retry before give-up must call run_chat with paid_only=True —
    the guaranteed-answer mechanism (2026-07-16: 148 jobs/h died 'no provider
    available' in a free-pool storm while the paid deepseek tail was healthy).
    A non-final row stays paid_only=False."""
    pid = 990101  # explicit id — SQLite can't autoincrement the BigInteger PK
    async with get_session() as s:
        s.add(ProjectRow(id=pid, name="paid-only-fixture", project_key_hash="h",
                         project_key_prefix="pk_x", allowed_scopes=["llm:chat"]))
    seen: list[bool] = []

    async def fake_run_chat(**kw):
        # Returns None: no paid capacity either → normal requeue/give-up path.
        seen.append(kw["paid_only"])

    with patch.object(job_queue, "run_chat", fake_run_chat), \
         patch.object(job_queue, "_requeue_or_fail", AsyncMock()) as requeue:
        await job_queue._execute(
            _unclaimed_row(pid, retry_count=job_queue._MAX_RETRIES - 1))
        await job_queue._execute(_unclaimed_row(pid, retry_count=0))
    assert seen == [True, False]
    assert requeue.await_count == 2  # outcome None still requeues/fails honestly


async def test_execute_no_paid_escalation_when_chain_has_no_paid_tail():
    """A capability whose chain never reaches a paid provider (chat:deep is
    nvidia-only) must NOT escalate to paid_only on the final retry — that would
    be a guaranteed no-op. The last shot stays a normal free-lane walk."""
    pid = 990303
    async with get_session() as s:
        s.add(ProjectRow(id=pid, name="deep-fixture", project_key_hash="h",
                         project_key_prefix="pk_x", allowed_scopes=["llm:deep"]))
    seen: list[bool] = []

    async def fake_run_chat(**kw):
        seen.append(kw["paid_only"])

    row = DeepJobRow(
        id=1, project_id=pid, capability="chat:deep", status="running",
        retry_count=job_queue._MAX_RETRIES - 1,
        request={"messages": [{"role": "user", "content": "hi"}], "model": None,
                 "max_tokens": 64, "temperature": 0.7, "response_format": None,
                 "workflow": "t"},
    )
    with patch.object(job_queue, "run_chat", fake_run_chat), \
         patch.object(job_queue, "_requeue_or_fail", AsyncMock()):
        await job_queue._execute(row)
    assert seen == [False]      # final retry, but no paid tail → normal walk


def _vision_row(pid: int, retry_count: int, model: str | None = None) -> DeepJobRow:
    row = _unclaimed_row(pid, retry_count)
    row.capability = "vision"
    row.request = {**row.request, "model": model}
    return row


async def test_a_vision_job_waits_for_cooling_free_keys_and_pays_only_on_its_final_retry():
    """The free pool cools down: the job is requeued with no paid pick. The final retry
    then goes to the paid keys, as before."""
    pid = 990404
    async with get_session() as s:
        s.add(ProjectRow(id=pid, name="vision-wait", project_key_hash="h",
                         project_key_prefix="pk_x", allowed_scopes=["llm:vision"]))
        s.add(ApiKeyRow(id=990404, provider="sambanova", label="cooling", tier="free",
                        scopes=["llm:vision"], token_encrypted="x", is_active=True, is_alive=True,
                        cooldown_until=datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1)))
    tiers: list[str | None] = []

    async def no_key(provider, scope, **kw):
        tiers.append(kw.get("require_tier"))

    with patch("aibroker.services.llm_service.pick_and_reserve", no_key), \
         patch.object(job_queue, "_requeue_or_fail", AsyncMock()) as requeue:
        await job_queue._execute(_vision_row(pid, retry_count=0))
        assert tiers and set(tiers) == {"free"}
        assert requeue.await_count == 1
        tiers.clear()
        await job_queue._execute(_vision_row(pid, retry_count=job_queue._MAX_RETRIES - 1))
    assert tiers and set(tiers) == {"paid"}


async def test_a_job_pinned_to_the_removed_local_model_fails_at_once():
    pid = 990505
    async with get_session() as s:
        s.add(ProjectRow(id=pid, name="vision-pin", project_key_hash="h",
                         project_key_prefix="pk_x", allowed_scopes=["llm:vision"]))
    with patch.object(job_queue, "_finish", AsyncMock()) as finish, \
         patch.object(job_queue, "_requeue_or_fail", AsyncMock()) as requeue:
        await job_queue._execute(_vision_row(pid, retry_count=0, model="local/qwen3vl"))
    requeue.assert_not_awaited()
    assert finish.await_args.kwargs["status"] == "error"
    assert "local/qwen3vl" in finish.await_args.kwargs["error_message"]


@pytest.mark.skipif(ON_SQLITE, reason="claim uses FOR UPDATE SKIP LOCKED — Postgres only")
async def test_drain_once_runs_pending_job_to_done():
    pid = await _make_project(["llm:chat"])
    jid = await _enqueue(pid)
    outcome = ChatOutcome(
        text="answer", provider="cerebras", model="cerebras/gpt-oss-120b",
        tokens_in=5, tokens_out=2, cost_usd=0.0, latency_ms=100,
        key_label="k", request_id=42,
    )
    with patch("aibroker.services.job_queue.run_chat", AsyncMock(return_value=outcome)):
        claimed = await drain_once()
    assert claimed == 1
    async with get_session() as s:
        row = await s.get(DeepJobRow, jid)
        assert row.status == "done"
        assert row.result_text == "answer"
        assert row.result_meta["request_id"] == 42


@pytest.mark.skipif(ON_SQLITE, reason="claim uses FOR UPDATE SKIP LOCKED — Postgres only")
async def test_drain_once_requeues_when_no_provider():
    """run_chat → None (no capacity) re-queues with backoff, not error — the
    job drains as capacity frees up."""
    pid = await _make_project(["llm:chat"])
    jid = await _enqueue(pid)
    with patch("aibroker.services.job_queue.run_chat", AsyncMock(return_value=None)):
        await drain_once()
    async with get_session() as s:
        row = await s.get(DeepJobRow, jid)
        assert row.status == "pending"        # back in the queue, not failed
        assert row.retry_count == 1
        assert row.run_after is not None       # backoff scheduled


@pytest.mark.skipif(ON_SQLITE, reason="claim uses FOR UPDATE SKIP LOCKED — Postgres only")
async def test_drain_once_errors_after_max_retries():
    """A job already at the retry cap fails instead of looping forever."""
    pid = await _make_project(["llm:chat"])
    async with get_session() as s:
        row = DeepJobRow(
            project_id=pid, capability="chat:fast", status="pending",
            retry_count=job_queue._MAX_RETRIES,
            request={"messages": [{"role": "user", "content": "x"}], "model": None,
                     "max_tokens": 64, "temperature": 0.7, "response_format": None,
                     "workflow": "t"},
        )
        s.add(row)
        await s.flush()
        jid = row.id
    with patch("aibroker.services.job_queue.run_chat", AsyncMock(return_value=None)):
        await drain_once()
    async with get_session() as s:
        row = await s.get(DeepJobRow, jid)
        assert row.status == "error"
        assert "gave up" in row.error_message


@pytest.mark.skipif(ON_SQLITE, reason="make_interval / SKIP LOCKED — Postgres only")
async def test_requeue_stale_running_reclaims_dead_worker_job():
    """A row stuck 'running' past the stale window (its worker died mid-run) is
    put back to 'pending' so another worker re-runs it — survives a deploy."""
    from sqlalchemy import text

    pid = await _make_project(["llm:chat"])
    jid = await _enqueue(pid)
    # Force it into a stale running state (started long ago).
    async with get_session() as s:
        await s.execute(
            text("UPDATE deep_jobs SET status='running', "
                 "started_at = now() - make_interval(secs => :old) WHERE id = :id"),
            {"old": job_queue._STALE_RUNNING_S + 60, "id": jid},
        )
    await job_queue._requeue_stale_running()
    async with get_session() as s:
        row = await s.get(DeepJobRow, jid)
        assert row.status == "pending"
        assert row.started_at is None
        assert row.retry_count == 1


@pytest.mark.skipif(ON_SQLITE, reason="claim uses FOR UPDATE SKIP LOCKED — Postgres only")
async def test_drain_once_requeues_when_run_chat_raises():
    """REGRESSION (2026-07-10): an unexpected exception from run_chat must not
    kill the job — it re-queues (retry_count+1) so the queue's 'always reaches a
    terminal or requeued state' guarantee holds even on a crash, not just on a
    clean None."""
    pid = await _make_project(["llm:chat"])
    jid = await _enqueue(pid)
    with patch("aibroker.services.job_queue.run_chat",
               AsyncMock(side_effect=RuntimeError("boom"))):
        assert await drain_once() == 1
    async with get_session() as s:
        row = await s.get(DeepJobRow, jid)
        assert row.status == "pending"
        assert row.retry_count == 1
        assert row.started_at is None


@pytest.mark.skipif(ON_SQLITE, reason="cross-session claim state needs Postgres")
async def test_finish_claim_guard_ignores_stale_worker():
    """REGRESSION (2026-07-10): a stale worker returning late must not clobber a
    job another worker has since re-claimed. _finish with a mismatched
    expect_started_at is a no-op; with the matching token it writes."""
    from datetime import datetime

    from sqlalchemy import text

    from aibroker.services.deep_jobs import _finish

    pid = await _make_project(["llm:chat"])
    jid = await _enqueue(pid)
    live_started = datetime(2026, 6, 1, 12, 0, 0)
    async with get_session() as s:
        await s.execute(
            text("UPDATE deep_jobs SET status='running', started_at=:t WHERE id=:id"),
            {"t": live_started, "id": jid},
        )
    # Stale worker (claimed with an OLDER started_at) tries to finish → ignored.
    await _finish(jid, status="done", result_text="STALE",
                  expect_started_at=datetime(2026, 6, 1, 11, 0, 0))
    async with get_session() as s:
        row = await s.get(DeepJobRow, jid)
        assert row.status == "running"
        assert row.result_text is None
    # The live claim (matching token) writes.
    await _finish(jid, status="done", result_text="LIVE",
                  expect_started_at=live_started)
    async with get_session() as s:
        row = await s.get(DeepJobRow, jid)
        assert row.status == "done"
        assert row.result_text == "LIVE"


def test_deep_wall_deadline_stays_under_stale_reclaim():
    """chat:deep must stop STARTING attempts early enough that its last ~19min
    call still lands before the 25min stale-reclaim — otherwise a reclaimed row
    is double-executed (double nvidia spend). Guards the coupled invariant
    across llm_service + job_queue (2026-07-19 review)."""
    from aibroker.services.job_queue import _STALE_RUNNING_S
    from aibroker.services.llm_service import (
        _DEEP_CALL_TIMEOUT_S,
        _DEEP_WALL_DEADLINE_S,
    )

    assert _DEEP_WALL_DEADLINE_S + _DEEP_CALL_TIMEOUT_S < _STALE_RUNNING_S


@pytest.mark.skipif(ON_SQLITE, reason="cross-session claim state needs Postgres")
async def test_requeue_or_fail_claim_guard_ignores_stale_worker():
    """2026-07-19: the error/no-provider requeue path is now claim-guarded like
    _finish's success path. A stale worker whose job was re-claimed must NOT
    reset the live claim (started_at→NULL) — that would let a third worker
    double-execute. Only the matching claim token requeues."""
    from datetime import datetime

    from sqlalchemy import text

    from aibroker.services.job_queue import _requeue_or_fail

    pid = await _make_project(["llm:chat"])
    jid = await _enqueue(pid)
    live_started = datetime(2026, 6, 1, 12, 0, 0)
    async with get_session() as s:
        await s.execute(
            text("UPDATE deep_jobs SET status='running', started_at=:t, retry_count=0 "
                 "WHERE id=:id"),
            {"t": live_started, "id": jid})
    # Stale worker (older claim token) → guarded no-op.
    await _requeue_or_fail(jid, 0, "boom",
                           expect_started_at=datetime(2026, 6, 1, 11, 0, 0))
    async with get_session() as s:
        row = await s.get(DeepJobRow, jid)
        assert row.status == "running"
        assert row.started_at == live_started
    # Live claim (matching token) → requeues.
    await _requeue_or_fail(jid, 0, "boom", expect_started_at=live_started)
    async with get_session() as s:
        row = await s.get(DeepJobRow, jid)
        assert row.status == "pending"
        assert row.started_at is None


@pytest.mark.skipif(ON_SQLITE, reason="claim uses FOR UPDATE SKIP LOCKED — Postgres only")
async def test_claim_batch_concurrent_workers_never_double_claim():
    """Two 'workers' claiming concurrently (the real 2-uvicorn-worker setup)
    must partition the pending set — a job claimed by both would be executed
    and billed twice. SKIP LOCKED is the guarantee; this is its only test
    under actual contention."""
    import asyncio

    from aibroker.services.job_queue import _claim_batch

    pid = await _make_project(["llm:chat"])
    ids = [await _enqueue(pid) for _ in range(6)]

    async def worker() -> list[int]:
        rows = await _claim_batch(limit=6)
        return [r.id for r in rows]

    a, b = await asyncio.gather(worker(), worker())
    assert set(a) | set(b) <= set(ids)
    assert not (set(a) & set(b)), f"double-claimed jobs: {set(a) & set(b)}"
    assert len(a) + len(b) == 6  # nothing lost either


@pytest.mark.skipif(ON_SQLITE, reason="needs a real deep_jobs row (BIGSERIAL/JSONB)")
async def test_finish_clears_the_queued_audio_blob():
    """Async transcription parks the whole voice note base64'd in the job's
    JSONB request (the queue has nowhere else to put bytes). Once the job is
    terminal that blob is dead weight — nobody re-reads it, and deep_jobs is
    already the largest table in the nightly backup. _finish must null it while
    keeping the rest of the request for debugging."""
    from aibroker.services.deep_jobs import AUDIO_FIELD, _finish

    async with get_session() as s:
        proj = ProjectRow(name="audio-cleanup-test", project_key_hash="h",
                          project_key_prefix="aib_x", allowed_scopes=["llm:audio"])
        s.add(proj)
        await s.flush()
        row = DeepJobRow(
            project_id=proj.id, capability="transcription", status="running",
            request={"messages": [], "workflow": "media",
                     "filename": "v.ogg", AUDIO_FIELD: "QUJDRA=="},
        )
        s.add(row)
        await s.flush()
        job_id = row.id

    await _finish(job_id, status="done", result_text="привет")

    async with get_session() as s:
        done = await s.get(DeepJobRow, job_id)
        assert done.status == "done"
        assert done.result_text == "привет"
        assert done.request[AUDIO_FIELD] is None      # blob dropped
        assert done.request["filename"] == "v.ogg"    # context kept


@pytest.mark.skipif(ON_SQLITE, reason="make_interval/DELETE…LIMIT are Postgres-only")
async def test_purge_finished_jobs_respects_status_and_age():
    """Retention deletes only TERMINAL jobs past the window. An in-flight or
    pending job must survive regardless of age — otherwise a job waiting on
    backoff could be deleted out from under the dispatcher — and a freshly
    finished one must survive so a caller polling its result still finds it."""
    from datetime import timedelta

    from aibroker.services.job_queue import JOB_RETENTION_DAYS, purge_finished_jobs

    old = datetime.now(UTC).replace(tzinfo=None) - timedelta(
        days=JOB_RETENTION_DAYS + 1)
    fresh = datetime.now(UTC).replace(tzinfo=None)
    ids = {}
    async with get_session() as s:
        proj = ProjectRow(name="retention-test", project_key_hash="h",
                          project_key_prefix="pk_x", allowed_scopes=["llm:chat"])
        s.add(proj)
        await s.flush()
        for label, status_, completed in (
            ("old_done", "done", old),        # → deleted
            ("old_error", "error", old),      # → deleted
            ("fresh_done", "done", fresh),    # → kept (caller may still poll)
            ("old_pending", "pending", None),  # → kept (never terminal)
            ("old_running", "running", None),  # → kept (in flight)
        ):
            row = DeepJobRow(project_id=proj.id, capability="chat:fast",
                             status=status_, request={"messages": []},
                             completed_at=completed)
            if status_ in ("pending", "running"):
                row.created_at = old
            s.add(row)
            await s.flush()
            ids[label] = row.id

    deleted = await purge_finished_jobs()
    assert deleted >= 2

    async with get_session() as s:
        assert await s.get(DeepJobRow, ids["old_done"]) is None
        assert await s.get(DeepJobRow, ids["old_error"]) is None
        assert await s.get(DeepJobRow, ids["fresh_done"]) is not None
        assert await s.get(DeepJobRow, ids["old_pending"]) is not None
        assert await s.get(DeepJobRow, ids["old_running"]) is not None


async def test_execute_deterministic_error_fails_at_once_without_retries():
    """REGRESSION (2026-10-03): a ValueError/KeyError/TypeError from a malformed
    job request was requeued up to 8 times (~10 min of backoff) before failing."""
    pid = 990505
    async with get_session() as s:
        s.add(ProjectRow(id=pid, name="deterministic-fixture", project_key_hash="h",
                         project_key_prefix="pk_x", allowed_scopes=["llm:chat"]))

    for exc in (ValueError("incompatible native tool request"), KeyError("messages"),
                TypeError("bad")):
        with patch.object(job_queue, "run_chat", AsyncMock(side_effect=exc)), \
             patch.object(job_queue, "_requeue_or_fail", AsyncMock()) as requeue, \
             patch.object(job_queue, "_finish", AsyncMock()) as finish:
            await job_queue._execute(_unclaimed_row(pid, retry_count=0))
        requeue.assert_not_awaited()
        assert finish.await_args.kwargs["status"] == "error"
        assert "invalid job" in finish.await_args.kwargs["error_message"]


async def test_execute_transient_error_is_still_requeued():
    pid = 990606
    async with get_session() as s:
        s.add(ProjectRow(id=pid, name="transient-fixture", project_key_hash="h",
                         project_key_prefix="pk_x", allowed_scopes=["llm:chat"]))

    async def fake_run_chat(**kw):
        raise RuntimeError("provider blew up")

    with patch.object(job_queue, "run_chat", fake_run_chat), \
         patch.object(job_queue, "_requeue_or_fail", AsyncMock()) as requeue:
        await job_queue._execute(_unclaimed_row(pid, retry_count=0))
    requeue.assert_awaited_once()


async def test_execute_guarded_swallows_bookkeeping_failure():
    """A DB blip inside _finish/_requeue must not escape as an unretrieved task
    exception: the row stays running and stale-reclaim recovers it."""
    row = _unclaimed_row(1, retry_count=0)
    with patch.object(job_queue, "_execute", AsyncMock(side_effect=RuntimeError("db down"))):
        await job_queue._execute_guarded(row)  # must not raise


def test_tick_failures_back_off_and_throttle_tracebacks():
    t = {"now": 1000.0}
    f = job_queue._TickFailures(clock=lambda: t["now"])
    waits, fulls = [], []
    for _ in range(8):
        w, full = f.failed()
        waits.append(w)
        fulls.append(full)
        t["now"] += 1
    assert waits == [1, 2, 4, 8, 16, 30, 30, 30]       # exponential, capped
    assert fulls == [True] + [False] * 7               # one traceback per window
    t["now"] += job_queue._TICK_TRACEBACK_EVERY_S
    assert f.failed()[1] is True                       # next window logs again
    f.ok()
    assert f.failed()[0] == 1                          # recovery resets the backoff


async def test_execute_content_failed_uses_the_short_retry_budget():
    """EmptyBody/InvalidJSON from every provider is a verdict on the prompt: the
    job is requeued with the SHORT budget (not 8 retries) and a clear reason."""
    pid = 990404
    async with get_session() as s:
        s.add(ProjectRow(id=pid, name="content-fixture", project_key_hash="h",
                         project_key_prefix="pk_x", allowed_scopes=["llm:chat"]))
    with patch.object(job_queue, "run_chat", AsyncMock(return_value=job_queue.CONTENT_FAILED)), \
         patch.object(job_queue, "_requeue_or_fail", AsyncMock()) as requeue:
        await job_queue._execute(_unclaimed_row(pid, retry_count=1))
    args, kwargs = requeue.await_args
    assert "empty/invalid JSON" in args[2]
    assert kwargs["max_retries"] == job_queue._MAX_CONTENT_RETRIES == 1


@pytest.mark.skipif(ON_SQLITE, reason="claim uses FOR UPDATE SKIP LOCKED - Postgres only")
async def test_drain_once_content_failed_fails_after_one_retry():
    pid = await _make_project(["llm:chat"])
    jid = await _enqueue(pid)
    with patch("aibroker.services.job_queue.run_chat",
               AsyncMock(return_value=job_queue.CONTENT_FAILED)):
        await drain_once()                       # run 1 -> requeued (retry 1)
        async with get_session() as s:
            row = await s.get(DeepJobRow, jid)
            assert row.status == "pending" and row.retry_count == 1
            row.run_after = None                 # skip the backoff wait
        await drain_once()                       # run 2 -> out of content retries
    async with get_session() as s:
        row = await s.get(DeepJobRow, jid)
        assert row.status == "error"
        assert "empty/invalid JSON" in row.error_message


# ─── graceful shutdown: in-flight jobs go straight back to pending ──────────


async def _running_job(job_id: int, pid: int, started: datetime, retry_count: int = 2) -> None:
    async with get_session() as s:
        s.add(DeepJobRow(
            id=job_id, project_id=pid, capability="chat:fast", status="running",
            retry_count=retry_count, started_at=started,
            request={"messages": [], "max_tokens": 1, "temperature": 0}))


async def _row(job_id: int) -> DeepJobRow:
    async with get_session() as s:
        return await s.get(DeepJobRow, job_id)


async def _stuck_dispatch(rows) -> list[asyncio.Task]:
    """Run each row through _execute_guarded with an _execute that never returns,
    like a provider call still in flight when SIGTERM lands."""
    async def hang(_row):
        await asyncio.Event().wait()

    job_queue._CLAIMED.clear()
    with patch.object(job_queue, "_execute", hang):
        tasks = [asyncio.create_task(job_queue._execute_guarded(r)) for r in rows]
        await asyncio.sleep(0)
    return tasks


async def test_shutdown_requeues_inflight_job_without_burning_retries():
    pid = await _make_project(["llm:chat"])
    started = datetime(2026, 10, 13, 9, 25, 7, 123456)
    await _running_job(970001, pid, started)
    tasks = await _stuck_dispatch([DeepJobRow(id=970001, started_at=started)])
    before = datetime.now(UTC).replace(tzinfo=None)

    await job_queue._shutdown_inflight(set(tasks), grace_s=0.01)

    row = await _row(970001)
    assert row.status == "pending" and row.started_at is None
    assert row.retry_count == 2                      # operator restart: no retry burnt
    assert row.worker_deaths == 0                    # claimed, never called a provider
    # DB clock (SQLite CURRENT_TIMESTAMP truncates to seconds)
    assert before.replace(microsecond=0) <= row.run_after <= datetime.now(UTC).replace(tzinfo=None)
    assert not job_queue._CLAIMED


async def test_shutdown_leaves_job_that_finished_during_grace():
    pid = await _make_project(["llm:chat"])
    started = datetime(2026, 10, 13, 9, 25, 8, 123456)
    await _running_job(970002, pid, started)
    job_queue._CLAIMED.clear()
    release = asyncio.Event()

    async def finish_within_grace(row):
        await release.wait()
        async with get_session() as s:
            (await s.get(DeepJobRow, row.id)).status = "done"

    with patch.object(job_queue, "_execute", finish_within_grace):
        task = asyncio.create_task(
            job_queue._execute_guarded(DeepJobRow(id=970002, started_at=started)))
        await asyncio.sleep(0)
        release.set()
        await job_queue._shutdown_inflight({task}, grace_s=1.0)

    assert (await _row(970002)).status == "done"
    assert not job_queue._CLAIMED


async def test_shutdown_never_touches_another_process_claim():
    """Same row re-claimed elsewhere (different started_at) or already pending:
    the guarded UPDATE changes nothing."""
    pid = await _make_project(["llm:chat"])
    ours, theirs = datetime(2026, 10, 13, 9, 25, 9, 123456), datetime(2026, 10, 13, 9, 50, 8, 123456)
    await _running_job(970003, pid, theirs, retry_count=3)
    tasks = await _stuck_dispatch([DeepJobRow(id=970003, started_at=ours)])

    await job_queue._shutdown_inflight(set(tasks), grace_s=0.01)

    row = await _row(970003)
    assert row.status == "running" and row.started_at == theirs and row.retry_count == 3


async def test_release_claim_is_idempotent_and_ignores_missing_started_at():
    pid = await _make_project(["llm:chat"])
    started = datetime(2026, 10, 13, 9, 25, 10, 123456)
    await _running_job(970004, pid, started)
    assert await job_queue._release_claim(970004, started) is True
    assert await job_queue._release_claim(970004, started) is False   # no double requeue
    assert await job_queue._release_claim(970004, None) is False


async def test_release_claimed_jobs_survives_a_failing_row():
    pid = await _make_project(["llm:chat"])
    started = datetime(2026, 10, 13, 9, 25, 11, 123456)
    await _running_job(970005, pid, started)
    job_queue._CLAIMED.clear()
    job_queue._CLAIMED.update({970099: started, 970005: started})
    real = job_queue._release_claim

    async def flaky(job_id, st, paid_sent=False):
        if job_id == 970099:
            raise RuntimeError("db blip")
        return await real(job_id, st, paid_sent)

    with patch.object(job_queue, "_release_claim", flaky):
        assert await job_queue.release_claimed_jobs() == 1
    assert (await _row(970005)).status == "pending"


async def test_wait_for_timeout_during_shutdown_still_completes_the_release():
    """main.py bounds the dispatcher with wait_for, which cancels it on timeout.
    That cancel lands mid-finally (inside the grace) — the release must still
    run to completion."""
    pid = await _make_project(["llm:chat"])
    started = datetime(2026, 10, 13, 9, 30, 1, 654321)
    await _running_job(970006, pid, started)
    tasks = await _stuck_dispatch([DeepJobRow(id=970006, started_at=started)])

    async def fake_dispatch(stop, inflight):
        inflight.update(tasks)

    with patch.object(job_queue, "_dispatch", fake_dispatch),          patch.object(job_queue, "_SHUTDOWN_GRACE_S", 0.3):
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(job_queue.dispatcher_loop(asyncio.Event()), timeout=0.05)
        await asyncio.sleep(0.6)     # the shielded release outlives the cancel

    row = await _row(970006)
    assert row.status == "pending" and row.started_at is None


async def test_finished_job_wakes_dispatcher_to_refill_slot_at_once():
    """With the slot cap reached and a backlog, a finishing job must trigger the
    next claim right away â€” not after the idle poll."""
    stop = asyncio.Event()
    release = asyncio.Event()
    claims: list[int] = []

    async def fake_claim(free):
        claims.append(free)
        return [DeepJobRow(id=980000 + len(claims))] if free > 0 else []

    async def claimed(count):
        while len(claims) < count:
            await asyncio.sleep(0.01)

    async def fake_exec(row):
        await release.wait()
        release.clear()

    with patch.object(job_queue, "_dialect_name", AsyncMock(return_value="sqlite")), \
         patch.object(job_queue, "_requeue_stale_running", AsyncMock()), \
         patch.object(job_queue, "_MAX_CONCURRENCY", 1), \
         patch.object(job_queue, "_POLL_INTERVAL_S", 30.0), \
         patch.object(job_queue, "_claim_batch", fake_claim), \
         patch.object(job_queue, "_execute_guarded", fake_exec):
        task = asyncio.create_task(job_queue.dispatcher_loop(stop))
        await asyncio.wait_for(claimed(1), 10)
        await asyncio.sleep(0.1)
        assert len(claims) == 1            # slot taken, loop now parked on the 30 s poll
        release.set()                      # the one in-flight job finishes
        await asyncio.wait_for(claimed(2), 10)   # well before the 30 s idle poll
        stop.set()
        release.set()
        await asyncio.wait_for(task, timeout=5)


async def test_stale_running_requeue_runs_at_startup_then_at_most_every_60s():
    """Many ticks in a row must sweep stale running rows once (startup), not per tick."""
    stop = asyncio.Event()
    requeue = AsyncMock()
    with patch.object(job_queue, "_dialect_name", AsyncMock(return_value="sqlite")), \
         patch.object(job_queue, "_requeue_stale_running", requeue), \
         patch.object(job_queue, "_POLL_INTERVAL_S", 0.01), \
         patch.object(job_queue, "_claim_batch", AsyncMock(return_value=[])):
        task = asyncio.create_task(job_queue.dispatcher_loop(stop))
        await asyncio.sleep(0.3)           # ~30 ticks
        stop.set()
        await asyncio.wait_for(task, timeout=5)
    assert requeue.await_count == 1


# ─── stale reclaim: per-capability worker-death caps ─────────────────────────


def test_worker_death_cap_is_lower_for_paid_media_and_transcription():
    from aibroker.services.image_service import IMAGE_MAX_RETRIES
    from aibroker.services.video_service import VIDEO_MAX_RETRIES

    assert job_queue._max_worker_deaths("image") == IMAGE_MAX_RETRIES
    assert job_queue._max_worker_deaths("video") == VIDEO_MAX_RETRIES
    assert job_queue._max_worker_deaths("transcription") == 2
    assert job_queue._max_worker_deaths("chat:fast") == job_queue._MAX_RETRIES
    # A failed transcription attempt (not a dead worker) keeps the general budget.
    assert job_queue._max_retries_for("transcription") is None


async def test_new_job_has_no_worker_deaths():
    pid = await _make_project(["llm:chat"])
    await _running_job(970010, pid, datetime(2026, 10, 13, 9, 0, 0))
    assert (await _row(970010)).worker_deaths == 0


@pytest.mark.skipif(ON_SQLITE, reason="make_interval - Postgres only")
@pytest.mark.parametrize(("capability", "deaths", "retry_count", "expected"), [
    ("image", 1, 0, "pending"), ("image", 2, 0, "error"),
    ("video", 1, 0, "pending"), ("video", 2, 0, "error"),
    ("transcription", 1, 0, "pending"), ("transcription", 2, 0, "error"),
    ("chat:fast", job_queue._MAX_RETRIES - 1, 0, "pending"),
    ("chat:fast", job_queue._MAX_RETRIES, 0, "error"),
    # Capacity waits and failed attempts do not eat the worker-death cap.
    ("image", 0, 7, "pending"), ("transcription", 0, 7, "pending"),
    ("chat:fast", 0, job_queue._MAX_RETRIES, "pending"),
])
async def test_requeue_stale_running_counts_worker_deaths(capability, deaths, retry_count, expected):
    from sqlalchemy import text

    pid = await _make_project(["llm:chat"])
    jid = await _enqueue(pid, capability)
    async with get_session() as s:
        await s.execute(
            text("UPDATE deep_jobs SET status='running', retry_count=:rc, worker_deaths=:wd, "
                 "started_at = now() - make_interval(secs => :old) WHERE id = :id"),
            {"rc": retry_count, "wd": deaths, "old": job_queue._STALE_RUNNING_S + 60, "id": jid},
        )
    await job_queue._requeue_stale_running()
    row = await _row(jid)
    assert row.status == expected
    assert (row.worker_deaths, row.retry_count) == (deaths + 1, retry_count + 1)
    assert (row.completed_at is not None) == (expected == "error")


@pytest.mark.skipif(ON_SQLITE, reason="applies the real SQL migration: Postgres only (CI integration job)")
async def test_migration_035_adds_worker_deaths_to_existing_rows():
    from pathlib import Path

    from sqlalchemy import text

    sql = (Path(__file__).resolve().parents[1]
           / "infra/sql/migrations/035_deep_jobs_worker_deaths.sql").read_text(encoding="utf-8")
    source = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))
    schema = "deaths_upgrade_" + os.urandom(4).hex()
    async with get_session() as s:
        assert (await s.scalar(text("SELECT current_database()"))).endswith("_test")
        try:
            await s.execute(text(f'CREATE SCHEMA "{schema}"'))
            await s.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            await s.execute(text("CREATE TABLE deep_jobs (id BIGINT PRIMARY KEY, retry_count INTEGER)"))
            await s.execute(text("INSERT INTO deep_jobs VALUES (1, 5)"))
            for _ in range(2):                      # idempotent
                for statement in source.split(";"):
                    if statement.strip():
                        await s.execute(text(statement))
            row = (await s.execute(text("SELECT retry_count, worker_deaths FROM deep_jobs"))).one()
            assert tuple(row) == (5, 0)
        finally:
            await s.rollback()


# ─── maintenance sweeps never stop claiming ──────────────────────────────────


async def test_failing_stale_requeue_does_not_stop_claiming():
    stop = asyncio.Event()
    requeue = AsyncMock(side_effect=RuntimeError("bad maintenance row"))
    claim = AsyncMock(return_value=[])
    with patch.object(job_queue, "_dialect_name", AsyncMock(return_value="sqlite")), \
         patch.object(job_queue, "_requeue_stale_running", requeue), \
         patch.object(job_queue, "_POLL_INTERVAL_S", 0.01), \
         patch.object(job_queue, "_claim_batch", claim):
        task = asyncio.create_task(job_queue.dispatcher_loop(stop))
        await asyncio.sleep(0.3)
        stop.set()
        await asyncio.wait_for(task, timeout=5)
    assert claim.await_count > 5
    assert requeue.await_count == 1       # retried on its own backoff, not every tick


async def test_failing_stale_requeue_is_retried_after_its_backoff():
    stop = asyncio.Event()
    requeue = AsyncMock(side_effect=[RuntimeError("blip"), None])
    with patch.object(job_queue, "_dialect_name", AsyncMock(return_value="sqlite")), \
         patch.object(job_queue, "_requeue_stale_running", requeue), \
         patch.object(job_queue, "_POLL_INTERVAL_S", 0.05), \
         patch.object(job_queue, "_claim_batch", AsyncMock(return_value=[])):
        task = asyncio.create_task(job_queue.dispatcher_loop(stop))
        await asyncio.sleep(1.4)          # first backoff is 1 s
        stop.set()
        await asyncio.wait_for(task, timeout=5)
    assert requeue.await_count == 2


async def test_failing_purge_stops_neither_the_other_purges_nor_claiming():
    stop = asyncio.Event()

    async def no_listener(wake, stop_event):
        await stop_event.wait()

    logs, speech = AsyncMock(), AsyncMock()
    claim = AsyncMock(return_value=[])
    with patch.object(job_queue, "_dialect_name", AsyncMock(return_value="postgresql")), \
         patch.object(job_queue, "_listen_for_jobs", no_listener), \
         patch.object(job_queue, "_requeue_stale_running", AsyncMock()), \
         patch.object(job_queue, "purge_finished_jobs", AsyncMock(side_effect=RuntimeError("x"))), \
         patch.object(job_queue.speech_jobs, "_purge_speech_audio", speech), \
         patch.object(job_queue, "purge_old_logs", logs), \
         patch.object(job_queue, "_claim_batch", claim):
        task = asyncio.create_task(job_queue.dispatcher_loop(stop))
        await asyncio.sleep(0.1)
        stop.set()
        await asyncio.wait_for(task, timeout=5)
    speech.assert_awaited_once()
    logs.assert_awaited_once()
    claim.assert_awaited()


# ─── shutdown during a paid provider call counts towards the death cap ────────


@pytest.fixture
def no_ledger(monkeypatch):
    """run_attempt without crypto and ledger writes; only the send marker is under test."""
    from aibroker.services import attempt as att

    monkeypatch.setattr(att, "decrypt", lambda token: "plain")
    monkeypatch.setattr(att, "record_usage", AsyncMock(return_value=1))


async def _attempt(call, *, tier: str = "paid", media_dispatch=None):
    """One real run_attempt on a made-up key (no reservation, no penalty)."""
    from types import SimpleNamespace

    from aibroker.services.attempt import Attempt, run_attempt

    return await run_attempt(Attempt(
        key=SimpleNamespace(id=4, label="k4", tier=tier, provider="groq", token_encrypted="x"),
        project=SimpleNamespace(id=1, name="p"), provider="groq", model="groq/m",
        capability="image", workflow=None, call=call, reserve=False, penalize=False,
        note_affinity=False, media_dispatch=media_dispatch))


async def _hang(_plain: str = ""):
    await asyncio.Event().wait()


async def _interrupt(job_id: int, run, *, capability: str = "image", deaths: int = 0,
                     cancel_requested: bool = False, request: dict | None = None) -> DeepJobRow:
    """Claim a job, let `run` get as far as it blocks, shut the dispatcher down."""
    pid = await _make_project(["llm:chat"])
    started = datetime(2026, 10, 13, 10, 0, 0, job_id % 1_000_000)
    async with get_session() as s:
        s.add(DeepJobRow(
            id=job_id, project_id=pid, capability=capability, status="running", retry_count=3,
            worker_deaths=deaths, cancel_requested=cancel_requested, started_at=started,
            request=request or {}))
    reached = asyncio.Event()

    async def execute(_row):
        await run(reached)

    job_queue._CLAIMED.clear()
    with patch.object(job_queue, "_execute", execute):
        task = asyncio.create_task(
            job_queue._execute_guarded(DeepJobRow(id=job_id, started_at=started)))
        await asyncio.wait_for(reached.wait(), timeout=5)
        await job_queue._shutdown_inflight({task}, grace_s=0.01)
    assert not job_queue._CLAIMED
    return await _row(job_id)


async def _in_paid_call(reached, **kw):
    async def call(_plain):
        reached.set()
        await _hang()

    await _attempt(call, **kw)


async def test_shutdown_during_paid_call_counts_a_death(no_ledger):
    row = await _interrupt(971001, _in_paid_call)
    assert row.status == "pending" and row.started_at is None and row.run_after is not None
    assert (row.worker_deaths, row.retry_count) == (1, 3)


async def test_shutdown_sees_a_call_made_in_a_child_task(no_ledger):
    """The deep-call backstop wraps the walk in wait_for, i.e. possibly another task."""
    async def run(reached):
        await asyncio.create_task(_in_paid_call(reached))

    assert (await _interrupt(971002, run)).worker_deaths == 1


async def test_shutdown_after_an_answered_paid_call_counts_a_death(no_ledger):
    async def answer(_plain):
        return "t", {"cost_usd": 0.1}

    async def run(reached):
        await _attempt(answer)
        reached.set()                    # interrupted before the result was stored
        await _hang()

    assert (await _interrupt(971003, run)).worker_deaths == 1


async def test_shutdown_during_free_call_is_not_counted(no_ledger):
    row = await _interrupt(971004, lambda reached: _in_paid_call(reached, tier="free"))
    assert (row.status, row.worker_deaths) == ("pending", 0)


async def test_shutdown_after_a_failed_paid_attempt_is_not_counted(no_ledger):
    async def refuse(_plain):
        raise RuntimeError("503")

    async def run(reached):
        await _attempt(refuse)
        await _in_paid_call(reached, tier="free")

    assert (await _interrupt(971005, run)).worker_deaths == 0


async def test_shutdown_during_media_dispatch_call_is_left_to_the_receipt_rules(no_ledger):
    from types import SimpleNamespace

    dispatch = SimpleNamespace(bind=lambda *a: None, started=AsyncMock(return_value=False))
    row = await _interrupt(971006, lambda reached: _in_paid_call(reached, media_dispatch=dispatch))
    assert (row.status, row.worker_deaths) == ("pending", 0)


@pytest.mark.parametrize(("job_id", "capability", "deaths", "status"), [
    (971010, "image", 1, "pending"), (971011, "image", 2, "error"),
    (971012, "transcription", 2, "error"),
    (971013, "chat:fast", job_queue._MAX_RETRIES - 1, "pending"),
    (971014, "chat:fast", job_queue._MAX_RETRIES, "error"),
])
async def test_paid_interruptions_stop_at_the_capability_cap(no_ledger, job_id, capability,
                                                             deaths, status):
    row = await _interrupt(job_id, _in_paid_call, capability=capability, deaths=deaths,
                           request={AUDIO_FIELD: "YWJj", "keep": 1})
    assert (row.status, row.worker_deaths, row.retry_count) == (status, deaths + 1, 3)
    assert (row.completed_at is not None) == (status == "error")
    if status == "error":
        assert row.error_message == "gave up after repeated interruptions of a paid call"
        assert not row.request.get(AUDIO_FIELD) and row.request["keep"] == 1


async def test_paid_interruption_past_cap_leaves_a_cancelled_job_to_be_cancelled(no_ledger):
    row = await _interrupt(971015, _in_paid_call, deaths=2, cancel_requested=True)
    assert (row.status, row.worker_deaths) == ("pending", 3)


# ─── a timed-out call keeps the paid mark ───


async def _timed_out_call(_plain):
    from aibroker.providers.gemini_image import ImageTimedOut

    raise ImageTimedOut("gemini-image gave up after 180s")


@pytest.mark.parametrize(("job_id", "tier", "deaths"), [(972010, "paid", 1), (972011, "free", 0)])
async def test_shutdown_after_a_timed_out_call_counts_it_if_it_was_paid(no_ledger, job_id, tier,
                                                                        deaths):
    async def run(reached):
        await _attempt(_timed_out_call, tier=tier)
        reached.set()                          # interrupted before the requeue was written
        await _hang()

    assert (await _interrupt(job_id, run)).worker_deaths == deaths
