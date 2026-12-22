"""A dashboard re-login must not be overwritten by a CLI that is already running: it keeps the old
credentials in memory and may write them back (a token refresh). All credential files are fakes."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import insert

from aibroker.agent import events as ev
from aibroker.agent import login_flow, login_gate, worker
from aibroker.agent import login_sessions as ls
from aibroker.agent.adapter import AuthAttestation
from aibroker.agent.codex_cli import CodexCLI
from aibroker.agent.constants import AGENT_SCOPE
from aibroker.agent.executor import ExecConfig, execute_run
from aibroker.agent.lock import acquire_lease, release_lease
from aibroker.agent.login_identity import LoginReport
from aibroker.agent.real_cli import SubprocessCLI
from aibroker.agent.registry import clear_adapters, register_adapter
from aibroker.agent.runs import create_run
from aibroker.agent.worker import claim_agent_runs
from aibroker.auth import generate_project_key, hash_project_key
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import DeepJobRow, ProjectRow
from tests import dash_seed as ds
from tests.test_subscription_logins import _CLAUDE_LOGIN, _codex_env, _fake_exec

CALLBACK = "http://localhost:1455/auth/callback?code=ac_1&state=z"
OLD, NEW = '{"old": true}', '{"new": true}'


@pytest.fixture(autouse=True)
def _setup(monkeypatch, serialized_db):
    del serialized_db  # requested for its effect
    monkeypatch.setattr(get_settings(), "AGENT_SUBSCRIPTION_CODEX_ENABLED", True)
    monkeypatch.setattr(get_settings(), "AGENT_ACCOUNT_ID", "")
    monkeypatch.setattr(login_gate, "POLL_S", 0.02)
    clear_adapters()
    yield
    clear_adapters()


class _Codex(CodexCLI):
    async def billing_mode(self):
        return "subscription"

    def attestation(self):
        return AuthAttestation("chatgpt", "firstParty")

    async def list_models(self):
        return None


async def _queued_run(pid: int, capability: str = "agent:codex", account: str = "a") -> int:
    plain = generate_project_key()
    async with get_session() as s:
        await s.execute(insert(ProjectRow).values(
            id=pid, name=f"relogin_{pid}", project_key_hash=hash_project_key(plain),
            project_key_prefix=plain[:12], allowed_scopes=[AGENT_SCOPE], is_active=True, notes=""))
    run_id, _ = await create_run(
        project=SimpleNamespace(id=pid), capability=capability, prompt="p", task_id="t",
        account_id=account, session_id=None, idempotency_key=None, wall_timeout_s=60,
        idle_timeout_s=60, allowed_tools=[])
    return run_id


async def _until(pred, timeout: float = 20.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not await pred():
        assert asyncio.get_running_loop().time() < deadline, "condition never became true"
        await asyncio.sleep(0.02)


async def _login_until_code_sent() -> tuple[int, asyncio.Task]:
    sid = await ls.start_session("codex-sub", "owner")
    await ls.claim_requested("codex-sub", "owner")
    task = asyncio.create_task(login_flow.run_login("codex-sub", "owner", sid, None))

    async def awaiting() -> bool:
        return (await ls.get_login(sid)).state == ls.AWAITING
    await _until(awaiting)
    assert await ls.submit_code(sid, CALLBACK) is None
    return sid, task


def test_a_run_in_flight_cannot_overwrite_a_new_login(monkeypatch, tmp_path) -> None:
    live, _, _ = _codex_env(monkeypatch, tmp_path)
    auth = live / "auth.json"
    register_adapter("agent:codex", lambda: _Codex(env={"CODEX_HOME": str(live)}))
    started, release = asyncio.Event(), asyncio.Event()

    async def refreshing_start(self, run):
        loaded = auth.read_text()           # the CLI loads its credentials at start-up...
        started.set()
        await release.wait()
        auth.write_text(loaded)             # ...and a later token refresh writes them back
        yield ev.MessageDelta(text="hi")
        yield ev.RunCompleted(final_text="ok")

    monkeypatch.setattr(SubprocessCLI, "start", refreshing_start)

    async def go() -> None:
        run_id = await _queued_run(9700)
        assert await claim_agent_runs("agent:codex", 1) == [run_id]
        cfg = ExecConfig(workspace_root=str(tmp_path / "w"), env={}, cancel_poll_s=30,
                         codex_paid_continuation_verified_off=True,
                         codex_refresh_due_after_s=10**12)
        run = asyncio.create_task(execute_run(run_id, cfg))
        await asyncio.wait_for(started.wait(), 20)
        sid, login = await _login_until_code_sent()

        async def installed_or_waiting() -> bool:
            row = await ls.get_login(sid)
            return row.state == ls.DONE or (row.message or "").startswith("waiting for running")
        await _until(installed_or_waiting)
        release.set()
        assert await asyncio.wait_for(run, 20) == "completed"
        await asyncio.wait_for(login, 30)
        assert (await ls.get_login(sid)).state == ls.DONE

    ds.run(go())
    assert auth.read_text() == NEW


async def _job(run_id: int) -> DeepJobRow:
    async with get_session() as s:
        return await s.get(DeepJobRow, run_id)


async def _set_status(run_id: int, status: str) -> None:
    async with get_session() as s:
        (await s.get(DeepJobRow, run_id)).status = status


async def _waiting(sid: int) -> None:
    async def told() -> bool:
        return (await ls.get_login(sid)).message == login_gate.WAITING
    await _until(told)


def test_queued_runs_are_not_claimed_while_the_login_waits(monkeypatch, tmp_path) -> None:
    live, _, _ = _codex_env(monkeypatch, tmp_path)

    async def go() -> None:
        first = await _queued_run(9710)
        assert await claim_agent_runs("agent:codex", 1) == [first]
        sid, login = await _login_until_code_sent()
        await _waiting(sid)
        queued = await _queued_run(9711)
        assert await claim_agent_runs("agent:codex", 5) == []
        assert (await _job(queued)).status == "pending"
        assert (live / "auth.json").read_text() == OLD          # not while a run is in flight
        await _set_status(first, "done")
        await asyncio.wait_for(login, 30)
        assert (await ls.get_login(sid)).state == ls.DONE
        assert await claim_agent_runs("agent:codex", 5) == [queued]     # claims resume

    ds.run(go())
    assert (live / "auth.json").read_text() == NEW


def test_a_claim_racing_the_login_is_undone(monkeypatch) -> None:
    """The login takes its lease between the worker's first check and its claim."""
    answers = iter([False, True])

    async def pending(capability: str) -> bool:
        return next(answers)

    monkeypatch.setattr(worker, "login_pending", pending)

    async def go() -> None:
        run_id = await _queued_run(9720)
        assert await claim_agent_runs("agent:codex", 1) == []
        job = await _job(run_id)
        assert job.status == "pending" and job.started_at is None

    ds.run(go())


