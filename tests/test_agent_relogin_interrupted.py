"""A re-login whose lease is lost or whose session is cancelled, while it waits or while the
credentials are written, leaves the old login and lets the runs go. A re-login of one account
never pauses or touches another. Fake CLIs and fake credential files in tmp directories only."""
from __future__ import annotations

import asyncio
import contextlib
import json

import pytest

from aibroker.agent import login_flow, login_gate
from aibroker.agent import login_sessions as ls
from aibroker.agent.lock import acquire_lease, release_lease
from aibroker.agent.login_identity import LoginReport
from aibroker.agent.worker import claim_agent_runs
from aibroker.config import get_settings
from tests import dash_seed as ds
from tests.test_agent_relogin_race import (
    NEW,
    OLD,
    _job,
    _login_until_code_sent,
    _queued_run,
    _set_status,
    _setup,  # noqa: F401 - the autouse fixture of the sibling module
    _until,
    _waiting,
)

__all__ = ["_setup"]    # re-exported: pytest picks the fixture up by name
from tests.test_subscription_logins import _codex_env, _fake_exec

LOSSES = ("expired", "taken_over", "unreachable")
EVENTS = ("cancelled", *LOSSES)

# Fake `claude auth login`: writes HALF of each file into the config dir it was given, then hangs
# or (once `go` appears) finishes them and exits 0.
_CLAUDE_WRITES = """
import os, sys, time, pathlib
print('visit: https://claude.com/cai/oauth/authorize?code=true', flush=True)
sys.stdin.readline()
cfg, marks = pathlib.Path(os.environ['CLAUDE_CONFIG_DIR']), pathlib.Path(MARKS)
(cfg / '.credentials.json').write_text('{"ne')
(cfg / '.claude.json').write_text('{"oau')
(marks / 'code-received').write_text('1')
for _ in range(600):
    if (marks / 'go').exists():
        (cfg / '.credentials.json').write_text('{"new": true}')
        (cfg / '.claude.json').write_text('{"oauthAccount": "new"}')
        sys.exit(0)
    time.sleep(0.05)
"""
OLD_STATE = '{"oauthAccount": "old", "projects": {}}'


@pytest.fixture
def leases(monkeypatch):
    """Every lease the re-login takes, so a test can take it away."""
    taken: list = []
    real = login_gate.session_lock

    @contextlib.asynccontextmanager
    async def spy(*args, **kw):
        async with real(*args, **kw) as lease:
            taken.append(lease)
            yield lease

    monkeypatch.setattr(login_gate, "session_lock", spy)
    return taken


async def _strike(how: str, sid: int, leases: list) -> None:
    if how == "cancelled":
        assert await ls.cancel_session(sid)
        return
    lease = leases[-1]
    if how == "unreachable":             # what the heartbeat does when it cannot renew
        lease.lost.set()
        return
    await release_lease(lease)           # "expired": nobody holds it, the worker claims again
    if how == "taken_over":
        assert await acquire_lease(lease.account_id, lease.session_id, 99)


async def _assert_outcome(how: str, sid: int, capability: str) -> None:
    row = await ls.get_login(sid)
    if how == "cancelled":
        assert row.state == ls.CANCELLED
    else:
        assert row.state == ls.FAILED and "lost" in row.message
    # our hold is gone; a lease somebody else took over is not ours to release
    assert await login_gate.login_pending(capability) is (how == "taken_over")


def _claude_home(monkeypatch, tmp_path, account: str = "claude-2"):
    monkeypatch.setattr(get_settings(), "AGENT_ACCOUNT_ID", account)
    home, marks = tmp_path / account, tmp_path / f"marks-{account}"
    home.mkdir()
    marks.mkdir()
    (home / ".credentials.json").write_text(OLD)
    (home / ".claude.json").write_text(OLD_STATE)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    _fake_exec(monkeypatch, login_flow, _CLAUDE_WRITES.replace("MARKS", repr(str(marks))))
    monkeypatch.setattr(login_flow, "POLL_S", 0.02)

    async def ok_probe(provider: str) -> LoginReport:      # the old login still works
        return LoginReport(True, "a@b.c")

    monkeypatch.setattr(login_flow, "probe", ok_probe)
    return home, marks


def _untouched(home) -> None:
    assert (home / ".credentials.json").read_text() == OLD
    assert (home / ".claude.json").read_text() == OLD_STATE
    assert sorted(p.name for p in home.iterdir()) == [".claude.json", ".credentials.json"]


