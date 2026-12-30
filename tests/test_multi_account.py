"""Multi-account Claude subscription runs: per-account worker claim, account selection for
/v1/jobs (policy order, quota pauses), same-account quota waits, account in the poll."""
from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, select

from aibroker.agent import accounts, runs, worker
from aibroker.agent import events as ev
from aibroker.agent import policy as pol
from aibroker.agent.accounts import QUOTA_LOOKBACK, _reset_of, pick_account, quota_resets
from aibroker.agent.constants import AGENT_SCOPE
from aibroker.agent.policy import ProjectPolicy, policy_for
from aibroker.agent.runs import (
    append_event,
    create_run,
    get_attestation,
    get_run,
    list_events,
    park_for_quota,
)
from aibroker.auth import generate_project_key, hash_project_key
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AgentRunEventRow, AgentRunRow, DeepJobRow, ProjectRow
from aibroker.main import app
from aibroker.providers.catalog import listing
from aibroker.providers.subscriptions import subscription_model_verified
from aibroker.routes import proxy
from aibroker.services.deep_jobs import payload_hash

CAP = "agent:claude"
MODEL = "claude-sonnet-5-5"
_PID = [9500]
ON_POSTGRES = "postgres" in os.environ.get("DATABASE_URL", "")


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def _project(scopes=(AGENT_SCOPE, "llm:chat")) -> tuple[int, str]:
    _PID[0] += 1
    plain = generate_project_key()
    async with get_session() as s:
        await s.execute(insert(ProjectRow).values(
            id=_PID[0], name=f"acct_{_PID[0]}", project_key_hash=hash_project_key(plain),
            project_key_prefix=plain[:12], allowed_scopes=list(scopes), is_active=True, notes=""))
    return _PID[0], plain


async def _run(pid: int, account: str, task: str = "T") -> int:
    rid, _ = await create_run(
        project=SimpleNamespace(id=pid), capability=CAP, prompt="p", task_id=task,
        account_id=account, session_id=None, idempotency_key=None, wall_timeout_s=30,
        idle_timeout_s=30, allowed_tools=[], model=MODEL,
        client_job={"provider": "claude-sub", "model": f"claude-sub/{MODEL}",
                    "response_format": None})
    return rid


def _worker_settings(monkeypatch, account: str) -> None:
    monkeypatch.setattr(worker, "get_settings", lambda: SimpleNamespace(AGENT_ACCOUNT_ID=account))


def _policy(monkeypatch, accounts: list[str], models=(MODEL,)) -> None:
    raw = json.dumps({str(pid): {"models": list(models), "accounts": accounts}
                      for pid in range(9501, 9700)})
    monkeypatch.setattr(pol, "get_settings", lambda: SimpleNamespace(AGENT_PROJECT_POLICY=raw))
    from aibroker.agent import project_access
    monkeypatch.setattr(project_access, "_snapshot", {
        pid: project_access.AgentAccess(True, tuple(models), project_access._strings(accounts))
        for pid in range(9501, 9700)})
    monkeypatch.setattr("aibroker.agent.executor.refresh_access", AsyncMock())


# --- worker claim -------------------------------------------------------------------------------


async def test_claim_is_isolated_by_account(monkeypatch):
    pid, _ = await _project()
    owner = await _run(pid, "owner")
    second = await _run(pid, "claude-2")
    _worker_settings(monkeypatch, "claude-2")
    assert await worker.claim_agent_runs(CAP, 5) == [second]
    _worker_settings(monkeypatch, "owner")
    assert await worker.claim_agent_runs(CAP, 5) == [owner]
    async with get_session() as s:
        assert (await s.get(DeepJobRow, owner)).status == "running"
        assert (await s.get(DeepJobRow, second)).status == "running"


async def test_claim_for_one_account_leaves_the_other_pending(monkeypatch):
    pid, _ = await _project()
    owner = await _run(pid, "owner")
    _worker_settings(monkeypatch, "claude-2")
    assert await worker.claim_agent_runs(CAP, 5) == []
    async with get_session() as s:
        assert (await s.get(DeepJobRow, owner)).status == "pending"