@pytest.mark.parametrize("how", ["cancel", "timeout"])
def test_a_login_that_stops_waiting_keeps_the_old_credentials(monkeypatch, tmp_path, how) -> None:
    live, _, _ = _codex_env(monkeypatch, tmp_path)
    if how == "timeout":
        monkeypatch.setattr(login_gate, "WAIT_MAX_S", 0.0)

    async def go() -> None:
        run_id = await _queued_run(9730)
        assert await claim_agent_runs("agent:codex", 1) == [run_id]
        sid, login = await _login_until_code_sent()
        if how == "cancel":
            await _waiting(sid)
            assert await ls.cancel_session(sid)
        await asyncio.wait_for(login, 30)
        row = await ls.get_login(sid)
        # the probe says the old login still works; that must not read as a finished sign-in
        assert row.state == (ls.CANCELLED if how == "cancel" else ls.FAILED)
        if how == "timeout":
            assert row.message == login_gate.STILL_BUSY
        assert not await login_gate.login_pending("agent:codex")

    ds.run(go())
    assert (live / "auth.json").read_text() == OLD
    assert not list(live.glob(".login-*"))


def test_the_claude_swap_waits_for_runs_in_flight(monkeypatch, tmp_path) -> None:
    """The CLI signs in aside; the live file changes only once nothing runs."""
    monkeypatch.setattr(get_settings(), "AGENT_ACCOUNT_ID", "claude-2")
    live = tmp_path / "claude-state"
    live.mkdir()
    (live / ".credentials.json").write_text(OLD)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(live))
    _fake_exec(monkeypatch, login_flow, _CLAUDE_LOGIN)
    monkeypatch.setattr(login_flow, "POLL_S", 0.02)
    running = iter([1, 1, 0])
    seen_at_check: list[tuple[str, bool]] = []

    async def fake_running(capability: str) -> int:
        assert capability == "agent:claude"
        seen_at_check.append(((live / ".credentials.json").read_text(),
                              await login_gate.login_pending(capability)))
        return next(running)

    async def ok_probe(provider: str) -> LoginReport:
        return LoginReport(True, "a@b.c")

    monkeypatch.setattr(login_gate, "_running", fake_running)
    monkeypatch.setattr(login_flow, "probe", ok_probe)

    async def go() -> None:
        sid = await ls.start_session("claude-sub", "claude-2")
        await ls.claim_requested("claude-sub", "claude-2")
        login = asyncio.create_task(login_flow.run_login("claude-sub", "claude-2", sid, None))

        async def awaiting() -> bool:
            return (await ls.get_login(sid)).state == ls.AWAITING
        await _until(awaiting)
        assert not await login_gate.login_pending("agent:claude")   # runs go on during the sign-in
        assert await ls.submit_code(sid, "good-code") is None
        await asyncio.wait_for(login, 30)
        assert (await ls.get_login(sid)).state == ls.DONE
        assert not await login_gate.login_pending("agent:claude")

    ds.run(go())
    assert seen_at_check == [(OLD, True)] * 3
    assert (live / ".credentials.json").read_text() == "{}"


def test_a_lease_left_by_a_stopped_worker_is_waited_out(tmp_path) -> None:
    async def go() -> None:
        sid = await ls.start_session("codex-sub", "owner")
        await ls.claim_requested("codex-sub", "owner")
        old = await acquire_lease(*login_gate._key("agent:codex"), 0)
        entered: list[str | None] = []

        async def take() -> None:
            async with login_gate.runs_held_back("agent:codex", sid) as held:
                entered.append(await held.problem())

        task = asyncio.create_task(take())
        await asyncio.sleep(0.1)
        assert entered == []
        await release_lease(old)
        await asyncio.wait_for(task, 20)
        assert entered == [None]

    ds.run(go())
