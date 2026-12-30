"""Agent runs C2: executor (timeouts, cancel, workspace, files, model, usage), session lock,
dedicated worker lane. Everything runs against FakeAgentCLI - no CLI, no network."""
from __future__ import annotations

import asyncio
import base64
import inspect
import os
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import insert, select, update

from aibroker.agent import events as ev
from aibroker.agent import worker
from aibroker.agent.adapter import ModelInfo
from aibroker.agent.constants import AGENT_SCOPE
from aibroker.agent.executor import ExecConfig, execute_run
from aibroker.agent.fake import FakeAgentCLI
from aibroker.agent.lock import acquire_lease, owner_key, session_lock
from aibroker.agent.registry import clear_adapters, register_adapter
from aibroker.agent.runs import (
    RunConflict,
    append_event,
    cancel_run,
    create_run,
    get_run,
    list_events,
)
from aibroker.agent.workspace import collect_files, create_workspace
from aibroker.auth import generate_project_key, hash_project_key
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AgentRunRow, AgentSessionLeaseRow, DeepJobRow, ProjectRow

_PID = [9000]


@pytest.fixture(autouse=True)
def _adapters(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_SUBSCRIPTION_CODEX_ENABLED", True)
    clear_adapters()
    yield
    clear_adapters()


@pytest.fixture
def cfg(tmp_path):
    return ExecConfig(workspace_root=str(tmp_path / "ws"), cancel_poll_s=0.05,
                      cancel_grace_s=1.0, file_max_bytes=100, files_total_bytes=150,
                      files_max_count=3, files_ttl_s=3600, env={},
                      paid_continuation_verified_off=True,
                      codex_paid_continuation_verified_off=True)


async def _project() -> int:
    _PID[0] += 1
    plain = generate_project_key()
    async with get_session() as s:
        await s.execute(insert(ProjectRow).values(
            id=_PID[0], name=f"aw_{_PID[0]}", project_key_hash=hash_project_key(plain),
            project_key_prefix=plain[:12], allowed_scopes=[AGENT_SCOPE], is_active=True, notes=""))
    return _PID[0]


async def _run(pid=None, *, cap="agent:codex", wall=30, idle=30, model=None, session_id=None,
               task="T", account="acc", **kw) -> int:
    pid = pid or await _project()
    rid, _ = await create_run(
        project=SimpleNamespace(id=pid), capability=cap, prompt="p", task_id=task,
        account_id=account, session_id=session_id, idempotency_key=None,
        wall_timeout_s=wall, idle_timeout_s=idle, allowed_tools=[], model=model, **kw)
    async with get_session() as s:
        job = await s.get(DeepJobRow, rid)
        job.status = "running"
    return rid


async def _types(rid):
    return [e.type for e in await list_events(rid)]


async def _row(rid):
    async with get_session() as s:
        return await s.get(AgentRunRow, rid), await s.get(DeepJobRow, rid)


def _use(fake, cap="agent:codex"):
    register_adapter(cap, lambda: fake)
    return fake


OK = [ev.SessionAssigned(session_id="S1"), ev.MessageDelta(text="hi"),
      ev.Usage(input_tokens=10, output_tokens=5, turns=1),
      ev.Usage(input_tokens=2, output_tokens=1, turns=1),
      ev.RunCompleted(final_text="done")]


# --- happy path, usage, billing separation -----------------------------------


async def test_run_completes_with_ordered_events_and_usage_without_cost(cfg):
    rid = await _run()
    _use(FakeAgentCLI(list(OK)))
    assert await execute_run(rid, cfg) == "completed"
    assert await _types(rid) == ["run.started", "billing.attested", "session.assigned", "message.delta",
                                 "usage", "usage", "run.completed"]
    run, job = await _row(rid)
    assert (run.session_id, job.status, job.result_text) == ("S1", "done", "done")
    assert (run.usage_input_tokens, run.usage_output_tokens, run.usage_turns) == (12, 6, 2)
    assert run.usage_source == "cli_reported" and run.cost_usd is None


async def test_usage_event_names_the_account_and_only_the_model_that_answered(cfg):
    def seen(model, kind="response"):
        return ev.ModelObserved(model=model, kind=kind, source="test")

    rid = await _run(model="requested")
    _use(FakeAgentCLI([
        seen("configured", "thread_config"), ev.Usage(input_tokens=1),
        seen("model-a"), seen("model-a"),
        ev.Usage(input_tokens=2, cache_read_tokens=9, cache_write_tokens=30, cache_in_input=False),
        seen("model-a"), seen("model-b"), ev.Usage(input_tokens=3),
        ev.RunCompleted(final_text="done")]))
    assert await execute_run(rid, cfg) == "completed"
    spent = [e.payload for e in await list_events(rid) if e.type == "usage"]
    assert [(p["model"], p["account_id"]) for p in spent] == [(None, "acc"), ("model-a", "acc"), (None, "acc")]
    assert (spent[1]["cache_write_tokens"], spent[1]["cache_in_input"]) == (30, False)
    run, _ = await _row(rid)
    assert (run.usage_input_tokens, run.usage_cache_read_tokens) == (6, 9)      # the old counts keep their meaning


async def test_run_without_usage_has_null_usage_source(cfg):
    rid = await _run()
    _use(FakeAgentCLI([ev.RunCompleted(final_text="x")]))
    await execute_run(rid, cfg)
    run, _ = await _row(rid)
    assert run.usage_source is None and run.cost_usd is None


async def test_usage_is_not_written_to_the_api_usage_log(cfg):
    from aibroker.db.models import UsageLogRow
    rid = await _run()
    _use(FakeAgentCLI(list(OK)))
    await execute_run(rid, cfg)
    async with get_session() as s:
        assert (await s.execute(select(UsageLogRow))).first() is None


# --- failure modes ------------------------------------------------------------


async def test_no_adapter_registered_fails_adapter_unavailable(cfg):
    rid = await _run()
    assert await execute_run(rid, cfg) == "failed"
    _, job = await _row(rid)
    assert job.error_message.startswith("adapter_unavailable")


async def test_adapter_crash_and_missing_terminal_are_failed_runs(cfg):
    a, b = await _run(task="a"), await _run(task="b")
    _use(FakeAgentCLI([ev.MessageDelta(text="x"), ("raise", "kaput")]))
    assert await execute_run(a, cfg) == "failed"
    _use(FakeAgentCLI([ev.MessageDelta(text="x")]))
    assert await execute_run(b, cfg) == "failed"
    assert (await _row(a))[1].error_message.startswith("adapter_error: kaput")
    assert (await _row(b))[1].error_message.startswith("no_terminal_event")


# --- timeouts and cancel -------------------------------------------------------


async def test_wall_timeout_cancels_adapter_and_ends_timed_out(cfg):
    rid = await _run(wall=0.3, idle=30)
    fake = _use(FakeAgentCLI([ev.MessageDelta(text="a"), ("hang",)]))
    assert await execute_run(rid, cfg) == "timed_out"
    assert fake.cancel_calls == 1
    last = (await list_events(rid))[-1]
    assert last.type == "run.timed_out" and last.payload["limit"] == "wall"


async def test_idle_timeout_when_no_events_arrive(cfg):
    rid = await _run(wall=30, idle=0.3)
    fake = _use(FakeAgentCLI([("hang",)]))
    assert await execute_run(rid, cfg) == "timed_out"
    assert (await list_events(rid))[-1].payload["limit"] == "idle" and fake.cancel_calls == 1


async def test_events_keep_idle_timer_alive(cfg):
    rid = await _run(wall=30, idle=0.4)
    script = []
    for _ in range(4):
        script += [("sleep", 0.2), ev.MessageDelta(text="tick")]
    _use(FakeAgentCLI(script + [ev.RunCompleted(final_text="ok")]))
    assert await execute_run(rid, cfg) == "completed"


async def test_cancel_flag_stops_a_running_run(cfg):
    rid = await _run()
    fake = _use(FakeAgentCLI([ev.MessageDelta(text="a"), ("hang",)]))
    task = asyncio.create_task(execute_run(rid, cfg))
    await asyncio.sleep(0.2)
    res = await cancel_run(rid, (await _row(rid))[0].project_id)
    assert res[0].cancel_requested is True
    assert await asyncio.wait_for(task, 5) == "cancelled"
    assert fake.cancel_calls == 1 and (await _types(rid))[-1] == "run.cancelled"
    assert (await _row(rid))[1].status == "cancelled"


async def test_cancel_before_start_never_starts_the_adapter(cfg):
    rid = await _run()
    fake = _use(FakeAgentCLI(list(OK)))
    async with get_session() as s:
        (await s.get(AgentRunRow, rid)).cancel_requested = True
    assert await execute_run(rid, cfg) == "cancelled"
    assert fake.started is None


async def test_finished_run_is_not_executed_twice(cfg):
    rid = await _run()
    _use(FakeAgentCLI(list(OK)))
    await execute_run(rid, cfg)
    fake2 = _use(FakeAgentCLI(list(OK)))
    assert await execute_run(rid, cfg) == "completed" and fake2.started is None


# --- workspace -----------------------------------------------------------------


async def test_workspace_is_per_run_private_and_removed_afterwards(cfg):
    seen = []

    class Spy(FakeAgentCLI):
        async def start(self, run):
            seen.append(run.workspace)
            assert os.path.isdir(run.workspace)
            if os.name == "posix":
                assert oct(os.stat(run.workspace).st_mode & 0o777) == "0o700"
            async for e in super().start(run):
                yield e

    a, b = await _run(task="a"), await _run(task="b")
    register_adapter("agent:codex", lambda: Spy([("write", "f.txt", "1"),
                                                 ev.RunCompleted(final_text="")]))
    await execute_run(a, cfg)
    await execute_run(b, cfg)
    assert len(set(seen)) == 2 and all(f"run-{r}" in p for r, p in zip((a, b), seen, strict=True))
    assert not any(os.path.exists(p) for p in seen)


async def test_workspace_removed_even_when_run_fails(cfg):
    rid = await _run()
    fake = _use(FakeAgentCLI([("write", "x", "1"), ("raise", "boom")]))
    await execute_run(rid, cfg)
    assert not os.path.exists(fake.started.workspace)


# --- files ---------------------------------------------------------------------


async def test_file_changed_files_are_returned_with_content(cfg):
    rid = await _run()
    _use(FakeAgentCLI([("write", "out/a.txt", "hello"),
                       ev.FileChanged(path="out/a.txt", action="created"),
                       ev.RunCompleted(final_text="ok")]))
    await execute_run(rid, cfg)
    (f,) = (await _row(rid))[1].result_meta["files"]
    assert f["path"] == "out/a.txt" and base64.b64decode(f["content_b64"]) == b"hello"
    assert f["expires_at"] and f["skipped"] is None


def test_collect_files_caps_unsafe_paths_and_symlinks(tmp_path):
    ws = create_workspace(str(tmp_path / "root"), 1)
    (tmp_path / "secret.txt").write_text("top secret")
    Path(ws, "big.bin").write_bytes(b"x" * 101)
    for n, size in (("a", 60), ("b", 60), ("c", 10), ("d", 1)):
        Path(ws, n).write_bytes(b"y" * size)
    try:
        os.symlink(tmp_path / "secret.txt", os.path.join(ws, "link.txt"))
        has_link = True
    except (OSError, NotImplementedError):
        has_link = False
    paths = ["big.bin", "a", "b", "c", "d", "../secret.txt", "/etc/passwd", "nope"]
    if has_link:
        paths.append("link.txt")
    got = {f.path: f for f in collect_files(ws, paths, max_bytes=100, total_bytes=150,
                                            max_count=5, ttl_s=60)}
    assert got["big.bin"].skipped == "too_large" and got["big.bin"].content_b64 is None
    assert got["a"].content_b64 and got["b"].content_b64
    assert got["c"].skipped == "cap_reached" or got["c"].content_b64   # total 150: 60+60+10
    assert got["../secret.txt"].skipped == "unsafe_path_or_missing"
    assert "/etc/passwd" not in got       # absolute and outside the workspace: dropped, not listed
    assert got["nope"].skipped == "unsafe_path_or_missing"
    if has_link:
        assert got["link.txt"].skipped == "unsafe_path_or_missing"
    assert sum(1 for f in got.values() if f.content_b64) <= 5


def test_collect_files_count_cap(tmp_path):
    ws = create_workspace(str(tmp_path), 2)
    for i in range(4):
        Path(ws, f"f{i}").write_text("x")
    out = collect_files(ws, [f"f{i}" for i in range(4)], max_bytes=10, total_bytes=100,
                        max_count=2, ttl_s=60)
    assert [f.skipped for f in out] == [None, None, "cap_reached", "cap_reached"]


async def test_expired_file_content_is_not_served(cfg):
    from httpx import ASGITransport, AsyncClient

    from aibroker.main import app
    pid = await _project()
    plain = generate_project_key()
    async with get_session() as s:
        (await s.get(ProjectRow, pid)).project_key_hash = hash_project_key(plain)
    rid = await _run(pid)
    await append_event(rid, ev.RunCompleted(final_text="x", files=[
        ev.FileRef(path="a", size=1, content_b64="eA==", expires_at="2000-01-01T00:00:00+00:00")]))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get(f"/v1/agent/runs/{rid}", headers={"X-Project-Key": plain})
    f = r.json()["files"][0]
    assert f["expired"] is True and f["content_b64"] is None and f["path"] == "a"


# --- model: exact id, never substituted -----------------------------------------


async def test_explicit_model_reaches_adapter_unchanged(cfg):
    rid = await _run(model="gpt-5.1-codex")
    fake = _use(FakeAgentCLI([ev.RunCompleted()], models=[ModelInfo("gpt-5.1-codex")]))
    assert await execute_run(rid, cfg) == "completed"
    assert fake.started.model == "gpt-5.1-codex"
    assert (await _row(rid))[0].model == "gpt-5.1-codex"


async def test_model_missing_from_cli_catalog_fails_without_starting(cfg):
    rid = await _run(model="claude-opus-9")
    fake = _use(FakeAgentCLI([ev.RunCompleted()], models=[ModelInfo("claude-sonnet-5")]))
    assert await execute_run(rid, cfg) == "failed"
    assert fake.started is None
    assert (await _row(rid))[1].error_message.startswith("model_unavailable")


async def test_catalog_unavailable_passes_exact_id_and_latest_only_if_asked(cfg):
    a, b, c = await _run(model="m-1", task="a"), await _run(model="latest", task="b"), \
        await _run(task="c")
    for rid, want in ((a, "m-1"), (b, "latest"), (c, None)):
        fake = _use(FakeAgentCLI([ev.RunCompleted()], models=None))
        await execute_run(rid, cfg)
        assert fake.started.model == want


# --- resume + session lock ------------------------------------------------------


async def test_resume_passes_exact_session_id_to_adapter(cfg):
    pid = await _project()
    first = await _run(pid, account="acc")
    _use(FakeAgentCLI([ev.SessionAssigned(session_id="S9"), ev.RunCompleted()]))
    await execute_run(first, cfg)
    second = await _run(pid, account="acc", session_id="S9", task="T2")
    fake = _use(FakeAgentCLI([ev.RunCompleted()]))
    await execute_run(second, cfg)
    assert fake.started.session_id == "S9"
    assert (await list_events(second))[0].payload["resumed_session_id"] == "S9"


async def test_session_lock_is_exclusive_per_account_and_session():
    async with session_lock("a", "s") as one:
        assert one is not None
        async with session_lock("a", "s") as two:
            assert two is None
        async with session_lock("a", "other") as three, session_lock("b", "s") as four:
            assert three is not None and four is not None
    async with session_lock("a", "s") as again:
        assert again is not None


async def test_resume_run_is_requeued_not_failed_while_session_is_locked(cfg):
    pid = await _project()
    first = await _run(pid)
    _use(FakeAgentCLI([ev.SessionAssigned(session_id="SL"), ev.RunCompleted()]))
    await execute_run(first, cfg)
    second = await _run(pid, session_id="SL", task="T2")
    fake = _use(FakeAgentCLI([ev.RunCompleted()]))
    async with session_lock("acc", "SL"):
        assert await execute_run(second, cfg) is None
    run, job = await _row(second)
    assert job.status == "pending" and job.retry_count == 1 and job.run_after is not None
    assert run.outcome is None and fake.started is None


async def test_session_lock_holder_blocks_second_run_end_to_end(cfg):
    """Two real runs on one session: the second never overlaps the first."""
    pid = await _project()
    first = await _run(pid)
    _use(FakeAgentCLI([ev.SessionAssigned(session_id="SE"), ev.RunCompleted()]))
    await execute_run(first, cfg)
    r1 = await _run(pid, session_id="SE", task="T2")
    gate = FakeAgentCLI([("hang",)])
    _use(gate)
    t1 = asyncio.create_task(execute_run(r1, cfg))
    async def first_started():
        while gate.started is None:
            await asyncio.sleep(0.01)
    await asyncio.wait_for(first_started(), 5)
    r2 = await _run(pid, session_id="SE", task="T3")
    assert await execute_run(r2, cfg) is None          # blocked while r1 holds the session
    await gate.cancel()
    await asyncio.wait_for(t1, 5)


# --- worker lane -----------------------------------------------------------------


def _settings(**over):
    base = {"AGENT_CONCURRENCY_CODEX": 1, "AGENT_CONCURRENCY_CLAUDE": 1,
            "AGENT_WORKER_CAPABILITIES": "agent:claude,agent:codex",
            "AGENT_ACCOUNT_ID": ""}
    base.update(over)
    return SimpleNamespace(**base)


async def _pending(pid, cap, task):
    rid, _ = await create_run(
        project=SimpleNamespace(id=pid), capability=cap, prompt="p", task_id=task,
        account_id="acc", session_id=None, idempotency_key=None, wall_timeout_s=30,
        idle_timeout_s=30, allowed_tools=[])
    return rid


async def test_shared_pool_counts_each_running_job_once_and_keeps_interactive_room(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_POOL_SLOTS", 3)
    monkeypatch.setattr(get_settings(), "AGENT_INTERACTIVE_RESERVE", 1)
    pid = await _project()
    async with get_session() as s:
        s.add(DeepJobRow(id=987012, project_id=pid, capability="chat:fast", status="running",
                         request={"messages": []}))
    await _run(pid, cap="agent:claude", task="running")
    batch = [await _pending(pid, "agent:codex", f"batch{i}") for i in range(3)]
    assert len(await worker.claim_for_lane("agent:codex", 3, 3)) == 1
    assert await worker.claim_agent_runs("agent:codex", 3) == []
    urgent = await _pending(pid, "agent:opencode", "urgent")
    async with get_session() as s:
        await s.execute(update(DeepJobRow).where(DeepJobRow.id == urgent).values(priority=0))
    assert await worker.claim_agent_runs("agent:opencode", 1) == [urgent]
    assert await worker.claim_agent_runs("agent:codex", 3, interactive_only=True) == []
    await worker._unclaim([urgent])
    assert await worker.claim_agent_runs("agent:opencode", 1) == [urgent]
    assert sum([(await _row(i))[1].status == "pending" for i in batch]) == 2


async def test_shared_single_slot_reopens_after_release(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_POOL_SLOTS", 1)
    pid = await _project()
    a = await _pending(pid, "agent:codex", "a")
    b = await _pending(pid, "agent:claude", "b")
    assert await worker.claim_agent_runs("agent:codex", 1) == [a]
    assert await worker.claim_agent_runs("agent:claude", 1) == []
    await worker._unclaim([a])
    assert await worker.claim_agent_runs("agent:claude", 1) == [b]


async def test_shared_slot_serializes_postgres_claims(monkeypatch):
    async with get_session() as s:
        if s.get_bind().dialect.name != "postgresql":
            pytest.skip("concurrent claims require PostgreSQL")
    monkeypatch.setattr(get_settings(), "AGENT_POOL_SLOTS", 1)
    pid = await _project()
    caps = ("agent:codex", "agent:claude", "agent:opencode")
    for cap in caps:
        await _pending(pid, cap, cap)
    results = await asyncio.gather(*(worker.claim_agent_runs(cap, 1) for cap in caps))
    assert sum(map(len, results)) == 1


async def test_claim_respects_per_capability_concurrency_and_lane(monkeypatch):
    monkeypatch.setattr(worker, "get_settings", lambda: _settings())
    pid = await _project()
    codex = [await _pending(pid, "agent:codex", f"t{i}") for i in range(3)]
    claude = await _pending(pid, "agent:claude", "c")
    chat_id = 777
    async with get_session() as s:
        s.add(DeepJobRow(id=chat_id, project_id=pid, capability="chat:fast", status="pending",
                         request={"messages": []}))
    assert worker.concurrency_for("agent:codex") == 1
    assert await worker.claim_agent_runs("agent:codex", worker.concurrency_for("agent:codex")) \
        == [codex[0]]
    assert await worker.claim_agent_runs("agent:claude", 5) == [claude]
    async with get_session() as s:
        assert (await s.get(DeepJobRow, chat_id)).status == "pending"   # LLM job untouched
        assert (await s.get(DeepJobRow, codex[1])).status == "pending"
    assert await worker.claim_agent_runs("agent:codex", 0) == []


async def test_agent_slots_are_independent_of_llm_concurrency(monkeypatch):
    from aibroker.services import job_queue
    monkeypatch.setattr(worker, "get_settings", lambda: _settings(AGENT_CONCURRENCY_CODEX=2))
    assert worker.concurrency_for("agent:codex") == 2
    assert worker.concurrency_for("agent:codex") != job_queue._MAX_CONCURRENCY


async def test_claim_skips_backoff_and_drain_runs_to_completion(monkeypatch, cfg):
    monkeypatch.setattr(worker, "get_settings", lambda: _settings())
    pid = await _project()
    waiting = await _pending(pid, "agent:codex", "w")
    ready = await _pending(pid, "agent:claude", "r")
    async with get_session() as s:
        from aibroker.agent.runs import _now
        (await s.get(DeepJobRow, waiting)).run_after = _now() + timedelta(seconds=60)
    register_adapter("agent:codex", lambda: FakeAgentCLI([ev.RunCompleted(final_text="a")]))
    register_adapter("agent:claude", lambda: FakeAgentCLI([ev.RunCompleted(final_text="b")]))
    assert await worker.drain_agent_once(cfg) == 1
    assert (await get_run(ready, (await _row(ready))[0].project_id))[1].result_text == "b"
    assert (await _row(waiting))[1].status == "pending"


async def test_stale_running_agent_run_is_failed_not_requeued(monkeypatch):
    pid = await _project()
    rid = await _pending(pid, "agent:codex", "s")
    from aibroker.agent.runs import _now
    async with get_session() as s:
        job = await s.get(DeepJobRow, rid)
        job.status = "running"
        job.started_at = _now() - timedelta(seconds=30 + worker.STALE_GRACE_S + 5)
    assert await worker.fail_stale_agent_runs() == 1
    run, job = await _row(rid)
    assert run.outcome == "failed" and job.error_message.startswith("worker_lost")
    assert await worker.fail_stale_agent_runs() == 0


async def test_fresh_running_agent_run_is_left_alone():
    pid = await _project()
    rid = await _pending(pid, "agent:codex", "f")
    from aibroker.agent.runs import _now
    async with get_session() as s:
        job = await s.get(DeepJobRow, rid)
        job.status = "running"
        job.started_at = _now()
    assert await worker.fail_stale_agent_runs() == 0


@pytest.mark.skipif("sqlite" in os.environ.get("DATABASE_URL", ""),
                    reason="FOR UPDATE SKIP LOCKED needs Postgres")
async def test_concurrent_claims_never_double_claim_a_run():
    pid = await _project()
    rid = await _pending(pid, "agent:codex", "one")
    got = await asyncio.gather(*(worker.claim_agent_runs("agent:codex", 1) for _ in range(4)))
    assert sorted(i for ids in got for i in ids) == [rid]


async def test_stale_scan_reads_only_the_deadline_columns_and_defaults_the_timeout():
    """fail_stale_agent_runs selects id/started_at/wall_timeout_s, not whole rows with their
    request JSON; a missing wall_timeout_s still means the 1800 s default."""
    from unittest.mock import AsyncMock, patch

    from sqlalchemy import event as sa_event

    from aibroker.agent.runs import _now
    from aibroker.db import engine as engine_mod
    pid = await _project()
    started = _now() - timedelta(seconds=1800 + worker.STALE_GRACE_S + 5)
    default, long_wall, fresh = [await _run(pid, task=task) for task in ("default", "long", "fresh")]
    async with get_session() as s:
        for jid, req, at in ((default, {}, started), (long_wall, {"wall_timeout_s": 7200}, started),
                             (fresh, {}, _now())):
            job = await s.get(DeepJobRow, jid)
            job.request, job.started_at = req, at
        # A queue row without an agent run has no attempt to close.
        s.add(DeepJobRow(id=987004, project_id=pid, capability="agent:codex", status="running",
                         request={}, started_at=started))
    seen: list[str] = []

    def record(conn, cursor, statement, *a):
        seen.append(statement)

    sync_engine = engine_mod._engine.sync_engine
    sa_event.listen(sync_engine, "before_cursor_execute", record)
    try:
        with patch.object(worker, "append_event", AsyncMock(return_value=1)) as append:
            assert await worker.fail_stale_agent_runs() == 1
    finally:
        sa_event.remove(sync_engine, "before_cursor_execute", record)
    assert [c.args[0] for c in append.await_args_list] == [default]
    # The scan covers every running job; settling one abandoned run may read its own row by id.
    scan = [q for q in seen if "FROM deep_jobs" in q and "wall_timeout_s" in q or "agent_runs.account_id \nFROM deep_jobs" in q]
    import re
    # the request column may appear only as a JSON path (JSON_EXTRACT(request, ?) / request -> $n)
    select_lists = [re.sub(r"deep_jobs\.request(?=, \?| ->)", "", q.split("FROM")[0]) for q in scan]
    assert scan and not any("deep_jobs.request" in sl or "result_meta" in sl for sl in select_lists)


def _worker_loop_env(stack, claim, guarded, stale, expire, unclaimed):
    for name, repl in (
            ("worker_capabilities", lambda: ("agent:codex",)),
            ("worker_image_problem", lambda **_: None),
            ("register_real_adapters", lambda caps: None),
            ("exec_config_from_settings", lambda: SimpleNamespace(workspace_root="/w")),
            ("concurrency_for", lambda cap: 1),
            ("get_settings", lambda: SimpleNamespace(AGENT_ACCOUNT_ID="a",
                                                         AGENT_INTERACTIVE_RESERVE=1)),
            ("claim_agent_runs", claim), ("_guarded", guarded),
            ("fail_stale_agent_runs", stale), ("expire_overdue_waiting", expire),
            ("fail_unclaimed_runs", unclaimed)):
        stack.enter_context(patch.object(worker, name, repl))


async def _run_worker_loop(*, cadence=None):
    from contextlib import ExitStack
    from unittest.mock import AsyncMock
    stop, release = asyncio.Event(), asyncio.Event()
    claims: list[int] = []

    async def claim(cap, free, *, interactive_only=False):
        claims.append(free)
        return [len(claims)] if free > 0 else []

    async def guarded(run_id, cfg):
        await release.wait()
        release.clear()

    sweeps = [AsyncMock(return_value=0) for _ in range(3)]
    with ExitStack() as stack:
        _worker_loop_env(stack, claim, guarded, *sweeps)
        if cadence is not None:
            stack.enter_context(patch.object(worker, "HOUSEKEEPING_EVERY_S", cadence))
        task = asyncio.create_task(worker.agent_worker_loop(stop))
        await asyncio.sleep(0.2)
        first_claims = list(claims)             # slot taken; loop parked on its 1 s wait
        release.set()                           # the run finishes
        await asyncio.sleep(0.3)                # < the 1 s tick: only the done-callback can wake it
        stop.set()
        release.set()
        await asyncio.wait_for(task, timeout=5)
    return first_claims, claims, sweeps


async def test_worker_loop_refills_a_finished_runs_slot_at_once_and_sweeps_once_per_cadence():
    first, claims, sweeps = await _run_worker_loop()
    assert first == [1]
    assert len(claims) >= 2, "a finished run waited for the next 1 s tick"
    # two claim ticks, ONE housekeeping pass (startup): the three sweeps share the cadence
    assert [m.await_count for m in sweeps] == [1, 1, 1]


async def test_worker_loop_housekeeping_runs_every_tick_when_the_cadence_is_zero():
    _, claims, sweeps = await _run_worker_loop(cadence=0.0)
    assert len(claims) >= 2 and all(m.await_count >= 2 for m in sweeps)


async def _sql_of_append(run_id: int, event) -> list[str]:
    from sqlalchemy import event as sa_event

    from aibroker.db import engine as engine_mod
    seen: list[str] = []

    def record(conn, cursor, statement, *a):
        seen.append(statement)

    sync_engine = engine_mod._engine.sync_engine
    sa_event.listen(sync_engine, "before_cursor_execute", record)
    try:
        await append_event(run_id, event)
    finally:
        sa_event.remove(sync_engine, "before_cursor_execute", record)
    return [q.split("FROM")[0] for q in seen if q.startswith("SELECT") and "FROM deep_jobs" in q]


async def test_append_event_loads_the_job_request_only_where_it_is_read():
    """message.delta reads no job; usage reads the job but not `request`; model.observed and
    terminal events (which read client_job / attachments) load it. The result is unchanged."""
    rid = await _run()
    assert await _sql_of_append(rid, ev.MessageDelta(text="hi")) == []
    usage = await _sql_of_append(rid, ev.Usage(total_tokens=7, reasoning_tokens=2))
    assert usage and not any("deep_jobs.request" in q for q in usage)
    observed = await _sql_of_append(rid, ev.ModelObserved(model="m", kind="response", source="s"))
    assert any("deep_jobs.request" in q for q in observed)
    done = await _sql_of_append(rid, ev.RunCompleted(final_text="ok"))
    assert any("deep_jobs.request" in q for q in done)
    run, job = await _row(rid)
    assert run.outcome == "completed" and job.status == "done" and job.result_text == "ok"
    assert job.result_meta["usage_observed"] == {"total_tokens": 7, "reasoning_tokens": 2}
    with pytest.raises(RunConflict):                      # fencing/conflict behaviour unchanged
        await append_event(rid, ev.MessageDelta(text="late"))


# --- shutdown (deploy) and runs whose executor is gone ----------------------


def _dedicated(monkeypatch, cfg, account: str, fake) -> None:
    """The real loop against the test database: one codex lane serving one login."""
    monkeypatch.setattr(worker, "worker_capabilities", lambda: ("agent:codex",))
    monkeypatch.setattr(worker, "worker_image_problem", lambda **_: None)
    monkeypatch.setattr(worker, "register_real_adapters", lambda caps: None)
    monkeypatch.setattr(worker, "exec_config_from_settings", lambda: cfg)
    monkeypatch.setattr(get_settings(), "AGENT_ACCOUNT_ID", account)
    _use(fake)


async def _queued(account: str, **kw) -> int:
    """A run waiting for a worker (`_run` hands out runs already claimed)."""
    rid = await _run(account=account, **kw)
    async with get_session() as s:
        (await s.get(DeepJobRow, rid)).status = "pending"
    return rid


async def _claimed(account: str, **kw) -> int:
    """A run as a worker holds it after claiming: running, with its start time."""
    rid = await _run(account=account, **kw)
    async with get_session() as s:
        (await s.get(DeepJobRow, rid)).started_at = datetime.now(UTC).replace(tzinfo=None)
    return rid


async def _until(condition) -> None:
    for _ in range(250):
        if condition():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("timed out waiting")


async def _owner_leases(rid: int) -> list[AgentSessionLeaseRow]:
    async with get_session() as s:
        return list((await s.execute(select(AgentSessionLeaseRow).where(
            AgentSessionLeaseRow.run_id == rid,
            AgentSessionLeaseRow.session_id.startswith("__run__:", autoescape=True)))).scalars())


async def _expire_owner_lease(rid: int) -> None:
    """What the passing of the TTL does once nobody renews."""
    async with get_session() as s:
        await s.execute(update(AgentSessionLeaseRow).where(AgentSessionLeaseRow.run_id == rid)
                        .values(lease_until=datetime(2000, 1, 1)))


async def _stop_during_a_run(monkeypatch, cfg, account, fake, *, drain_s, client_job=None):
    """Start the worker, stop it as soon as the run is underway, return the run id."""
    _dedicated(monkeypatch, cfg, account, fake)
    stop, wake = asyncio.Event(), asyncio.Event()
    task = asyncio.create_task(worker.agent_worker_loop(stop, wake, drain_s=drain_s))
    await asyncio.sleep(0.2)
    rid = await _queued(account, client_job=client_job)
    wake.set()
    await _until(lambda: fake.started is not None)
    stop.set()
    await asyncio.wait_for(task, timeout=10)
    return rid


async def test_shutdown_lets_a_run_in_flight_finish(monkeypatch, cfg):
    fake = FakeAgentCLI([("sleep", 0.6), ev.RunCompleted(final_text="ok")])
    rid = await _stop_during_a_run(monkeypatch, cfg, "drain-ok", fake, drain_s=10)
    run, job = await _row(rid)
    assert (run.outcome, job.status) == ("completed", "done")
    assert await _owner_leases(rid) == []          # a clean end leaves no lease behind


async def test_past_the_drain_time_the_cli_is_stopped_and_nothing_terminal_is_written(
        monkeypatch, cfg):
    """No terminal status while the process that ran the CLI may still be alive: the lease is
    left to expire, and only then is the run failed. It never goes back to the queue."""
    fake = FakeAgentCLI([ev.MessageDelta(text="a"), ("hang",)])
    rid = await _stop_during_a_run(monkeypatch, cfg, "drain-over", fake, drain_s=0.2)
    run, job = await _row(rid)
    assert fake.cancel_calls >= 1
    assert (run.outcome, job.status) == (None, "running")
    assert len(await _owner_leases(rid)) == 1
    assert await worker.claim_agent_runs("agent:codex", 5) == []
    assert await worker.fail_abandoned_runs() == 0          # not expired yet

    await _expire_owner_lease(rid)
    assert await worker.fail_abandoned_runs() == 1
    run, job = await _row(rid)
    assert (run.outcome, job.status) == ("failed", "error")
    assert (await _types(rid))[-1] == "run.failed"
    assert await _owner_leases(rid) == [] and await worker.fail_abandoned_runs() == 0


async def test_a_subscription_first_job_cut_off_by_shutdown_goes_back_to_the_api(monkeypatch, cfg):
    """Vera's chat jobs: a deploy must not lose one. The cut-off run re-queues the original job."""
    client_job = {"subscription_first": True, "model": "codex-sub/gpt-6.1-sol",
                  "fallback_capability": "chat:fast",
                  "fallback_request": {"messages": [{"role": "user", "content": "hi"}]}}
    fake = FakeAgentCLI([("hang",)])
    rid = await _stop_during_a_run(monkeypatch, cfg, "drain-sf", fake, drain_s=0.2,
                                   client_job=client_job)
    await _expire_owner_lease(rid)
    assert await worker.fail_abandoned_runs() == 1
    _run_row, job = await _row(rid)
    assert (job.capability, job.status) == ("chat:fast", "pending")


async def test_a_live_executor_is_never_swept_whatever_its_account_is(cfg):
    """Ownership is the lease, not the account string: two runs of one login, one executing and
    one abandoned - only the abandoned one fails, with AGENT_ACCOUNT_ID empty or not."""
    live, dead = await _claimed("same-login"), await _claimed("same-login", task="dead")
    fake = _use(FakeAgentCLI([("hang",)]))
    running = asyncio.create_task(execute_run(live, cfg))
    await _until(lambda: fake.started is not None)
    async with get_session() as s:
        started = (await s.get(DeepJobRow, dead)).started_at
    assert await acquire_lease("same-login", owner_key(dead, started), dead, 0.01) is not None
    await asyncio.sleep(0.05)

    assert await worker.fail_abandoned_runs() == 1
    assert (await _row(dead))[1].status == "error"
    assert (await _row(live))[1].status == "running" and fake.cancel_calls == 0
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running


async def test_a_running_run_without_a_lease_is_left_to_the_deadline_reaper(cfg):
    rid = await _claimed("no-lease")
    assert await worker.fail_abandoned_runs() == 0
    assert (await _row(rid))[1].status == "running"


async def _past_deadline(rid: int) -> None:
    async with get_session() as s:
        job = await s.get(DeepJobRow, rid)
        job.started_at -= timedelta(seconds=float(job.request.get("wall_timeout_s", 1800)) + 3600)


async def test_the_deadline_reaper_never_ends_a_run_whose_lease_is_live(cfg):
    """Past its deadline AND still renewing its lease: the executor owns the outcome. Once the
    lease expires the same run is failed."""
    rid = await _claimed("overran")
    await _past_deadline(rid)
    async with get_session() as s:
        started = (await s.get(DeepJobRow, rid)).started_at
    assert await acquire_lease("overran", owner_key(rid, started), rid, 60) is not None

    assert await worker.fail_stale_agent_runs() == 0
    assert (await _row(rid))[1].status == "running"

    await _expire_owner_lease(rid)
    assert await worker.fail_stale_agent_runs() == 1
    assert (await _row(rid))[1].status == "error"
    assert await _owner_leases(rid) == []


async def test_the_deadline_reaper_still_ends_an_old_run_without_a_lease(cfg):
    rid = await _claimed("old-run")
    await _past_deadline(rid)
    assert await worker.fail_stale_agent_runs() == 1
    assert (await _row(rid))[1].status == "error"
    assert await _owner_leases(rid) == []


@pytest.mark.parametrize("sweep", ["deadline", "expired_owner"])
@pytest.mark.parametrize("replacement", ["new_attempt", "new_holder"])
async def test_sweep_preserves_the_executor_that_won_before_the_terminal_write(
        monkeypatch, sweep, replacement):
    account = "reaper-race"
    rid = await _claimed(account)
    if sweep == "deadline":
        await _past_deadline(rid)
    started_at = (await _row(rid))[1].started_at
    old_key = owner_key(rid, started_at)
    if sweep == "expired_owner":
        assert await acquire_lease(account, old_key, rid) is not None
        await _expire_owner_lease(rid)

    next_start = started_at + timedelta(seconds=1) if replacement == "new_attempt" else started_at
    live = None

    async def replace_before_append(run_id, event, *args, **kwargs):
        nonlocal live
        assert run_id == rid and live is None
        if replacement == "new_attempt":
            async with get_session() as s:
                (await s.get(DeepJobRow, rid)).started_at = next_start
        else:
            await _expire_owner_lease(rid)
        live = await acquire_lease(account, owner_key(rid, next_start), rid)
        assert live is not None
        return await append_event(run_id, event, *args, **kwargs)

    monkeypatch.setattr(worker, "append_event", replace_before_append)
    reap = worker.fail_stale_agent_runs if sweep == "deadline" else worker.fail_abandoned_runs
    assert await reap() == 0
    run, job = await _row(rid)
    assert (run.outcome, job.status, job.started_at) == (None, "running", next_start)
    assert await _types(rid) == []
    assert live is not None
    assert [(row.session_id, row.fence) for row in await _owner_leases(rid)] == [
        (live.session_id, live.fence)]


async def test_failed_terminal_insert_leaves_the_expired_lease_available_for_retry():
    from sqlalchemy import event as sa_event

    from aibroker.db import engine as engine_mod

    rid = await _claimed("retry-sweep")
    key = owner_key(rid, (await _row(rid))[1].started_at)
    original = await acquire_lease("retry-sweep", key, rid)
    assert original is not None
    await _expire_owner_lease(rid)

    def interrupt_insert(conn, cursor, statement, *args):
        if statement.startswith("INSERT INTO agent_run_events"):
            raise RuntimeError("synthetic event write failure")

    engine = engine_mod._engine.sync_engine
    sa_event.listen(engine, "before_cursor_execute", interrupt_insert)
    try:
        with pytest.raises(RuntimeError, match="synthetic event write failure"):
            await worker.fail_abandoned_runs()
    finally:
        sa_event.remove(engine, "before_cursor_execute", interrupt_insert)

    run, job = await _row(rid)
    assert (run.outcome, job.status) == (None, "running")
    assert await _types(rid) == []
    assert [row.fence for row in await _owner_leases(rid)] == [original.fence]
    assert await worker.fail_abandoned_runs() == 1
    assert await worker.fail_abandoned_runs() == 0
    assert await _types(rid) == ["run.failed"]
    assert await _owner_leases(rid) == []


async def test_losing_the_ownership_lease_stops_the_cli_and_writes_nothing(cfg):
    rid = await _claimed("lost-owner")
    fake = _use(FakeAgentCLI([("hang",)]))
    running = asyncio.create_task(execute_run(rid, replace(cfg, lease_heartbeat_s=0.05)))
    await _until(lambda: fake.started is not None)
    async with get_session() as s:                       # another process took the run over
        await s.execute(update(AgentSessionLeaseRow).where(AgentSessionLeaseRow.run_id == rid)
                        .values(fence=AgentSessionLeaseRow.fence + 1))
    assert await asyncio.wait_for(running, timeout=5) is None
    run, job = await _row(rid)
    assert fake.cancel_calls >= 1 and (run.outcome, job.status) == (None, "running")


def test_the_api_process_does_not_cancel_its_runs():
    assert inspect.signature(worker.agent_worker_loop).parameters["drain_s"].default is None


def test_the_grace_period_and_the_lease_outlive_the_drain():
    """The container must live past the drain, and the lease of a run cut off at the end of the
    drain must not expire before the container is killed."""
    s = get_settings()
    compose = (Path(__file__).resolve().parents[1] / "docker-compose.yml").read_text(encoding="utf-8")
    services = re.split(r"^  ([a-z0-9-]+):\n", compose, flags=re.M)
    blocks = dict(zip(services[1::2], services[2::2], strict=False))
    workers = [name for name in blocks if name.startswith("agent-worker")]
    assert len(workers) == 3
    for name in workers:
        grace = int(re.search(r"stop_grace_period: (\d+)s", blocks[name]).group(1))
        assert grace > s.AGENT_DRAIN_S, name
        margin = s.AGENT_SESSION_LEASE_TTL_S - s.AGENT_SESSION_LEASE_HEARTBEAT_S
        assert grace - s.AGENT_DRAIN_S < margin, name


@pytest.mark.parametrize(("ending", "publish_error"), [
    ("wall", None), ("wall", "workspace_publish_failed"),
    ("wall", "workspace_path_refused"), ("wall", "workspace_publish_unconfirmed"),
    ("idle", None), ("cancelled", None), ("failed", None), ("completed", None),
    ("shutdown", None), ("shutdown", "workspace_publish_failed"), ("cancel_flag", None),
    ("disk", None), ("shutdown_agent_git", None),
])
async def test_executor_saves_every_ending_before_terminal(cfg, monkeypatch, tmp_path,
                                                         ending, publish_error):
    from aibroker.agent import executor
    from aibroker.agent.executor_publish import PublishedBranch
    from aibroker.agent.run_workspace import RunWorkspace

    workspace = tmp_path / "project"
    workspace.mkdir()
    if ending == "shutdown_agent_git":
        monkeypatch.setattr(get_settings(), "AGENT_EXECUTOR_GIT", "agent-git")
    ready = ev.WorkspaceReady(project_key="aibroker", repo="owner/project",
                              head_sha="a" * 40, branch="master", fresh_clone=False)
    rid = await _run(wall=0.15 if ending == "wall" else 30,
                     idle=0.15 if ending == "idle" else 30)
    ws = RunWorkspace(str(workspace), project_key="aibroker", held=True, run_id=rid)
    monkeypatch.setattr(executor, "open_run_workspace", lambda *a, **kw: ws)

    async def prepare(*args, **kwargs):
        return ready

    async def test_env(*args, **kwargs):
        return None

    monkeypatch.setattr(executor, "prepare_run_workspace", prepare)
    monkeypatch.setattr(executor.executor_test_env, "prepare", test_env)
    monkeypatch.setattr(executor.executor_test_env, "guidance", lambda result, **kw: "")
    monkeypatch.setattr(executor, "workspace_problem", lambda *args: (
        ev.RunFailed(error_class="workspace_too_large") if ending == "disk" else None))
    monkeypatch.setattr(executor, "note_workspace_run", lambda *args: None)
    stream = executor._stream

    async def drive(*args, **kwargs):
        assert args[5] == args[4]   # executor idle limit always equals its wall limit
        if ending == "idle":
            args = (*args[:5], 0.15, *args[6:])
        return await stream(*args, **kwargs)

    monkeypatch.setattr(executor, "_stream", drive)
    marked = []
    monkeypatch.setattr(executor, "note_finished_run", lambda ws: marked.append(ws.run_id))
    terminal = {"cancelled": ev.RunCancelled(), "failed": ev.RunFailed(error_class="test"),
                "completed": ev.RunCompleted(final_text="done"),
                "disk": ev.RunCompleted(final_text="done")}.get(ending)
    fake = _use(FakeAgentCLI([("write", "change.py", "saved work"),
                              terminal if terminal is not None else ("hang",)]))
    published = []

    async def publish(ws, prepared, run_id, request, *, project_id, before_push):
        assert (workspace / "change.py").read_text() == "saved work"
        if ending == "wall":
            assert fake.cancel_calls == 1
        assert not any(e.type in ev.TERMINAL_TYPES for e in await list_events(rid))
        made = PublishedBranch(f"office/aibroker/run-{rid}", "b" * 40, 1)
        await before_push(made)
        published.append(run_id)
        return ev.WorkspacePublished(project_key="aibroker", base_sha=ready.head_sha,
                                     branch=made.branch, head_sha=made.head_sha, files=1,
                                     error_class=publish_error)

    monkeypatch.setattr(executor, "publish_run_workspace", publish)
    task = asyncio.create_task(execute_run(rid, cfg))
    if ending in {"shutdown", "shutdown_agent_git", "cancel_flag"}:
        await _until(lambda: (workspace / "change.py").exists())
        if ending in {"shutdown", "shutdown_agent_git"}:
            assert executor.stop_executor_run(rid)
        else:
            await cancel_run(rid, (await _row(rid))[0].project_id)
    outcome = await asyncio.wait_for(task, 5)
    expected = (None if ending == "shutdown" else "timed_out" if ending in {"wall", "idle"}
                else "cancelled" if ending == "cancel_flag" else "failed" if ending in {"disk", "shutdown_agent_git"} else ending)
    assert outcome == expected
    events = await list_events(rid)
    assert published == marked == [rid]
    result = next(e for e in events if e.type == "workspace.published")
    assert result.payload["error_class"] == publish_error
    if ending == "shutdown":
        assert not any(e.type in ev.TERMINAL_TYPES for e in events)
        run, job = await _row(rid)
        assert run.outcome is None and job.status == "pending"
        assert (workspace / "change.py").read_text() == "saved work"
        assert job.result_meta["pending_reason"] == "worker_checkpoint"
        if publish_error is None:
            assert job.request["base_sha"] == "b" * 40
            assert job.request["base_branch"] == f"office/aibroker/run-{rid}"
            assert events[-1].type == "workspace.ready" and events[-1].payload["head_sha"] == "b" * 40
        else:
            assert "base_branch" not in job.request
    else:
        assert [e.type for e in events][-3:] == [
            "workspace.publishing", "workspace.published", f"run.{outcome}"]
        assert sum(e.type in ev.TERMINAL_TYPES for e in events) == 1
        if ending == "shutdown_agent_git":
            assert events[-1].payload["error_class"] == "checkpoint_resume_required"
            assert (await _row(rid))[1].status == "error"


async def test_worker_requests_checkpoint_before_waiting_for_the_drain(monkeypatch):
    from aibroker.agent import executor
    stop = asyncio.Event()
    monkeypatch.setitem(executor._STOP_REQUESTS, 123, stop)

    async def executor_ids(ids):
        assert ids == [123]
        return ids

    monkeypatch.setattr(worker, "executor_runs_among", executor_ids)
    saved = []

    async def run():
        await stop.wait()
        saved.append("branch")

    task = asyncio.create_task(run())
    await worker._drain({task: 123}, 1)
    assert task.done() and not task.cancelled() and saved == ["branch"]


async def test_a_dead_workers_workspace_is_published_without_restarting_the_cli(cfg, monkeypatch, tmp_path):
    from aibroker.agent import executor
    from aibroker.agent.executor_publish import PublishedBranch
    from aibroker.agent.run_workspace import RunWorkspace

    rid = await _run()
    async with get_session() as s:
        run = await s.get(AgentRunRow, rid)
        run.executor_project_key = "aibroker"
        run.workspace = str(tmp_path / "aibroker")
    ready = ev.WorkspaceReady(project_key="aibroker", repo="owner/project", head_sha="a" * 40,
                              branch="master", fresh_clone=False)
    await append_event(rid, ready)
    run, job = await _row(rid)
    ws = RunWorkspace(run.workspace, project_key="aibroker", held=True, run_id=rid)
    monkeypatch.setattr(executor, "open_run_workspace", lambda *a, **kw: ws)
    monkeypatch.setattr(worker, "_can_confirm", lambda run: True)

    async def prepare(*args, **kwargs):
        assert kwargs["kept"] == ready
        return ready

    async def publish(*args, **kwargs):
        made = PublishedBranch(f"office/aibroker/run-{rid}", "b" * 40, 1)
        await kwargs["before_push"](made)
        return ev.WorkspacePublished(project_key="aibroker", base_sha=ready.head_sha,
                                     branch=made.branch, head_sha=made.head_sha, files=1)

    monkeypatch.setattr(executor, "prepare_run_workspace", prepare)
    monkeypatch.setattr(executor, "publish_run_workspace", publish)
    fake = _use(FakeAgentCLI([ev.RunCompleted(final_text="must not start")]))
    key = owner_key(rid, job.started_at)
    assert await worker._settle_lost_publish(run.account_id, key, rid) is False
    await asyncio.gather(*worker._CONFIRMING.values())
    assert fake.started is None
    assert (await _row(rid))[0].outcome == "failed"
    assert await worker._fail_unowned(run.account_id, key, rid, "worker stopped") == 0
    events = await list_events(rid)
    assert [e.type for e in events][-3:] == ["workspace.publishing", "workspace.published", "run.failed"]
    assert events[-2].payload["head_sha"] == "b" * 40


async def test_failed_local_publication_is_set_aside_before_the_next_sync(tmp_path):
    from aibroker.agent import executor
    from aibroker.agent.run_workspace import RunWorkspace

    workspace = tmp_path / "project"
    workspace.mkdir()
    (workspace / "change.py").write_text("saved work")
    (tmp_path / ".git-store").mkdir()
    ws = RunWorkspace(str(workspace), project_key="project", held=True, run_id=7)
    await executor._preserve_unpublished(ws)
    assert not workspace.exists()
    assert (tmp_path / ".git-store/project.unsaved-7/change.py").read_text() == "saved work"


async def test_shutdown_requested_before_stream_start_does_not_spawn_a_cli(cfg, monkeypatch):
    from aibroker.agent import executor
    from aibroker.agent.adapter import AgentRunSpec

    monkeypatch.setattr(executor, "_STOP_REQUESTS", {})
    executor.stop_executor_run(123)
    fake = FakeAgentCLI([ev.RunCompleted(final_text="must not start")])
    spec = AgentRunSpec(123, "agent:codex", "p", cfg.workspace_root, "acc")
    terminal, changes = await executor._stream(123, fake, spec, {}, 30, 30, cfg)
    assert terminal.error_class == "worker_stopping" and changes == []
    assert fake.started is None


async def test_unconfirmed_push_waits_past_the_old_attempt_cap_until_the_deadline(monkeypatch):
    rid = await _run()
    run, job = await _row(rid)
    publishing = ev.WorkspacePublishing(project_key="aibroker", base_sha="a" * 40,
        branch=f"office/aibroker/run-{rid}", head_sha="b" * 40, files=1)
    await append_event(rid, publishing)
    monkeypatch.setattr(worker, "_can_confirm", lambda run: True)
    monkeypatch.setitem(worker._UNANSWERED, rid, 1000)

    async def confirm(*args):
        return ev.WorkspacePublished(**publishing.model_dump(exclude={"type", "v"}),
                                     error_class="workspace_publish_unconfirmed")

    monkeypatch.setattr(worker, "confirm_lost_publish", confirm)
    key = owner_key(rid, job.started_at)
    for _ in range(2):
        assert await worker._settle_lost_publish(run.account_id, key, rid) is False
        await asyncio.gather(*worker._CONFIRMING.values())
    async with get_session() as s:
        job = await s.get(DeepJobRow, rid)
        job.created_at = worker._now() - timedelta(seconds=21601)
    assert await worker._settle_lost_publish(run.account_id, key, rid) is True