async def _start_claude() -> tuple[int, asyncio.Task]:
    sid = await ls.start_session("claude-sub", "claude-2")
    await ls.claim_requested("claude-sub", "claude-2")
    return sid, asyncio.create_task(login_flow.run_login("claude-sub", "claude-2", sid, None))


async def _state(sid: int, state: str) -> None:
    async def reached() -> bool:
        return (await ls.get_login(sid)).state == state
    await _until(reached)


async def _sign_in(marks, *, finish: bool = True) -> tuple[int, asyncio.Task]:
    """A Claude sign-in with the code fed; the CLI has half-written its (staging) files."""
    sid, login = await _start_claude()
    await _state(sid, ls.AWAITING)
    assert await ls.submit_code(sid, "good-code") is None
    await _file(marks / "code-received")
    if finish:
        (marks / "go").write_text("1")
    return sid, login


async def _file(path) -> None:
    async def there() -> bool:
        return path.exists()
    await _until(there)


# ─── Codex ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("how", EVENTS)
def test_codex_interrupted_while_waiting(monkeypatch, tmp_path, leases, how) -> None:
    live, _, _ = _codex_env(monkeypatch, tmp_path)

    async def go() -> None:
        running = await _queued_run(9800)
        assert await claim_agent_runs("agent:codex", 1) == [running]
        sid, login = await _login_until_code_sent()
        await _waiting(sid)
        await _strike(how, sid, leases)
        await asyncio.wait_for(login, 15)               # at once, not after the running jobs
        await _assert_outcome(how, sid, "agent:codex")
        if how != "taken_over":
            queued = await _queued_run(9801)
            assert await claim_agent_runs("agent:codex", 1) == [queued]

    ds.run(go())
    assert (live / "auth.json").read_text() == OLD
    assert not list(live.glob(".login-*"))


@pytest.mark.parametrize("how", EVENTS)
def test_codex_interrupted_before_the_write(monkeypatch, tmp_path, leases, how) -> None:
    """The wait is over (nothing runs) and the swap is next: it must not happen."""
    live, _, _ = _codex_env(monkeypatch, tmp_path)
    real = login_gate._running
    struck: list[int] = []

    async def go() -> None:
        sid_box: list[int] = []

        async def idle_then_struck(capability: str) -> int:
            count = await real(capability)
            if not count and not struck:
                struck.append(1)
                await _strike(how, sid_box[0], leases)
            return count

        monkeypatch.setattr(login_gate, "_running", idle_then_struck)
        sid, login = await _login_until_code_sent()
        sid_box.append(sid)
        await asyncio.wait_for(login, 15)
        assert struck
        await _assert_outcome(how, sid, "agent:codex")

    ds.run(go())
    assert (live / "auth.json").read_text() == OLD
    assert not list(live.glob(".login-*"))


def test_codex_failed_swap_keeps_the_old_login(monkeypatch, tmp_path) -> None:
    live, _, _ = _codex_env(monkeypatch, tmp_path)
    real = login_flow.os.replace

    def broken(src, dst):
        if str(dst).endswith("auth.json"):
            raise OSError("disk full")
        return real(src, dst)

    monkeypatch.setattr(login_flow.os, "replace", broken)

    async def go() -> None:
        sid, login = await _login_until_code_sent()
        await asyncio.wait_for(login, 15)
        assert (await ls.get_login(sid)).state == ls.FAILED      # not "signed in"
        assert not await login_gate.login_pending("agent:codex")

    ds.run(go())
    assert (live / "auth.json").read_text() == OLD
    assert not list(live.glob(".login-*"))


# ─── Claude ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("how", EVENTS)
def test_claude_interrupted_while_waiting(monkeypatch, tmp_path, leases, how) -> None:
    home, marks = _claude_home(monkeypatch, tmp_path)

    async def go() -> None:
        running = await _queued_run(9810, "agent:claude", "claude-2")
        assert await claim_agent_runs("agent:claude", 1) == [running]
        sid, login = await _sign_in(marks)
        await _waiting(sid)
        await _strike(how, sid, leases)
        await asyncio.wait_for(login, 15)
        await _assert_outcome(how, sid, "agent:claude")

    ds.run(go())
    _untouched(home)