async def test_empty_account_setting_claims_every_account(monkeypatch):
    pid, _ = await _project()
    ids = [await _run(pid, "owner"), await _run(pid, "claude-2")]
    _worker_settings(monkeypatch, "")
    assert sorted(await worker.claim_agent_runs(CAP, 5)) == sorted(ids)


# --- unclaimed runs / fail-closed account ------------------------------------------------------


async def _age(rid: int, seconds: float) -> None:
    async with get_session() as s:
        (await s.get(DeepJobRow, rid)).created_at = _now() - timedelta(seconds=seconds)


def _pending_max(monkeypatch, value: float) -> None:
    monkeypatch.setattr(worker, "get_settings", lambda: SimpleNamespace(AGENT_PENDING_MAX_S=value))


async def test_unclaimed_run_for_an_unserved_account_fails_with_a_clear_error(monkeypatch):
    pid, _ = await _project()
    old, fresh = await _run(pid, "ghost", "a"), await _run(pid, "ghost", "b")
    await _age(old, 3600)
    _pending_max(monkeypatch, 1800)
    assert await worker.fail_unclaimed_runs() == 1
    row, job = await get_run(old, pid)
    assert row.outcome == "failed" and job.status == "error"
    assert job.error_message.startswith("account_unavailable: no worker claimed this run for account ghost")
    assert (await get_run(fresh, pid))[1].status == "pending"


async def test_reaper_skips_quota_parked_started_and_claimed_runs(monkeypatch):
    pid, _ = await _project()
    parked, started, claimed = [await _run(pid, "owner", t) for t in "abc"]
    await park_for_quota(parked, _now() + timedelta(days=1))
    await append_event(started, ev.SessionAssigned(session_id="S"))
    async with get_session() as s:
        (await s.get(DeepJobRow, claimed)).status = "running"
    for rid in (parked, started, claimed):
        await _age(rid, 7200)
    _pending_max(monkeypatch, 1800)
    assert await worker.fail_unclaimed_runs() == 0
    for rid in (parked, started, claimed):
        assert (await get_run(rid, pid))[0].outcome is None


async def test_run_queued_behind_a_running_run_of_the_account_is_not_reaped(monkeypatch):
    pid, _ = await _project()
    busy, queued = await _run(pid, "owner", "a"), await _run(pid, "owner", "b")
    async with get_session() as s:
        (await s.get(DeepJobRow, busy)).status = "running"
    await _age(queued, 7200)
    _pending_max(monkeypatch, 1800)
    assert await worker.fail_unclaimed_runs() == 0
    assert (await get_run(queued, pid))[1].status == "pending"


async def test_recent_start_on_the_account_means_a_live_worker(monkeypatch):
    pid, _ = await _project()
    done, queued = await _run(pid, "owner", "a"), await _run(pid, "owner", "b")
    async with get_session() as s:
        job = await s.get(DeepJobRow, done)
        job.status, job.started_at = "done", _now() - timedelta(seconds=60)
    await _age(queued, 7200)
    _pending_max(monkeypatch, 1800)
    assert await worker.fail_unclaimed_runs() == 0
    async with get_session() as s:      # an OLD start no longer counts
        (await s.get(DeepJobRow, done)).started_at = _now() - timedelta(seconds=7200)
    assert await worker.fail_unclaimed_runs() == 1


async def test_run_queued_behind_a_long_run_that_just_finished_is_not_reaped(monkeypatch):
    pid, _ = await _project()
    long_run, queued = await _run(pid, "owner", "a"), await _run(pid, "owner", "b")
    async with get_session() as s:       # started 2 h ago (wall timeout up to 7200 s), done now
        job = await s.get(DeepJobRow, long_run)
        job.status, job.started_at = "done", _now() - timedelta(hours=2)
        job.completed_at = _now() - timedelta(seconds=30)
    await _age(queued, 7200)
    _pending_max(monkeypatch, 1800)
    assert await worker.fail_unclaimed_runs() == 0
    assert (await get_run(queued, pid))[1].status == "pending"
    async with get_session() as s:       # only its last event is recent
        job = await s.get(DeepJobRow, long_run)
        job.completed_at = None
        (await s.get(AgentRunRow, long_run)).last_event_at = _now() - timedelta(seconds=30)
    assert await worker.fail_unclaimed_runs() == 0


