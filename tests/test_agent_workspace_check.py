"""POST /v1/agent/executor/workspace-check: the API's refusals, the worker's fetch, and the RPC between
them. The API never touches git: in the route tests the worker's answer is stubbed."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert

from aibroker.agent import executor_check, rpc, run_workspace
from aibroker.agent.constants import AGENT_SCOPE
from aibroker.agent.executor_profile import ExecutorRepo
from aibroker.agent.executor_repo import ExecutorRepoError, project_git_dir
from aibroker.agent.runs import create_run
from aibroker.auth import generate_project_key, hash_project_key
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import ProjectRow
from aibroker.main import app
from aibroker.routes import agent as agent_routes

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
posix = pytest.mark.skipif(os.name != "posix", reason="Unix sockets require Linux")
URL = "/v1/agent/executor/workspace-check"
NONCE = "nonce_ABC-0123456789"
HEAD = "a" * 40
_PID = [18600]


@pytest.fixture(autouse=True)
def profile(monkeypatch, tmp_path):
    s = get_settings()
    monkeypatch.setattr(s, "AGENT_EXECUTOR_ALLOW_FILE_REMOTES", True)
    monkeypatch.setattr(s, "AGENT_EXECUTOR_WORKSPACE_ROOT", str(tmp_path / "exec"))
    monkeypatch.setattr(s, "AGENT_EXECUTOR_REPOS", json.dumps(
        {"vera3": {"url": (tmp_path / "o" / "up.git").as_uri(), "project_ids": [7]},
         "sim": {"url": (tmp_path / "o" / "sim.git").as_uri(), "project_ids": [9]}}))
    monkeypatch.setattr(s, "AGENT_EXECUTOR_SLOTS", 1)
    monkeypatch.setattr(s, "AGENT_EXECUTOR_GIT_TIMEOUT_S", 60.0)
    monkeypatch.setattr(s, "AGENT_EXECUTOR_MIN_FREE_MB", 0)
    monkeypatch.setattr(s, "AGENT_SUBSCRIPTION_CODEX_ENABLED", True)
    state = (executor_check._RUNNING, executor_check._LAST_START, run_workspace._BUSY,
             run_workspace._STORE_LOCKS)
    for one in state:
        one.clear()
    yield s
    for one in state:
        one.clear()


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t",
                           "-c", "commit.gpgsign=false", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


def _push(clone: Path, text: str) -> str:
    (clone / "README").write_text(text)
    _git(clone, "add", "README")
    _git(clone, "commit", "-m", text)
    _git(clone, "push", "origin", "HEAD:master")
    return _git(clone, "rev-parse", "HEAD")


@pytest.fixture
def work(tmp_path) -> Path:
    """A clone of the bare repo behind `vera3`, with one pushed commit on master."""
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    bare, clone = tmp_path / "o" / "up.git", tmp_path / "work"
    bare.parent.mkdir()
    _git(tmp_path, "init", "--bare", "-b", "master", str(bare))
    _git(tmp_path, "clone", str(bare), str(clone))
    _push(clone, "v1 text")
    return clone


# --- the worker ---------------------------------------------------------------


def test_slug_is_owner_and_name():
    assert ExecutorRepo("v", "git@github.com:owner/repo.name.git").slug == "owner/repo.name"


@needs_git
async def test_check_fetches_again_and_never_opens_the_workspace(monkeypatch, tmp_path, work):
    monkeypatch.setattr(executor_check, "CHECK_EVERY_S", 0.0)
    code, first = await executor_check.check_workspace("agent:codex", 7, "vera3")
    head = _git(work, "rev-parse", "HEAD")
    assert (code, first) == (200, {"repo": "o/up", "branch": "master", "local_head": head,
                                   "remote_head": head})
    ws = tmp_path / "exec" / "vera3"
    assert not ws.exists() and project_git_dir(ws).is_dir()
    ws.mkdir()
    (ws / "left").write_text("by an earlier run")
    newer = _push(work, "v2 longer text")
    code, second = await executor_check.check_workspace("agent:codex", 7, "vera3")
    assert code == 200 and second["local_head"] == second["remote_head"] == newer != head
    assert (ws / "left").read_text() == "by an earlier run"


@pytest.mark.parametrize("capability, pid, key, code", [
    ("agent:claude", 7, "vera3", 503), ("agent:codex", 9, "vera3", 403),
    ("agent:codex", 7, "nope", 403), ("agent:codex", 7, "../x", 403)])
async def test_the_worker_checks_the_binding_itself(monkeypatch, capability, pid, key, code):
    async def never(*_a):
        raise AssertionError("no git for a refused check")

    monkeypatch.setattr(executor_check, "read_project_heads", never)
    assert (await executor_check.check_workspace(capability, pid, key))[0] == code


async def test_a_project_held_by_a_run_is_busy_only_without_parallel_runs(monkeypatch):
    asked = []

    async def heads(path, *_a):
        asked.append(path.name)
        return HEAD, HEAD

    monkeypatch.setattr(executor_check, "read_project_heads", heads)
    run_workspace._BUSY["vera3"] = 1
    monkeypatch.setattr(executor_check, "parallel_runs", lambda _c: False)
    assert (await executor_check.check_workspace("agent:codex", 7, "vera3"))[0] == 409 and asked == []
    monkeypatch.undo()
    monkeypatch.setattr(executor_check, "read_project_heads", heads)


async def test_checks_are_rate_limited_per_project(monkeypatch):
    async def heads(*_a):
        return HEAD, HEAD

    monkeypatch.setattr(executor_check, "read_project_heads", heads)
    assert (await executor_check.check_workspace("agent:codex", 7, "vera3"))[0] == 200
    code, body = await executor_check.check_workspace("agent:codex", 7, "vera3")
    assert code == 429 and 1 <= body["retry_after_s"] <= 10
    assert (await executor_check.check_workspace("agent:codex", 9, "sim"))[0] == 200


async def test_the_caller_gets_a_timeout_while_the_fetch_goes_on(monkeypatch):
    go = asyncio.Event()

    async def heads(*_a):
        await go.wait()
        return HEAD, HEAD

    monkeypatch.setattr(executor_check, "read_project_heads", heads)
    monkeypatch.setattr(executor_check, "CHECK_WAIT_S", 0.02)
    monkeypatch.setattr(executor_check, "CHECK_EVERY_S", 0.0)
    assert (await executor_check.check_workspace("agent:codex", 7, "vera3"))[0] == 504
    assert (await executor_check.check_workspace("agent:codex", 7, "vera3"))[0] == 429   # one at a time
    task = executor_check._RUNNING["vera3"]
    go.set()
    assert await task == (HEAD, HEAD)


async def test_a_run_waits_for_a_check_and_a_check_never_overtakes_a_run(monkeypatch):
    order: list[str] = []
    started, go = asyncio.Event(), asyncio.Event()

    async def heads(*_a):
        started.set()
        await go.wait()
        order.append("check")
        return HEAD, HEAD

    async def sync(*_a):
        order.append("sync")
        raise ExecutorRepoError("enough")

    monkeypatch.setattr(executor_check, "read_project_heads", heads)
    monkeypatch.setattr(run_workspace, "sync_project_repo", sync)
    check = asyncio.create_task(executor_check.check_workspace("agent:codex", 7, "vera3"))
    await started.wait()
    ws = run_workspace.open_run_workspace("", 1, "vera3")
    run = asyncio.create_task(run_workspace.prepare_run_workspace(ws, project_id=7,
                                                                  capability="agent:codex"))
    await asyncio.sleep(0.02)
    assert order == []
    go.set()
    assert (await check)[0] == 200
    assert (await run).error_class == "workspace_sync_failed" and order == ["check", "sync"]
    # the run still holds the directory: a check that had chosen it before stops at the store
    cfg = executor_check.executor_profile_config()

    async def chosen(*_a, **_k):
        return 1

    monkeypatch.setattr(executor_check, "free_slot", chosen)
    with pytest.raises(executor_check._InUse):
        await executor_check._heads(cfg, cfg.repos["vera3"], "agent:codex")


@pytest.mark.parametrize("error, text", [
    (ExecutorRepoError("git fetch failed with exit code 128"), "exit code 128"),
    (PermissionError(13, "denied", "/secret/path"), "filesystem")])
async def test_a_failed_check_names_no_path_and_does_not_raise(monkeypatch, error, text):
    async def heads(*_a):
        raise error

    monkeypatch.setattr(executor_check, "read_project_heads", heads)
    code, body = await executor_check.check_workspace("agent:codex", 7, "vera3")
    assert code == 502 and text in body["error"] and "/secret" not in body["error"]


async def test_a_check_on_a_full_disk_fetches_nothing(profile, monkeypatch):
    async def never(*_a):
        raise AssertionError("the first check would build the whole store")

    monkeypatch.setattr(executor_check, "read_project_heads", never)
    monkeypatch.setattr(profile, "AGENT_EXECUTOR_MIN_FREE_MB", 10**9)
    code, body = await executor_check.check_workspace("agent:codex", 7, "vera3")
    assert code == 502 and "disk" in body["error"]


async def test_worker_shutdown_ends_a_check(monkeypatch):
    async def heads(*_a):
        await asyncio.Event().wait()

    monkeypatch.setattr(executor_check, "read_project_heads", heads)
    check = asyncio.create_task(executor_check.check_workspace("agent:codex", 7, "vera3"))
    await asyncio.sleep(0.02)
    await executor_check.stop_checks()
    assert (await check)[0] == 503 and not executor_check._RUNNING


# --- the private socket -------------------------------------------------------


@posix
async def test_the_check_crosses_the_worker_socket(monkeypatch, tmp_path):
    async def heads(*_a):
        return HEAD, HEAD

    monkeypatch.setattr(executor_check, "read_project_heads", heads)
    directory = tmp_path / "rpc"
    directory.mkdir(mode=0o700)
    monkeypatch.setitem(rpc.RPC_SOCKETS, "agent:codex", directory / "worker.sock")
    assert (await rpc.request_workspace_check("agent:codex", 7, "vera3"))[0] == 503   # no worker
    server = await rpc.start_worker_rpc("agent:codex", asyncio.Event())
    try:
        code, body = await rpc.request_workspace_check("agent:codex", 7, "vera3")
        assert code == 200 and body["local_head"] == HEAD
        assert (await rpc.request_workspace_check("agent:codex", 7, "vera3"))[0] == 429
    finally:
        await rpc.stop_worker_rpc(server, "agent:codex")


# --- the public route ---------------------------------------------------------


async def _project(monkeypatch, *, bind: bool = True) -> tuple[dict[str, str], int]:
    _PID[0] += 1
    pid, plain = _PID[0], generate_project_key()
    async with get_session() as db:
        await db.execute(insert(ProjectRow).values(
            id=pid, name=f"wc_{pid}", project_key_hash=hash_project_key(plain),
            project_key_prefix=plain[:12], allowed_scopes=[AGENT_SCOPE], is_active=True, notes=""))
    if bind:
        s = get_settings()
        repos = json.loads(s.AGENT_EXECUTOR_REPOS)
        repos["vera3"]["project_ids"].append(pid)
        monkeypatch.setattr(s, "AGENT_EXECUTOR_REPOS", json.dumps(repos))
    return {"X-Project-Key": plain}, pid


def _worker(monkeypatch, code: int = 200, body: dict[str, object] | None = None) -> list[tuple]:
    calls: list[tuple] = []

    async def ask(*args):
        calls.append(args)
        return code, body or {"repo": "o/up", "branch": "master", "local_head": HEAD,
                              "remote_head": HEAD}

    monkeypatch.setattr(agent_routes, "request_workspace_check", ask)
    return calls


async def _post(headers: dict[str, str], **change: object):
    body = {"capability": "agent:codex", "project_key": "vera3", "nonce": NONCE, **change}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        return await c.post(URL, json=body, headers=headers)


async def test_the_answer_has_exactly_the_agreed_fields(monkeypatch, caplog):
    calls = _worker(monkeypatch)
    headers, pid = await _project(monkeypatch)
    with caplog.at_level(logging.INFO):
        r = await _post(headers)
    assert r.status_code == 200
    assert r.json() == {"project_key": "vera3", "repo": "o/up", "branch": "master",
                        "local_head": HEAD, "remote_head": HEAD, "nonce": NONCE}
    assert calls == [("agent:codex", pid, "vera3")]          # the nonce stays in the API
    assert NONCE not in caplog.text


async def test_refusals_match_submit_and_never_reach_the_worker(monkeypatch):
    calls = _worker(monkeypatch)
    headers, _ = await _project(monkeypatch)
    stranger, _ = await _project(monkeypatch, bind=False)
    for who, change, code in (
            ({}, {}, 401), (stranger, {}, 403), (headers, {"project_key": "sim"}, 403),
            (headers, {"project_key": "other"}, 422), (headers, {"capability": "agent:claude"}, 503),
            (headers, {"nonce": "short"}, 422), (headers, {"nonce": "x" * 201}, 422),
            (headers, {"nonce": "has a space in the text"}, 422)):
        assert (await _post(who, **change)).status_code == code, change
    monkeypatch.setattr(get_settings(), "AGENT_SUBSCRIPTION_CODEX_ENABLED", False)
    assert (await _post(headers)).status_code == 503
    assert calls == []


async def test_an_unfinished_codex_run_does_not_refuse_the_check(monkeypatch):
    calls = _worker(monkeypatch)
    headers, pid = await _project(monkeypatch)
    await create_run(
        project=SimpleNamespace(id=pid, total_request_cap=None), capability="agent:codex", prompt="p",
        task_id="T", account_id="acc", session_id=None, idempotency_key=None, wall_timeout_s=30,
        idle_timeout_s=30, allowed_tools=[], executor_project_key="vera3")
    assert (await _post(headers)).status_code == 200 and len(calls) == 1


@pytest.mark.parametrize("code", [403, 409, 429, 502, 503, 504])
async def test_the_workers_refusal_is_passed_on(monkeypatch, code):
    extra = {"retry_after_s": 7} if code == 429 else {}
    _worker(monkeypatch, code, {"error": "why", **extra})
    headers, _ = await _project(monkeypatch)
    r = await _post(headers)
    assert r.status_code == code and r.json()["detail"] == "why"
    assert r.headers.get("Retry-After") == ("7" if code == 429 else None)