@pytest.mark.parametrize("how", EVENTS)
def test_claude_interrupted_before_the_write(monkeypatch, tmp_path, leases, how) -> None:
    home, marks = _claude_home(monkeypatch, tmp_path)
    real = login_gate._running
    struck: list[int] = []

    async def go() -> None:
        sid_box: list[int] = []

        async def idle_then_struck(capability: str) -> int:
            count = await real(capability)
            if not count and not struck:
                struck.append(1)
                await _strike(how, sid_box[0], leases)
            return count

        monkeypatch.setattr(login_gate, "_running", idle_then_struck)
        sid, login = await _sign_in(marks, finish=False)
        sid_box.append(sid)
        (marks / "go").write_text("1")
        await asyncio.wait_for(login, 15)
        assert struck
        await _assert_outcome(how, sid, "agent:claude")

    ds.run(go())
    _untouched(home)


def test_claude_cancelled_while_the_cli_is_writing(monkeypatch, tmp_path) -> None:
    home, marks = _claude_home(monkeypatch, tmp_path)

    async def go() -> None:
        sid, login = await _sign_in(marks, finish=False)    # half a file in the staging dir
        assert not await login_gate.login_pending("agent:claude")
        assert await ls.cancel_session(sid)
        await asyncio.wait_for(login, 20)
        assert (await ls.get_login(sid)).state == ls.CANCELLED

    ds.run(go())
    _untouched(home)


def test_claude_success_replaces_only_the_login(monkeypatch, tmp_path) -> None:
    home, marks = _claude_home(monkeypatch, tmp_path)

    async def go() -> None:
        sid, login = await _sign_in(marks)
        await asyncio.wait_for(login, 20)
        assert (await ls.get_login(sid)).state == ls.DONE

    ds.run(go())
    assert (home / ".credentials.json").read_text() == NEW
    assert json.loads((home / ".claude.json").read_text()) == {"oauthAccount": "new", "projects": {}}
    assert sorted(p.name for p in home.iterdir()) == [".claude.json", ".credentials.json"]


# ─── the neighbouring account and lane ──────────────────────────────────────


def test_a_relogin_neither_pauses_nor_touches_the_other_account(monkeypatch, tmp_path) -> None:
    other = tmp_path / "owner"
    other.mkdir()
    (other / ".credentials.json").write_text(OLD)
    before = (other / ".credentials.json").stat().st_mtime_ns
    home, marks = _claude_home(monkeypatch, tmp_path)       # the claude-2 worker

    def as_worker(account: str) -> None:
        monkeypatch.setattr(get_settings(), "AGENT_ACCOUNT_ID", account)

    async def go() -> None:
        # jobs of the neighbours run all along: they do not delay this re-login
        busy_owner = await _queued_run(9830, "agent:claude", "owner")
        busy_codex = await _queued_run(9831)
        own = await _queued_run(9835, "agent:claude", "claude-2")
        for run_id in (busy_owner, busy_codex, own):
            await _set_status(run_id, "running")
        sid, login = await _sign_in(marks)
        await _waiting(sid)                                 # only for its own job

        mine = await _queued_run(9832, "agent:claude", "claude-2")
        assert await claim_agent_runs("agent:claude", 5) == []
        theirs = await _queued_run(9833, "agent:claude", "owner")
        as_worker("owner")
        assert await claim_agent_runs("agent:claude", 5) == [theirs]
        as_worker("")                                        # the Codex worker
        codex = await _queued_run(9834)
        assert await claim_agent_runs("agent:codex", 5) == [codex]
        assert (await _job(mine)).status == "pending"

        as_worker("claude-2")
        await _set_status(own, "done")
        await asyncio.wait_for(login, 20)
        assert (await ls.get_login(sid)).state == ls.DONE

    ds.run(go())
    assert (home / ".credentials.json").read_text() == NEW
    assert (other / ".credentials.json").read_text() == OLD
    assert (other / ".credentials.json").stat().st_mtime_ns == before
    assert sorted(p.name for p in other.iterdir()) == [".credentials.json"]


def test_a_codex_relogin_does_not_pause_claude(monkeypatch, tmp_path) -> None:
    _codex_env(monkeypatch, tmp_path)

    async def go() -> None:
        codex = await _queued_run(9840)
        assert await claim_agent_runs("agent:codex", 1) == [codex]
        sid, login = await _login_until_code_sent()
        await _waiting(sid)
        claude = await _queued_run(9841, "agent:claude", "owner")
        monkeypatch.setattr(get_settings(), "AGENT_ACCOUNT_ID", "owner")
        assert await claim_agent_runs("agent:claude", 1) == [claude]
        monkeypatch.setattr(get_settings(), "AGENT_ACCOUNT_ID", "")
        await _set_status(codex, "done")
        await asyncio.wait_for(login, 20)

    ds.run(go())