async def test_a_run_claimed_between_the_scan_and_the_write_is_not_failed(monkeypatch):
    pid, _ = await _project()
    rid = await _run(pid, "ghost")
    await _age(rid, 7200)
    _pending_max(monkeypatch, 1800)
    real = worker.append_event

    async def claim_first(run_id, event, *a, **kw):
        async with get_session() as s:
            job = await s.get(DeepJobRow, run_id)
            job.status, job.started_at = "running", _now()
        return await real(run_id, event, *a, **kw)

    monkeypatch.setattr(worker, "append_event", claim_first)
    assert await worker.fail_unclaimed_runs() == 0
    row, job = await get_run(rid, pid)
    assert job.status == "running" and row.outcome is None
    assert [e.type for e in await list_events(rid)] == []


async def test_reaper_can_be_disabled(monkeypatch):
    pid, _ = await _project()
    rid = await _run(pid, "ghost")
    await _age(rid, 99999)
    _pending_max(monkeypatch, 0)
    assert await worker.fail_unclaimed_runs() == 0


def test_claude_worker_without_an_account_refuses_to_start(tmp_path):
    marker = tmp_path / "marker"
    marker.write_text("x")
    env = {"CLAUDE_CONFIG_DIR": "/x", "CODEX_HOME": "/y"}
    kw = {"env": env, "marker": str(marker)}
    assert "AGENT_ACCOUNT_ID" in worker.worker_image_problem(
        capabilities=("agent:claude",), account_id="  ", **kw)
    assert worker.worker_image_problem(capabilities=("agent:claude",), account_id="owner", **kw) is None
    assert worker.worker_image_problem(capabilities=("agent:codex",), account_id="", **kw) is None


async def test_worker_loop_refuses_to_start_for_claude_without_an_account(monkeypatch):
    monkeypatch.setattr(worker, "get_settings", lambda: SimpleNamespace(
        AGENT_WORKER_CAPABILITIES="agent:claude", AGENT_ACCOUNT_ID=""))
    with pytest.raises(RuntimeError, match="AGENT_ACCOUNT_ID"):
        await worker.agent_worker_loop(asyncio.Event())


# --- selection ----------------------------------------------------------------------------------


async def test_first_candidate_is_used_when_nothing_is_paused():
    assert await pick_account(("owner", "claude-2"), CAP) == "owner"
    assert await pick_account((), CAP) is None


async def test_selection_skips_a_paused_account():
    pid, _ = await _project()
    await park_for_quota(await _run(pid, "owner"), _now() + timedelta(hours=2))
    assert await pick_account(("owner", "claude-2"), CAP) == "claude-2"
    assert await pick_account(("claude-2", "owner"), CAP) == "claude-2"


async def test_all_paused_picks_the_earliest_reset():
    pid, _ = await _project()
    await park_for_quota(await _run(pid, "owner"), _now() + timedelta(hours=3))
    await park_for_quota(await _run(pid, "claude-2"), _now() + timedelta(hours=1))
    assert await pick_account(("owner", "claude-2"), CAP) == "claude-2"


async def _finish(rid: int) -> None:
    from aibroker.db import get_session
    from aibroker.db.models import DeepJobRow
    async with get_session() as s:
        (await s.get(DeepJobRow, rid)).status = "done"


async def test_an_expired_pause_no_longer_counts():
    pid, _ = await _project()
    rid = await _run(pid, "owner")
    await park_for_quota(rid, _now() - timedelta(minutes=1))
    await _finish(rid)
    assert await pick_account(("owner", "claude-2"), CAP) == "owner"


