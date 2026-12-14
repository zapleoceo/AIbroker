"""The worker PROCESS is killed while the Claude login is being written; after the next start the
live `.credentials.json` and `.claude.json` are whole: both old or both new. Real child processes,
a fake CLI and fake files in tmp directories only."""
from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

import aibroker
from aibroker.agent import login_install, run_worker

SRC = str(Path(aibroker.__file__).resolve().parents[1])
OLD_CREDENTIALS = '{"claudeAiOauth": {"accessToken": "fake-old"}}'
OLD_STATE = '{"oauthAccount": {"emailAddress": "old@example.com"}, "projects": {"/w": {}}}'

# The fake CLI: writes HALF of each file into the config dir AND the HOME it was given.
_HALF_WRITING_CLI = """
import os, sys, time, pathlib
print('visit: https://claude.com/cai/oauth/authorize?code=true', flush=True)
sys.stdin.readline()
for name in ('CLAUDE_CONFIG_DIR', 'HOME'):
    home = pathlib.Path(os.environ[name])
    (home / '.credentials.json').write_text('{"claudeAiOauth": {"acc')
    (home / '.claude.json').write_text('{"oauthAcc')
pathlib.Path(FLAG).write_text('1')
time.sleep(5)
"""

# The worker: the real login flow on its own database, with the CLI swapped for the fake.
_WORKER = """
import asyncio, sys
from aibroker.agent import login_flow, login_sessions as ls
from aibroker.db import engine, init_engine
from aibroker.db.models import Base

real_exec = asyncio.create_subprocess_exec

async def fake_exec(*argv, **kw):
    kw.pop('start_new_session', None)
    kw['cwd'] = None
    return await real_exec(sys.executable, '-c', CLI, **kw)

async def main():
    await init_engine()
    async with engine._engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    asyncio.create_subprocess_exec = fake_exec
    login_flow.POLL_S = 0.02
    sid = await ls.start_session('claude-sub', 'claude-2')
    await ls.claim_requested('claude-sub', 'claude-2')
    task = asyncio.create_task(login_flow.run_login('claude-sub', 'claude-2', sid, None))
    while (await ls.get_login(sid)).state != ls.AWAITING:
        await asyncio.sleep(0.02)
    await ls.submit_code(sid, 'good-code')
    await task

asyncio.run(main())
"""


def _live(tmp_path: Path) -> Path:
    live = tmp_path / "claude-state"
    live.mkdir()
    (live / ".credentials.json").write_text(OLD_CREDENTIALS)
    (live / ".claude.json").write_text(OLD_STATE)
    return live


def _kill_when(flag: Path, script: str, live: Path, tmp_path: Path) -> None:
    """Run `script` as the worker process and SIGKILL it once `flag` appears."""
    pid = tmp_path / "worker.pid"
    # its own pid: a Windows venv's python.exe is a launcher, and killing that is not enough
    script = f"import os, pathlib\npathlib.Path({str(pid)!r}).write_text(str(os.getpid()))\n{script}"
    env = {**os.environ, "PYTHONPATH": SRC, "CLAUDE_CONFIG_DIR": str(live), "HOME": str(live),
           "AGENT_ACCOUNT_ID": "claude-2",
           "DATABASE_URL": f"sqlite+aiosqlite:///{(tmp_path / 'worker.db').as_posix()}"}
    log = tmp_path / "worker.log"
    with log.open("wb") as out:
        worker = subprocess.Popen([sys.executable, "-c", script], env=env, cwd=tmp_path,
                                  stdout=out, stderr=subprocess.STDOUT)
    try:
        deadline = time.monotonic() + 90
        while not flag.exists():
            assert worker.poll() is None, log.read_text(errors="replace")[-3000:]
            assert time.monotonic() < deadline, log.read_text(errors="replace")[-3000:]
            time.sleep(0.02)
        os.kill(int(pid.read_text()), getattr(signal, "SIGKILL", signal.SIGTERM))
        worker.wait(30)
    finally:
        worker.kill()