async def test_new_runs_go_to_the_least_loaded_free_account():
    pid, _ = await _project()
    first = await _run(pid, "owner", "a")                       # owner busy with one run
    assert await pick_account(("owner", "claude-2"), CAP) == "claude-2"
    await _run(pid, "claude-2", "b")                            # 1 : 1 -> policy order
    assert await pick_account(("owner", "claude-2"), CAP) == "owner"
    await _finish(first)                                        # finished runs do not count
    assert await pick_account(("owner", "claude-2"), CAP) == "owner"
    await park_for_quota(await _run(pid, "owner", "c"), _now() + timedelta(hours=1))
    await _run(pid, "claude-2", "d")                            # parked owner is never picked
    assert await pick_account(("owner", "claude-2"), CAP) == "claude-2"


async def test_account_stays_paused_until_the_latest_future_reset():
    pid, _ = await _project()
    rid = await _run(pid, "owner")
    later = _now() + timedelta(hours=5)
    await park_for_quota(rid, later)
    await park_for_quota(rid, _now() - timedelta(minutes=1))     # a wait that already ended
    paused = await quota_resets(["owner"], CAP)
    assert abs((paused["owner"] - later).total_seconds()) < 1


async def test_a_three_day_old_weekly_signal_with_its_reset_ahead_still_pauses():
    pid, _ = await _project()
    rid = await _run(pid, "owner")
    reset = datetime.now(UTC) + timedelta(days=2)
    await append_event(rid, ev.RunFailed(error_class="quota_exhausted",
                                         reset_at=reset.isoformat()))
    async with get_session() as s:
        for row in (await s.execute(select(AgentRunEventRow))).scalars():
            row.ts = _now() - timedelta(days=3)
    assert await pick_account(("owner", "claude-2"), CAP) == "claude-2"
    assert "owner" in await quota_resets(["owner"], CAP)


async def test_a_signal_older_than_the_lookback_is_ignored():
    pid, _ = await _project()
    rid = await _run(pid, "owner")
    await park_for_quota(rid, _now() + timedelta(days=1))
    async with get_session() as s:
        for row in (await s.execute(select(AgentRunEventRow))).scalars():
            row.ts = _now() - QUOTA_LOOKBACK - timedelta(hours=1)
    assert await quota_resets(["owner"], CAP) == {}


def test_reset_parsing_tolerates_garbage_and_timezones():
    assert _reset_of("run.waiting_quota", {}) is None                    # missing
    assert _reset_of("run.waiting_quota", {"not_before": 5}) is None     # not a string
    assert _reset_of("run.failed", {"error_class": "quota_exhausted", "reset_at": "soon"}) is None
    assert _reset_of("run.failed", {"error_class": "cli_error", "reset_at": "2030-01-01T00:00:00"}) is None
    assert _reset_of("run.failed", {"error_class": "quota_exhausted",
                                    "reset_at": "2030-01-01T02:00:00+02:00"}) == datetime(2030, 1, 1)


DISABLED = "Your organization has disabled Claude subscription access for Claude Code"


def _pause(monkeypatch, seconds: float, excluded: str = "") -> None:
    monkeypatch.setattr(accounts, "get_settings", lambda: SimpleNamespace(
        AGENT_ACCOUNT_DISABLED_PAUSE_S=seconds, AGENT_CLAUDE_EXCLUDED_ACCOUNTS=excluded))


async def _fail_disabled(pid: int, account: str, age: timedelta = timedelta(),
                         message: str = DISABLED) -> None:
    rid = await _run(pid, account)
    await append_event(rid, ev.RunFailed(error_class="cli_error", message=message))
    if age:
        async with get_session() as s:
            for row in (await s.execute(select(AgentRunEventRow).where(
                    AgentRunEventRow.run_id == rid))).scalars():
                row.ts = _now() - age


async def test_a_disabled_login_is_skipped_even_when_the_other_account_is_busier(monkeypatch):
    _pause(monkeypatch, 3600)
    pid, _ = await _project()
    await _fail_disabled(pid, "owner")
    await _run(pid, "claude-2", "busy")                         # claude-2 has 1 unfinished, owner 0
    assert await pick_account(("owner", "claude-2"), CAP) == "claude-2"
    assert "owner" in await quota_resets(["owner"], CAP)


async def test_a_disabled_login_is_probed_again_after_the_pause(monkeypatch):
    _pause(monkeypatch, 3600)
    pid, _ = await _project()
    await _fail_disabled(pid, "owner", age=timedelta(hours=2))
    assert await quota_resets(["owner"], CAP) == {}
    assert await pick_account(("owner", "claude-2"), CAP) == "owner"


async def test_a_zero_pause_turns_the_skip_off(monkeypatch):
    _pause(monkeypatch, 0)
    pid, _ = await _project()
    await _fail_disabled(pid, "owner")
    assert await pick_account(("owner", "claude-2"), CAP) == "owner"


REFRESH = ("Failed to refresh OAuth token: another Claude Code process is refreshing it or exited "
           "mid-refresh")


async def test_a_failed_oauth_refresh_pauses_the_login_like_a_disabled_one(monkeypatch):
    _pause(monkeypatch, 3600)
    pid, _ = await _project()
    await _fail_disabled(pid, "owner", message=REFRESH)
    await _run(pid, "claude-2", "busy")
    assert await pick_account(("owner", "claude-2"), CAP) == "claude-2"


async def test_an_excluded_account_is_never_picked(monkeypatch):
    _pause(monkeypatch, 3600, excluded=" owner , ")
    pid, _ = await _project()
    await _run(pid, "claude-2", "busy")                         # owner idle, claude-2 busy
    assert await pick_account(("owner", "claude-2"), CAP) == "claude-2"
    assert accounts.excluded_accounts() == frozenset({"owner"})
    assert await pick_account(("owner",), CAP) is None           # a lone excluded candidate too


def test_no_exclusions_by_default():
    from aibroker.config import Settings
    assert Settings.model_fields["AGENT_CLAUDE_EXCLUDED_ACCOUNTS"].default == ""

def test_only_an_account_down_failure_with_a_timestamp_pauses(monkeypatch):
    _pause(monkeypatch, 600)
    ts = datetime(2030, 1, 1)
    down = {"error_class": "cli_error", "message": DISABLED}
    assert _reset_of("run.failed", down, ts) == ts + timedelta(seconds=600)
    assert _reset_of("run.failed", down) is None                         # no event time
    assert _reset_of("run.failed", {"error_class": "cli_error", "message": "boom"}, ts) is None
    assert _reset_of("run.failed", {"error_class": "worker_lost", "message": DISABLED}, ts) is None
    assert _reset_of("run.completed", down, ts) is None


async def test_deadline_expiry_keeps_the_reset_so_the_account_stays_paused():
    pid, _ = await _project()
    rid = await _run(pid, "owner")
    not_before = _now() + timedelta(days=2)
    await park_for_quota(rid, not_before, reset_reported=True)
    async with get_session() as s:
        job = await s.get(DeepJobRow, rid)
        job.created_at = _now() - timedelta(days=1)
        job.request = {**job.request, "deadline_s": 60}
    assert await worker.expire_overdue_waiting() == 1
    last = (await list_events(rid))[-1]
    assert last.type == "run.failed" and last.payload["reset_at"]
    assert "owner" in await quota_resets(["owner"], CAP)


async def test_quota_exhausted_failure_with_future_reset_pauses_the_account():
    pid, _ = await _project()
    reset = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    await append_event(await _run(pid, "owner"),
                       ev.RunFailed(error_class="quota_exhausted", reset_at=reset))
    assert await pick_account(("owner", "claude-2"), CAP) == "claude-2"
    other = await _run(pid, "claude-2")
    await append_event(other, ev.RunFailed(error_class="cli_error"))    # not a quota signal
    assert await pick_account(("owner", "claude-2"), CAP) == "claude-2"


async def test_other_capability_quota_does_not_pause_the_account():
    pid, _ = await _project()
    rid, _ = await create_run(
        project=SimpleNamespace(id=pid), capability="agent:codex", prompt="p", task_id="T",
        account_id="owner", session_id=None, idempotency_key=None, wall_timeout_s=30,
        idle_timeout_s=30, allowed_tools=[])
    await park_for_quota(rid, _now() + timedelta(hours=2))
    assert await pick_account(("owner", "claude-2"), CAP) == "owner"