def test_killed_while_the_cli_is_writing(tmp_path, monkeypatch) -> None:
    live, flag = _live(tmp_path), tmp_path / "half-written"
    cli = _HALF_WRITING_CLI.replace("FLAG", repr(str(flag)))
    _kill_when(flag, f"CLI = {cli!r}\n{_WORKER}", live, tmp_path)
    for name, old in ((".credentials.json", OLD_CREDENTIALS), (".claude.json", OLD_STATE)):
        assert (live / name).read_text() == old, name
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(live))
    run_worker.recover_logins(("agent:claude",))                      # the next worker start
    assert sorted(p.name for p in live.iterdir()) == [".claude.json", ".credentials.json"]
    assert (live / ".claude.json").read_text() == OLD_STATE
    assert (live / ".credentials.json").read_text() == OLD_CREDENTIALS


NEW_CREDENTIALS = '{"claudeAiOauth": {"accessToken": "fake-new"}}'
NEW_ACCOUNT = {"emailAddress": "new@example.com"}
MERGED_STATE = {**json.loads(OLD_STATE), "oauthAccount": NEW_ACCOUNT}   # the rest is kept

# The worker installing a finished sign-in; it stalls at POINT so the parent can kill it there.
_INSTALL = """
import os, pathlib, time
from aibroker.agent import login_install as li

def stall():
    pathlib.Path(FLAG).write_text('1')
    time.sleep(60)

real_fdopen, real_replace, real_rmtree = os.fdopen, os.replace, li.shutil.rmtree
writes = []

class Half:                                   # writes half of the data, then stalls
    def __init__(self, fh): self.fh = fh
    def __enter__(self): return self
    def __exit__(self, *exc): self.fh.close()
    def write(self, data):
        self.fh.write(data[:len(data) // 2])
        self.fh.flush()
        stall()

def fdopen(fd, *args, **kw):
    fh = real_fdopen(fd, *args, **kw)
    writes.append(1)
    return Half(fh) if POINT == ('credentials-half', 'state-half')[len(writes) - 1] else fh

def replace(src, dst):
    name, moving_in = pathlib.Path(dst).name, pathlib.Path(src).parent.name == li.READY
    if POINT == 'before-commit' and name == li.READY:
        stall()
    if POINT == 'between-moves' and moving_in and name == li.CREDENTIALS:
        stall()
    real_replace(src, dst)
    if POINT == 'after-commit' and name == li.READY:
        stall()

def rmtree(*args, **kw):
    if POINT == 'before-cleanup':
        stall()
    real_rmtree(*args, **kw)

os.fdopen, os.replace, li.shutil.rmtree = fdopen, replace, rmtree
li.install_claude(pathlib.Path(STAGING), pathlib.Path(LIVE))
"""


def _staged(live: Path, state: dict | None = None, credentials: str | None = NEW_CREDENTIALS) -> Path:
    staging = live / ".login-7"
    staging.mkdir()
    if credentials is not None:
        (staging / ".credentials.json").write_text(credentials)
    (staging / ".claude.json").write_text(json.dumps(
        {"oauthAccount": NEW_ACCOUNT, "firstStartTime": "x"} if state is None else state))
    return staging


def _pair(live: Path) -> tuple[str, dict]:
    """Both files, each proven whole (a truncated one would not parse)."""
    credentials = (live / ".credentials.json").read_text()
    json.loads(credentials)
    return credentials, json.loads((live / ".claude.json").read_text())


@pytest.mark.parametrize(("point", "committed"), [
    ("credentials-half", False), ("state-half", False), ("before-commit", False),
    ("after-commit", True), ("between-moves", True), ("before-cleanup", True)])