def test_policy_keeps_the_listed_account_order(monkeypatch):
    _policy(monkeypatch, ["claude-2", "owner", "claude-2"])
    assert policy_for(9501).ordered_accounts() == ("claude-2", "owner")
    assert ProjectPolicy(frozenset({"m"}), frozenset({"b", "a"})).ordered_accounts() == ("a", "b")


# --- /v1/jobs -----------------------------------------------------------------------------------


def _body(content: str = "hi") -> dict:
    return {"model": f"claude-sub/{MODEL}", "messages": [{"role": "user", "content": content}]}


def _submit(plain: str, content: str = "hi"):
    return TestClient(app).post(
        "/v1/jobs?capability=chat:fast", headers={"X-Project-Key": plain}, json=_body(content))


async def _account_of(job_id: int) -> str:
    async with get_session() as s:
        return (await s.get(AgentRunRow, job_id)).account_id


@pytest.fixture
def _jobs_env(monkeypatch):
    monkeypatch.setattr(proxy, "project_allowed", lambda _id: True)
    monkeypatch.setattr(proxy, "admit_request", AsyncMock())
    monkeypatch.setattr(get_settings(), "AGENT_SUBSCRIPTION_MODELS", "default")
    monkeypatch.setattr(get_settings(), "AGENT_SUBSCRIPTION_VERIFIED_MODELS", "default")


async def test_jobs_submit_policy_restricts_the_candidates(monkeypatch, _jobs_env):
    _, plain = await _project()
    _policy(monkeypatch, ["claude-2"])
    r = _submit(plain)
    assert r.status_code == 202, r.text
    assert await _account_of(r.json()["job_id"]) == "claude-2"


async def test_jobs_submit_follows_policy_order_then_skips_a_paused_account(monkeypatch, _jobs_env):
    _, plain = await _project()
    _policy(monkeypatch, ["owner", "claude-2"])
    first = _submit(plain)
    first_id = first.json()["job_id"]
    assert await _account_of(first_id) == "owner"
    await park_for_quota(first_id, _now() + timedelta(hours=2))
    assert _submit(plain).json()["job_id"] == first_id   # the same request is already queued
    second = _submit(plain, "another request")
    assert second.status_code == 202, second.text
    assert await _account_of(second.json()["job_id"]) == "claude-2"
    assert await _account_of(first_id) == "owner"     # the parked run never moves


async def test_jobs_resubmit_is_one_run_whichever_account_the_broker_picks(monkeypatch, _jobs_env):
    pid, plain = await _project()
    _policy(monkeypatch, ["owner", "claude-2"])
    monkeypatch.setattr(proxy, "pick_account", AsyncMock(side_effect=["owner", "claude-2", "claude-2"]))
    first_id = _submit(plain).json()["job_id"]
    again = _submit(plain)
    assert again.status_code == 202, again.text
    assert again.json()["job_id"] == first_id
    assert await _account_of(first_id) == "owner"
    assert _submit(plain, "another request").json()["job_id"] != first_id
    async with get_session() as s:
        stored = (await s.execute(select(DeepJobRow.id).where(DeepJobRow.project_id == pid))).all()
    assert len(stored) == 2


async def _store_as_before(job_id: int) -> None:
    """The dedup hash as it was stored before this change: over the whole stored run request,
    the broker-picked account included."""
    async with get_session() as s:
        row = await s.get(DeepJobRow, job_id)
        row.payload_hash = payload_hash(row.project_id, row.capability, row.request)


@pytest.mark.parametrize("old_account", ["owner", "claude-2"])
@pytest.mark.parametrize("picked_now", ["owner", "claude-2"])
async def test_a_run_accepted_before_the_hash_change_is_not_run_again(
        monkeypatch, _jobs_env, old_account, picked_now):
    _, plain = await _project()
    _policy(monkeypatch, ["owner", "claude-2"])
    monkeypatch.setattr(proxy, "pick_account", AsyncMock(return_value=old_account))
    old_id = _submit(plain).json()["job_id"]
    await _store_as_before(old_id)
    monkeypatch.setattr(proxy, "pick_account", AsyncMock(return_value=picked_now))
    again = _submit(plain)
    assert again.status_code == 202, again.text
    assert again.json()["job_id"] == old_id
    assert _submit(plain, "another request").json()["job_id"] != old_id


async def test_an_old_run_is_matched_after_its_account_left_the_policy(monkeypatch, _jobs_env):
    _, plain = await _project()
    _policy(monkeypatch, ["retired"])       # a label no list of known accounts contains
    monkeypatch.setattr(proxy, "pick_account", AsyncMock(return_value="retired"))
    old_id = _submit(plain).json()["job_id"]
    await _store_as_before(old_id)
    _policy(monkeypatch, ["owner"])
    monkeypatch.setattr(proxy, "pick_account", AsyncMock(return_value="owner"))
    assert _submit(plain).json()["job_id"] == old_id


async def _runs_of(pid: int) -> list[int]:
    async with get_session() as s:
        return list((await s.execute(
            select(DeepJobRow.id).where(DeepJobRow.project_id == pid))).scalars())


def _race_the_lookups(monkeypatch) -> None:
    """Both submits look for a duplicate before either writes, and a miss stays open long enough
    for the other one to miss too, unless the lookup-then-insert makes them take turns."""
    real, both_in, calls = runs._find_duplicate, asyncio.Barrier(2), []

    async def raced(*args):
        calls.append(1)
        if len(calls) <= 2:
            await both_in.wait()
        found = await real(*args)
        if found is None:
            await asyncio.sleep(0.2)
        return found

    monkeypatch.setattr(runs, "_find_duplicate", raced)


async def _submit_twice_at_once(plain: str) -> list[int]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        replies = await asyncio.wait_for(asyncio.gather(*(c.post(
            "/v1/jobs?capability=chat:fast", headers={"X-Project-Key": plain}, json=_body())
            for _ in range(2))), timeout=30)
    assert [r.status_code for r in replies] == [202, 202], [r.text for r in replies]
    return [r.json()["job_id"] for r in replies]


@pytest.mark.skipif(not ON_POSTGRES, reason="needs a Postgres row lock")
async def test_concurrent_resubmits_create_one_run(monkeypatch, _jobs_env):
    pid, plain = await _project()
    _policy(monkeypatch, ["owner", "claude-2"])
    monkeypatch.setattr(proxy, "pick_account", AsyncMock(side_effect=["owner", "claude-2"]))
    _race_the_lookups(monkeypatch)
    first, second = await _submit_twice_at_once(plain)
    assert first == second
    assert await _runs_of(pid) == [first]


@pytest.mark.skipif(not ON_POSTGRES, reason="needs real concurrent Postgres sessions")
async def test_concurrent_resubmits_of_a_run_stored_before_the_change_join_it(
        monkeypatch, _jobs_env):
    pid, plain = await _project()
    _policy(monkeypatch, ["owner", "claude-2"])
    monkeypatch.setattr(proxy, "pick_account", AsyncMock(return_value="owner"))
    old_id = _submit(plain).json()["job_id"]
    await _store_as_before(old_id)
    monkeypatch.setattr(proxy, "pick_account", AsyncMock(side_effect=["claude-2", "owner"]))
    _race_the_lookups(monkeypatch)
    assert await _submit_twice_at_once(plain) == [old_id, old_id]
    assert await _runs_of(pid) == [old_id]


async def test_an_account_the_client_names_stays_part_of_the_dedup():
    pid, _ = await _project()
    first = await _run(pid, "owner")
    assert await _run(pid, "owner") == first
    assert await _run(pid, "claude-2") != first


async def test_jobs_submit_refuses_when_every_candidate_is_excluded(monkeypatch, _jobs_env):
    _, plain = await _project()
    _policy(monkeypatch, ["owner", "claude-2"])
    _pause(monkeypatch, 3600, excluded="owner,claude-2")
    r = _submit(plain)
    assert r.status_code == 503 and "AGENT_CLAUDE_EXCLUDED_ACCOUNTS" in r.text
    _pause(monkeypatch, 3600, excluded="owner")
    ok = _submit(plain)
    assert ok.status_code == 202, ok.text
    assert await _account_of(ok.json()["job_id"]) == "claude-2"