def test_killed_while_installing(tmp_path, point, committed) -> None:
    live, flag = _live(tmp_path), tmp_path / "stalled"
    staging = _staged(live)
    values = {"FLAG": str(flag), "POINT": point, "STAGING": str(staging), "LIVE": str(live)}
    script = "".join(f"{k} = {v!r}\n" for k, v in values.items()) + _INSTALL
    _kill_when(flag, script, live, tmp_path)

    old = (OLD_CREDENTIALS, json.loads(OLD_STATE))
    credentials, state = _pair(live)                      # already whole, before any recovery
    assert credentials in (OLD_CREDENTIALS, NEW_CREDENTIALS) and state in (old[1], MERGED_STATE)

    login_install.recover(str(live))
    assert _pair(live) == ((NEW_CREDENTIALS, MERGED_STATE) if committed else old)
    assert sorted(p.name for p in live.iterdir()) == [".claude.json", ".credentials.json"]


@pytest.mark.parametrize(("problem", "credentials", "live_state"), [
    ("wrote no credentials", None, OLD_STATE),
    ("unreadable", '{"trunc', OLD_STATE),
    ("not a JSON object", NEW_CREDENTIALS, '{"trunc')])
def test_an_unusable_sign_in_or_live_file_changes_nothing(tmp_path, problem, credentials,
                                                          live_state) -> None:
    live = _live(tmp_path)
    (live / ".claude.json").write_text(live_state)
    assert problem in login_install.install_claude(_staged(live, credentials=credentials), live)
    assert (live / ".credentials.json").read_text() == OLD_CREDENTIALS
    assert (live / ".claude.json").read_text() == live_state
    assert not (live / login_install.READY).exists()


def test_an_install_that_failed_after_its_commit_is_finished_first(tmp_path, monkeypatch) -> None:
    live = _live(tmp_path)

    def full_disk(path: Path) -> None:
        raise OSError("no space")

    with monkeypatch.context() as broken:
        broken.setattr(login_install, "_move_in", full_disk)
        with pytest.raises(OSError):
            login_install.install_claude(_staged(live), live)
    assert _pair(live) == (OLD_CREDENTIALS, json.loads(OLD_STATE))
    (live / ".login-8").mkdir()
    assert "no credentials" in login_install.install_claude(live / ".login-8", live)
    assert _pair(live) == (NEW_CREDENTIALS, MERGED_STATE)


@pytest.mark.parametrize("missing", ["account-key", "state-file"])
def test_a_sign_in_without_the_account_file_keeps_the_old_pair(tmp_path, missing) -> None:
    live = _live(tmp_path)
    staging = _staged(live, state={"x": 1})
    if missing == "state-file":
        (staging / ".claude.json").unlink()
    assert "no account details" in login_install.install_claude(staging, live)
    assert _pair(live) == (OLD_CREDENTIALS, json.loads(OLD_STATE))
    assert not (live / login_install.READY).exists()


def test_install_without_a_live_state(tmp_path) -> None:
    live = _live(tmp_path)
    (live / ".claude.json").unlink()
    assert login_install.install_claude(_staged(live), live) is None
    assert _pair(live)[1] == {"oauthAccount": NEW_ACCOUNT, "firstStartTime": "x"}


async def test_the_worker_recovers_before_it_claims(monkeypatch, tmp_path) -> None:
    order: list[str] = []

    async def nothing(*_args, **_kw):
        return None

    async def login(*_args, **_kw):
        order.append("login")

    async def claim(*_args, **_kw):
        await asyncio.sleep(0)
        order.append("claim")

    for name in ("init_engine", "close_engine", "start_worker_rpc", "stop_worker_rpc",
                 "refresh_access", "access_refresh_loop"):
        monkeypatch.setattr(run_worker, name, nothing)
    monkeypatch.setattr(run_worker, "configure_logging", lambda: None)
    monkeypatch.setattr(run_worker, "set_non_dumpable", lambda: True)
    monkeypatch.setattr(run_worker, "worker_capabilities", lambda: ("agent:claude",))
    monkeypatch.setattr(run_worker, "recover", lambda home: order.append(f"recover {home}"))
    monkeypatch.setattr(run_worker, "login_loop", login)
    monkeypatch.setattr(run_worker, "agent_worker_loop", claim)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    await run_worker.run_worker()
    assert order == [f"recover {tmp_path}", "login", "claim"]