async def test_jobs_submit_without_policy_is_still_refused(monkeypatch, _jobs_env):
    _, plain = await _project()
    from aibroker.agent import project_access
    monkeypatch.setattr(project_access, "_snapshot", {})
    r = _submit(plain)
    assert r.status_code == 403 and r.json()["error"] == "agent_policy_missing"


async def test_started_run_keeps_its_account_through_a_quota_wait(monkeypatch):
    pid, _ = await _project()
    rid = await _run(pid, "owner")
    _worker_settings(monkeypatch, "owner")
    assert await worker.claim_agent_runs(CAP, 1) == [rid]
    await park_for_quota(rid, _now() - timedelta(seconds=1))      # parked, retry due now
    _worker_settings(monkeypatch, "claude-2")
    assert await worker.claim_agent_runs(CAP, 1) == []            # the other account cannot take it
    _worker_settings(monkeypatch, "owner")
    assert await worker.claim_agent_runs(CAP, 1) == [rid]         # only its own worker resumes it
    assert await _account_of(rid) == "owner"


async def test_poll_shows_the_account_of_a_completed_and_a_failed_run():
    pid, _ = await _project()
    done = await _run(pid, "claude-2")
    await append_event(done, ev.RunCompleted(final_text="ok"))
    resp = proxy._job_response((await get_run(done, pid))[1])
    assert resp.status == "done" and resp.account_id == "claude-2"
    bad = await _run(pid, "owner")
    await append_event(bad, ev.RunFailed(error_class="cli_error", message="x"))
    assert proxy._job_response((await get_run(bad, pid))[1]).account_id == "owner"


async def test_poll_shows_the_account_while_the_run_is_pending():
    pid, _ = await _project()
    rid = await _run(pid, "claude-2")
    resp = proxy._job_response((await get_run(rid, pid))[1])
    assert resp.status == "pending" and resp.account_id == "claude-2"


async def test_attestation_records_the_account():
    pid, _ = await _project()
    rid = await _run(pid, "claude-2")
    await append_event(rid, ev.BillingAttested(
        auth_method="claude.ai", api_provider="firstParty", paid_continuation_verified_off=True,
        fallback="none", account_id="claude-2"))
    assert (await get_attestation(rid))["account_id"] == "claude-2"


# --- catalog ------------------------------------------------------------------------------------


def test_catalog_admits_opus_and_haiku_without_a_separate_verified_list(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_SUBSCRIPTION_MODELS", "default")
    monkeypatch.setattr(get_settings(), "AGENT_SUBSCRIPTION_VERIFIED_MODELS", "default")
    rows = {r["id"]: r for r in listing()}
    for model in ("claude-opus-5-5", "claude-haiku-5-5"):
        assert rows[f"claude-sub/{model}"]["available"] is True
        assert subscription_model_verified(f"claude-sub/{model}") is True
    assert rows["claude-sub/claude-sonnet-5-5"]["available"] is True
    # Fable is an API model (anthropic/, openrouter/) but not a claude-sub candidate.
    assert not any("fable" in r_id for r_id in rows if r_id.startswith("claude-sub/"))


async def test_quota_scan_preserves_pool_and_latest_reset_across_batches():
    pid, _ = await _project()
    rid = await _run(pid, "owner")
    now = _now()
    latest = now + timedelta(days=3)
    signals = [{"not_before": (now + timedelta(hours=1)).isoformat()} for _ in range(700)]
    signals[0] = {"not_before": latest.isoformat()}
    signals[301] = {"not_before": (now + timedelta(days=6)).isoformat(),
                    "pool_account_id": "claude-2", "pool_capability": CAP}
    signals[540] = {"not_before": 20991231}
    signals[-1] = {"not_before": (now + timedelta(days=2)).isoformat()}
    async with get_session() as db:
        await db.execute(insert(AgentRunEventRow), [
            {"run_id": rid, "seq": i, "ts": now, "type": "run.waiting_quota", "payload": payload}
            for i, payload in enumerate(signals, 100)])
    assert await quota_resets(["owner", "claude-2"], CAP, now) == {
        "owner": latest, "claude-2": now + timedelta(days=6)}
