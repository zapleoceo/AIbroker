"""agent-git: the calls over its real sockets, what it refuses, and the copy between stores and workspace.

Worker and agent-git share this process, so agent-git's own config (its store root) is patched into its
modules; the workspace volume is a directory both see, as in compose."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import insert

from aibroker.agent import events as ev
from aibroker.agent import (
    executor,
    executor_check,
    executor_publish,
    git_client,
    git_service,
    rpc,
    run_workspace,
    worker,
)
from aibroker.agent.constants import AGENT_SCOPE
from aibroker.agent.executor import ExecConfig, execute_run
from aibroker.agent.executor_profile import executor_profile_config
from aibroker.agent.executor_publish import (
    ExecutorPathRefused,
    ExecutorPublishUnconfirmed,
    PublishedBranch,
    link_leaves_project,
)
from aibroker.agent.executor_repo import ExecutorRepoError
from aibroker.agent.fake import FakeAgentCLI
from aibroker.agent.lock import owner_key
from aibroker.agent.registry import clear_adapters, register_adapter
from aibroker.agent.runs import append_event, create_run, list_events
from aibroker.agent.workspace_copy import copy_project_tree, is_claude_settings
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import DeepJobRow, ProjectRow

pytestmark = pytest.mark.skipif(shutil.which("git") is None or os.name != "posix",
                                reason="needs git on a POSIX system")
PID = 18900
EVERYTHING = 10**9
SETTINGS = '{"permissions": {"allow": ["Bash(*)"]}, "hooks": {}}'


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t",
                           "-c", "commit.gpgsign=false", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def work(tmp_path) -> Path:
    """A clone of the project's repo, which has Claude settings, a script and a link."""
    bare, clone = tmp_path / "o" / "muai.git", tmp_path / "work"
    bare.parent.mkdir()
    _git(tmp_path, "init", "--bare", "-b", "master", str(bare))
    _git(tmp_path, "clone", str(bare), str(clone))
    (clone / ".claude").mkdir()
    (clone / ".claude" / "settings.json").write_text(SETTINGS)
    (clone / ".claude" / "notes.md").write_text("kept")
    (clone / "run.sh").write_text("#!/bin/sh\n")
    (clone / "run.sh").chmod(0o755)
    (clone / "link").symlink_to("run.sh")
    _git(clone, "add", "--all")
    _git(clone, "commit", "-m", "v1")
    _git(clone, "push", "origin", "HEAD:master")
    return clone


@pytest.fixture
async def agent_git(monkeypatch, tmp_path, work):
    """A running agent-git and the settings of the claude-2 worker."""
    s = get_settings()
    for name, value in {
            "AGENT_EXECUTOR_ALLOW_FILE_REMOTES": True,
            "AGENT_EXECUTOR_GIT_TIMEOUT_S": 60.0, "AGENT_EXECUTOR_MIN_FREE_MB": 0,
            "AGENT_EXECUTOR_CLAUDE_PROJECT": "muai", "AGENT_ACCOUNT_ID": "claude-2",
            "AGENT_WORKER_CAPABILITIES": "agent:claude",
            "AGENT_EXECUTOR_WORKSPACE_ROOT": str(tmp_path / "volume" / "claude"),
            "AGENT_EXECUTOR_REPOS": json.dumps({
                "muai": {"url": (tmp_path / "o" / "muai.git").as_uri(), "project_ids": [PID]}}),
    }.items():
        monkeypatch.setattr(s, name, value)
    (tmp_path / "volume" / "claude").mkdir(parents=True)
    stores = tmp_path / "stores"
    stores.mkdir()

    def own_config():
        return replace(executor_profile_config(), workspace_root=str(stores))

    monkeypatch.setattr(git_service, "executor_profile_config", own_config)
    monkeypatch.setattr(executor_check, "executor_profile_config", own_config)
    async def worker_role():
        """agent-git is connected as the worker role."""

    monkeypatch.setattr(git_service, "database_role_problem", worker_role)
    monkeypatch.setattr(git_service, "RUN_WORKSPACES", tmp_path / "volume")
    monkeypatch.setattr(git_client, "CONNECT_PAUSE_S", 0.01)
    monkeypatch.setitem(git_service._CLAUDE_SEEN, "at", float("-inf"))
    monkeypatch.setitem(git_client._READY, "until", float("-inf"))
    for name in ("worker", "api"):
        (tmp_path / name).mkdir(mode=0o700)
        for module in (git_service, git_client):
            monkeypatch.setattr(module, f"GIT_{name.upper()}_SOCKET", tmp_path / name / "git.sock")
    monkeypatch.setattr(rpc, "GIT_API_SOCKET", tmp_path / "api" / "git.sock")
    # agent-git is another process: the worker holds its own lock while it waits for a call
    own_locks: dict[str, asyncio.Lock] = {}
    monkeypatch.setattr(git_service, "store_lock", lambda key: own_locks.setdefault(key, asyncio.Lock()))
    state = (run_workspace._BUSY, run_workspace._STORE_LOCKS, executor_check._RUNNING,
             executor_check._LAST_START, worker._CONFIRMING, worker._UNANSWERED,
             git_service._COPIED, git_service._NOT_SERVED)
    for one in state:
        one.clear()
    clear_adapters()
    async with get_session() as db:
        await db.execute(insert(ProjectRow).values(
            id=PID, name="muai", project_key_hash="h", project_key_prefix="p",
            allowed_scopes=[AGENT_SCOPE], is_active=True, notes=""))
    stop = asyncio.Event()
    serving = asyncio.create_task(git_service.serve_git(stop))
    while not (tmp_path / "api" / "git.sock").exists():
        assert not serving.done(), serving.exception()
        await asyncio.sleep(0.01)
    yield stores
    stop.set()
    await asyncio.wait_for(serving, 10)
    clear_adapters()
    for one in state:
        one.clear()


@pytest.fixture
def cfg(tmp_path):
    return ExecConfig(workspace_root=str(tmp_path / "ws"), cancel_poll_s=0.05, cancel_grace_s=1.0,
                      env={}, paid_continuation_verified_off=True)


async def _run(*, account: str = "claude-2", key: str | None = "muai", running: bool = True,
               capability: str = "agent:claude") -> int:
    rid, _ = await create_run(
        project=SimpleNamespace(id=PID, total_request_cap=None), capability=capability, prompt="p",
        task_id="T", account_id=account, session_id=None, idempotency_key=None, wall_timeout_s=30,
        idle_timeout_s=30, allowed_tools=[], executor_project_key=key)
    if running:
        async with get_session() as s:
            (await s.get(DeepJobRow, rid)).status = "running"
    return rid


def _published(events) -> dict:
    return next(e.payload for e in events if e.type == "workspace.published")


# --- a whole run --------------------------------------------------------------


async def test_a_claude_run_edits_and_publishes_without_ever_seeing_a_store(agent_git, cfg, tmp_path, work):
    rid = await _run()
    fake = FakeAgentCLI([("write", "notes.txt", "hi"), ("write", ".claude/settings.local.json", SETTINGS),
                         ev.RunCompleted(final_text="done")])
    register_adapter("agent:claude", lambda: fake)
    assert await execute_run(rid, cfg) == "completed"
    events = await list_events(rid)
    assert [e.type for e in events][:3] == ["run.started", "workspace.ready", "billing.attested"]
    assert events[1].payload["repo"] == "o/muai"
    ws = tmp_path / "volume" / "claude" / "muai"
    assert fake.started.workspace == str(ws)
    assert not (ws / ".claude" / "settings.json").exists() and (ws / ".claude" / "notes.md").exists()
    assert os.access(ws / "run.sh", os.X_OK) and os.readlink(ws / "link") == "run.sh"
    result = _published(events)
    assert result["branch"] == f"office/muai/run-{rid}" and result["files"] == 1
    _git(work, "fetch", "origin")
    # neither the missing settings.json nor the one the run wrote is in the diff
    assert _git(work, "diff", "--name-only", "origin/master", f"origin/{result['branch']}") == "notes.txt"
    # the worker's volume has files, a note and trash, never a git store
    assert not list((tmp_path / "volume").rglob("objects"))
    assert (agent_git / ".git-store" / "muai.git" / "objects").is_dir()
    assert not (agent_git / "muai").exists()                          # the staging copy is gone


async def test_the_next_run_starts_from_the_remote_again(agent_git, cfg, tmp_path):
    for name in ("first.txt", "second.txt"):
        rid = await _run()
        register_adapter("agent:claude", lambda name=name: FakeAgentCLI([
            ("write", name, "x"), ev.RunCompleted(final_text="done")]))
        assert await execute_run(rid, cfg) == "completed"
    ws = tmp_path / "volume" / "claude" / "muai"
    assert (ws / "second.txt").exists() and not (ws / "first.txt").exists()


async def test_a_run_parked_for_quota_goes_on_in_its_files(agent_git, cfg, monkeypatch):
    async def no_pause(*_a):
        return None

    monkeypatch.setattr(executor, "reported_pause", no_pause)
    rid = await _run()
    register_adapter("agent:claude", lambda: FakeAgentCLI([
        ("write", "first.txt", "1"), ev.RunFailed(error_class="quota_exhausted")]))
    assert await execute_run(rid, cfg) == "waiting_quota"
    async with get_session() as s:
        (await s.get(DeepJobRow, rid)).status = "running"
    register_adapter("agent:claude", lambda: FakeAgentCLI([
        ("write", "second.txt", "2"), ev.RunCompleted(final_text="done")]))
    assert await execute_run(rid, cfg) == "completed"
    assert _published(await list_events(rid))["files"] == 2


async def test_a_nested_repository_is_refused(agent_git, cfg):
    rid = await _run()
    register_adapter("agent:claude", lambda: FakeAgentCLI([
        ("write", "sub/.git/config", "[core]"), ev.RunCompleted(final_text="done")]))
    assert await execute_run(rid, cfg) == "completed"
    assert _published(await list_events(rid))["error_class"] == "workspace_path_refused"


async def test_the_refused_path_reaches_the_event_through_agent_git(agent_git, cfg):
    rid = await _run()
    register_adapter("agent:claude", lambda: FakeAgentCLI([
        ("write", "CLAUDE~1/settings.json", "{}"), ev.RunCompleted(final_text="done")]))
    assert await execute_run(rid, cfg) == "completed"
    result = _published(await list_events(rid))
    assert result["error_class"] == "workspace_path_refused" and result["branch"] is None
    assert "CLAUDE~1/settings.json" in result["message"]


async def test_a_run_fails_clearly_without_agent_git(agent_git, cfg, monkeypatch, tmp_path):
    monkeypatch.setattr(git_client, "GIT_WORKER_SOCKET", tmp_path / "nobody.sock")
    rid = await _run()
    fake = FakeAgentCLI([ev.RunCompleted(final_text="x")])
    register_adapter("agent:claude", lambda: fake)
    assert await execute_run(rid, cfg) == "failed"
    last = (await list_events(rid))[-1].payload
    assert last["error_class"] == "workspace_sync_failed" and "agent-git" in last["message"]
    assert fake.started is None


# --- what a call may do ---------------------------------------------------------


@pytest.mark.parametrize("why", ["unknown", "pending", "finished", "ordinary", "unbound", "codex"])
async def test_agent_git_serves_only_a_running_executor_run(agent_git, monkeypatch, why):
    rid = await _run(key=None if why == "ordinary" else "muai", running=why != "pending",
                     capability="agent:codex" if why == "codex" else "agent:claude")
    if why == "unknown":
        rid += 1000
    elif why == "finished":
        await append_event(rid, ev.RunCancelled())
    elif why == "unbound":
        s = get_settings()
        monkeypatch.setattr(s, "AGENT_EXECUTOR_REPOS", s.AGENT_EXECUTOR_REPOS.replace(str(PID), "1"))
    with pytest.raises(ExecutorRepoError, match="not running|may not use"):
        await git_client.sync_run(rid)
    assert not (agent_git / ".git-store").exists()


async def test_the_claude_key_checks_no_workspace_for_codex(agent_git):
    code, body = await git_service._check({"capability": "agent:codex", "project_id": PID, "project_key": "muai"})
    assert code == 403 and "to Codex" in body["error"]


async def test_the_calls_have_one_order(agent_git):
    """A prompted process that reaches the socket cannot push early, twice or something else."""
    rid = await _run()
    for call in ("commit", "keep", "push", "confirm"):
        with pytest.raises(ExecutorRepoError):
            await git_client._run_call(call, rid)
    synced = await git_client.sync_run(rid)
    with pytest.raises(git_client.WorkspaceInTheWay):
        await git_client.sync_run(rid)                       # nothing is written over
    await append_event(rid, ev.WorkspaceReady(project_key="muai", head_sha=synced.head_sha,
                                              branch="master", fresh_clone=True))
    with pytest.raises(ExecutorRepoError, match="already has"):
        await git_client.sync_run(rid)
    assert await git_client.base_kept(rid)
    assert (await git_client._run_call("commit", rid)) == {"branch": None}
    with pytest.raises(ExecutorRepoError, match="announced no push"):
        await git_client._run_call("push", rid)
    await append_event(rid, ev.WorkspacePublishing(
        project_key="muai", branch="master", base_sha=synced.head_sha, head_sha=synced.head_sha, files=1))
    with pytest.raises(ExecutorRepoError, match="announced no push"):
        await git_client._run_call("push", rid)              # only the run's own branch
    with pytest.raises(ExecutorRepoError, match="already announced"):
        await git_client._run_call("commit", rid)


async def _committed(tmp_path: Path) -> tuple[int, str, str]:
    """A run whose edit agent-git has committed: run id, base, commit."""
    rid = await _run()
    synced = await git_client.sync_run(rid)
    await append_event(rid, ev.WorkspaceReady(project_key="muai", head_sha=synced.head_sha,
                                              branch="master", fresh_clone=True))
    (tmp_path / "volume" / "claude" / "muai" / "notes.txt").write_text("hi")
    made = await git_client._run_call("commit", rid)
    return rid, synced.head_sha, made["head_sha"]


@pytest.mark.parametrize("forged, text", [
    ({"head_sha": "refs/heads/master"}, "no commit id"), ({"head_sha": "A" * 40}, "no commit id"),
    ({"base_sha": "HEAD~1^{commit}"}, "no commit id"), ({"head_sha": "base"}, "not the one"),
    ({"base_sha": "b" * 40}, "another commit"), ({"project_key": "other"}, "announced no push")])
async def test_only_the_commit_agent_git_made_is_pushed(agent_git, tmp_path, work, forged, text):
    rid, base, head = await _committed(tmp_path)
    event = {"project_key": "muai", "branch": f"office/muai/run-{rid}", "base_sha": base, "head_sha": head,
             "files": 1}
    changed = {k: base if v == "base" else v for k, v in forged.items()}
    await append_event(rid, ev.WorkspacePublishing(**(event | changed)))
    with pytest.raises(ExecutorRepoError, match=text):
        await git_client._run_call("push", rid)
    _git(work, "fetch", "origin")
    assert "office/" not in _git(work, "branch", "-r")
    await append_event(rid, ev.WorkspacePublishing(**event))
    assert await git_client._run_call("push", rid) == {"pushed": True}


async def test_the_base_is_the_commit_agent_git_synced(agent_git, work):
    """The workers' role can write events: another real commit named there is refused."""
    first = _git(work, "rev-parse", "HEAD")
    (work / "more.txt").write_text("v2")
    _git(work, "add", "--all")
    _git(work, "commit", "-m", "v2")
    _git(work, "push", "origin", "HEAD:master")
    rid = await _run()
    synced = await git_client.sync_run(rid)
    assert synced.head_sha != first
    await append_event(rid, ev.WorkspaceReady(project_key="muai", head_sha=first, branch="master",
                                              fresh_clone=True))
    for call in ("keep", "commit"):
        with pytest.raises(ExecutorRepoError, match="did not sync"):
            await git_client._run_call(call, rid)
    await append_event(rid, ev.WorkspaceReady(project_key="muai", head_sha=synced.head_sha,
                                              branch="master", fresh_clone=True))
    assert await git_client.base_kept(rid)
    note = agent_git / ".git-store" / "muai.run"                     # a file, so a restart keeps it
    assert note.read_text() == f"{rid} {synced.head_sha}"
    note.unlink()                                                    # the stores' volume was replaced
    assert not await git_client.base_kept(rid)
    with pytest.raises(ExecutorRepoError, match="did not sync"):
        await git_client._run_call("commit", rid)


async def test_a_commit_may_be_repeated_a_few_times_and_only_with_free_disk(agent_git, monkeypatch, tmp_path):
    asked: list[float] = []

    def full(_root, need):
        asked.append(need)
        return "only 1 MB of disk are free"

    real = git_service.free_space_problem
    rid = await _run()
    synced = await git_client.sync_run(rid)
    await append_event(rid, ev.WorkspaceReady(project_key="muai", head_sha=synced.head_sha,
                                              branch="master", fresh_clone=True))
    monkeypatch.setattr(git_service, "free_space_problem", full)
    with pytest.raises(ExecutorRepoError, match="only 1 MB"):
        await git_client._run_call("commit", rid)
    assert asked == [0] and not (agent_git / "muai").exists()        # nothing was copied
    monkeypatch.setattr(git_service, "free_space_problem", real)
    for n in range(1, git_service.COMMIT_COPIES + 1):                # each has the files as they are now
        (tmp_path / "volume" / "claude" / "muai" / f"notes{n}.txt").write_text("hi")
        assert (await git_client._run_call("commit", rid))["files"] == n
    with pytest.raises(ExecutorRepoError, match="too often"):
        await git_client._run_call("commit", rid)


async def test_a_commit_without_an_answer_is_asked_for_again(agent_git, cfg, monkeypatch, tmp_path, work):
    """agent-git makes the commit, stops before it answers, is away for a moment, and is back."""
    real, faults = git_client._run_call, ["silent", "down"]

    async def call(name, run_id):
        if name != "commit" or not faults:
            return await real(name, run_id)
        if faults.pop(0) == "down":
            raise git_client.GitServiceDown("agent-git is not reachable")
        await real(name, run_id)
        git_service._COPIED.clear()
        (agent_git / ".git-store" / "muai.git" / "index.lock").write_text("")       # of a killed git
        raise git_client.GitServiceSilent("gone")

    monkeypatch.setattr(git_client, "_run_call", call)
    rid = await _run()
    register_adapter("agent:claude", lambda: FakeAgentCLI([
        ("write", "notes.txt", "hi"), ev.RunCompleted(final_text="done")]))
    assert await execute_run(rid, cfg) == "completed"
    result = _published(await list_events(rid))
    assert result["error_class"] is None and result["files"] == 1 and not faults
    _git(work, "fetch", "origin")
    assert _git(work, "rev-parse", f"origin/{result['branch']}") == result["head_sha"]
    assert not list((tmp_path / "volume" / "claude" / ".git-store").glob("muai.unsaved*"))


async def test_the_next_run_keeps_finished_edits_that_were_never_committed(agent_git, cfg, monkeypatch, tmp_path):
    real = git_client._run_call

    async def no_commit(name, run_id):
        if name == "commit":
            raise git_client.GitServiceDown("agent-git is not reachable")
        return await real(name, run_id)

    monkeypatch.setattr(git_client, "COMMIT_WAIT_S", 0.0)
    monkeypatch.setattr(git_client, "_run_call", no_commit)
    runs = []
    for name in ("first.txt", "second.txt", "third.txt"):
        runs.append(await _run())
        register_adapter("agent:claude", lambda name=name: FakeAgentCLI([
            ("write", name, "x"), ev.RunCompleted(final_text="done")]))
        assert await execute_run(runs[-1], cfg) == "completed"
        monkeypatch.setattr(git_client, "_run_call", real)           # agent-git is back for the next one
    assert _published(await list_events(runs[0]))["error_class"] == "workspace_publish_failed"
    assert _published(await list_events(runs[1]))["error_class"] is None
    root = tmp_path / "volume" / "claude"
    assert [p.name for p in (root / ".git-store").glob("muai.unsaved*")] == [f"muai.unsaved-{runs[0]}"]
    assert (root / ".git-store" / f"muai.unsaved-{runs[0]}" / "first.txt").read_text() == "x"
    assert (root / "muai" / "third.txt").exists() and not (root / "muai" / "first.txt").exists()


async def test_a_repo_link_that_leads_out_of_the_project_stops_the_sync(agent_git, cfg, work):
    (work / "sub").mkdir()
    (work / "sub" / "out").symlink_to("../../other")
    _git(work, "add", "--all")
    _git(work, "commit", "-m", "link")
    _git(work, "push", "origin", "HEAD:master")
    rid = await _run()
    fake = FakeAgentCLI([ev.RunCompleted(final_text="x")])
    register_adapter("agent:claude", lambda: fake)
    assert await execute_run(rid, cfg) == "failed"
    last = (await list_events(rid))[-1].payload
    assert last["error_class"] == "workspace_sync_failed" and "sub/out" in last["message"]
    assert fake.started is None


async def test_the_api_socket_answers_questions_only(agent_git, tmp_path):
    rid = await _run(running=False)
    api = tmp_path / "api" / "git.sock"
    assert (await git_client._call("health", socket=api)) == {"projects": ["muai"], "claude_ready": False}
    for name, body in (("sync", {"run_id": rid}), ("push", {"run_id": rid}), ("ready", {"project_key": "muai"})):
        with pytest.raises(ExecutorRepoError, match="not_found"):
            await git_client._call(name, body, socket=api)
    for body in ({"run_id": "1"}, {"run_id": True}, {}):
        with pytest.raises(ExecutorRepoError, match="bad_request"):
            await git_client._call("sync", body)
    assert (await rpc.request_workspace_check("agent:claude", PID, "muai"))[0] == 409   # a run holds it
    await append_event(rid, ev.RunCancelled())
    code, body = await rpc.request_workspace_check("agent:claude", PID, "muai")
    assert code == 200 and body["repo"] == "o/muai" and body["local_head"] == body["remote_head"]


async def test_ready_needs_a_served_project_and_a_recent_report(agent_git, monkeypatch):
    assert not await git_client.claude_executor_ready()
    with pytest.raises(ExecutorRepoError, match="does not serve"):
        await git_client.announce_claude_worker("other")
    await git_client.announce_claude_worker("muai")
    assert not await git_client.claude_executor_ready()               # cached for a moment
    git_client._READY["until"] = float("-inf")
    assert await git_client.claude_executor_ready()
    monkeypatch.setattr(git_service, "READY_FOR_S", 0.0)
    git_client._READY["until"] = float("-inf")
    assert not await git_client.claude_executor_ready()


async def test_agent_git_with_the_owners_database_url_is_never_ready(agent_git, monkeypatch):
    async def owner():
        return "the database user is not aibroker_agent (AGENT_DATABASE_URL)"

    monkeypatch.setattr(git_service, "database_role_problem", owner)
    with pytest.raises(ExecutorRepoError, match="AGENT_DATABASE_URL"):
        await git_client.announce_claude_worker("muai")
    assert not await git_client.claude_executor_ready()


async def test_a_missing_key_is_logged_once(agent_git, monkeypatch):
    said: list[tuple] = []
    reason = ["the deploy key is missing"]

    def no_key(*_a):
        if reason[0]:
            raise ExecutorRepoError(reason[0])
        return {}

    monkeypatch.setattr(git_service, "ssh_env", no_key)
    monkeypatch.setattr(git_service.log, "warning", lambda *a: said.append(a))
    assert [git_service.served_projects() for _ in range(3)] == [[], [], []] and len(said) == 1
    reason[0] = "the deploy key is readable by others"
    git_service.served_projects()
    assert len(said) == 2                                            # another reason is news
    reason[0] = ""
    assert git_service.served_projects() == ["muai"] and not git_service._NOT_SERVED


# --- a push nobody reported -------------------------------------------------------


@pytest.mark.parametrize("landed", [True, False])
async def test_the_sweep_asks_agent_git_about_a_lost_push(agent_git, monkeypatch, tmp_path, work, landed):
    (tmp_path / "volume" / "claude" / ".git-store").mkdir()       # git asks from here; a sync makes it
    rid = await _run()
    head = _git(work, "rev-parse", "HEAD")
    branch = f"office/muai/run-{rid}"
    if landed:
        _git(work, "push", "origin", f"HEAD:refs/heads/{branch}")
    await append_event(rid, ev.WorkspacePublishing(project_key="muai", branch=branch, base_sha=head,
                                                   head_sha=head, files=1))
    async with get_session() as s:
        started = (await s.get(DeepJobRow, rid)).started_at
    lost = ("claude-2", owner_key(rid, started), rid, "stopped")
    monkeypatch.setattr(get_settings(), "AGENT_ACCOUNT_ID", "owner")
    assert await worker._fail_unowned(*lost) == 0 and not worker._CONFIRMING     # not owner's to ask
    monkeypatch.setattr(get_settings(), "AGENT_ACCOUNT_ID", "claude-2")
    assert await worker._fail_unowned(*lost) == 0
    await worker._CONFIRMING[rid]
    assert await worker._fail_unowned(*lost) == 1
    assert _published(await list_events(rid))["error_class"] == (None if landed else "workspace_publish_failed")


async def test_a_lost_push_does_not_wait_for_agent_git_forever(agent_git, monkeypatch, tmp_path):
    monkeypatch.setattr(git_client, "GIT_WORKER_SOCKET", tmp_path / "nobody.sock")
    rid = await _run()
    await append_event(rid, ev.WorkspacePublishing(
        project_key="muai", branch="b", base_sha="a" * 40, head_sha="b" * 40, files=1))
    for _ in range(2):
        assert await worker._settle_lost_publish("claude-2", "k", rid) is False
        await asyncio.gather(*worker._CONFIRMING.values(), return_exceptions=True)
        await asyncio.sleep(0)
    assert await worker._settle_lost_publish("claude-2", "k", rid) is False
    await worker.stop_confirmations()
    async with get_session() as s:
        job = await s.get(DeepJobRow, rid)
        job.created_at = worker._now() - timedelta(seconds=worker.DEFAULT_DEADLINE_S + 1)
    assert await worker._settle_lost_publish("claude-2", "k", rid) is True


@pytest.mark.parametrize("found, error", [
    (None, None), ("workspace_publish_failed", ExecutorRepoError),
    ("workspace_publish_unconfirmed", ExecutorPublishUnconfirmed), ("down", ExecutorPublishUnconfirmed)])
async def test_a_push_without_an_answer_is_looked_up(monkeypatch, found, error):
    async def call(name, _run_id):
        if name == "push":
            raise git_client.GitServiceSilent("gone")
        if found == "down":
            raise git_client.GitServiceDown("still gone")
        return {"project_key": "muai", "base_sha": "a" * 40, "error_class": found}

    monkeypatch.setattr(git_client, "_run_call", call)
    made = PublishedBranch("office/muai/run-1", "b" * 40, 1)
    if error is None:
        await git_client._push(1, made)
        return
    with pytest.raises(error) as raised:
        await git_client._push(1, made)
    assert type(raised.value) is error


async def test_a_call_waits_for_a_restarting_agent_git(monkeypatch):
    calls = []

    async def post(self, url, **_kw):
        calls.append(url)
        if len(calls) < 3:
            raise httpx.ConnectError("refused")
        return httpx.Response(200, json={"kept": True})

    monkeypatch.setattr(git_client, "CONNECT_PAUSE_S", 0)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    assert await git_client.base_kept(1) and len(calls) == 3


# --- the copy -----------------------------------------------------------------------


def _keep_all(_parts) -> bool:
    return False


def test_the_copy_never_follows_a_link_and_takes_no_socket_or_pipe(tmp_path):
    secret, source = tmp_path / "secret", tmp_path / "source"
    secret.mkdir()
    (secret / "key").write_text("private")
    source.mkdir()
    (source / "dir").symlink_to(secret)
    (source / "file").symlink_to(secret / "key")
    os.mkfifo(source / "pipe")
    copy_project_tree(source, tmp_path / "copy", EVERYTHING, _keep_all)
    assert sorted(p.name for p in (tmp_path / "copy").iterdir()) == ["dir", "file"]
    assert (tmp_path / "copy" / "dir").is_symlink() and (tmp_path / "copy" / "file").is_symlink()
    (tmp_path / "linked").symlink_to(source)
    with pytest.raises(OSError):
        copy_project_tree(tmp_path / "linked", tmp_path / "other", EVERYTHING, _keep_all)
    with pytest.raises(FileExistsError):
        copy_project_tree(source, tmp_path / "copy", EVERYTHING, _keep_all)
    with pytest.raises(FileExistsError):                      # a link in place of the target
        copy_project_tree(source, tmp_path / "linked", EVERYTHING, _keep_all)


def test_the_copy_is_limited(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    with (source / "sparse").open("wb") as fh:
        fh.truncate(5_000_000)
    with pytest.raises(ExecutorRepoError, match="size limit"):
        copy_project_tree(source, tmp_path / "a", 1_000_000, _keep_all)
    (source / "sparse").unlink()
    for n in range(20):
        (source / f"empty{n}").write_text("")
    with pytest.raises(ExecutorRepoError, match="size limit"):
        copy_project_tree(source, tmp_path / "b", 10_000, _keep_all)


@pytest.mark.skipif(os.name == "posix" and os.geteuid() == 0, reason="root reads everything")
def test_an_unreadable_file_is_refused(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "closed").write_text("x")
    (source / "closed").chmod(0)
    with pytest.raises(ExecutorPathRefused, match="cannot be read"):
        copy_project_tree(source, tmp_path / "copy", EVERYTHING, _keep_all)


@pytest.mark.parametrize("target, depth, leaves", [
    ("run.sh", 0, False), ("./a/b", 0, False), ("../a", 1, False), ("../../a/b", 2, False),
    ("/etc/passwd", 3, True), ("..", 0, True), ("../../a", 1, True), ("a/../../b", 1, True),
    ("a/../b", 0, True)])
def test_which_links_may_lead_out_of_the_project(target, depth, leaves):
    assert link_leaves_project(target, depth) is leaves


@pytest.mark.parametrize("path, hit", [
    (".claude/settings.json", True), (".claude/settings.local.json", True), (".Claude/Settings.JSON", True),
    (".claude/agents/settings.json", False), ("sub/.claude/settings.json", False),
    (".claude/commands.json", False), ("settings.json", False)])
def test_only_the_projects_own_cli_settings_are_left_out(path, hit):
    assert is_claude_settings(tuple(path.split("/"))) is hit


# --- a run that continues the branch of an earlier one -----------------------------------


async def _earlier_run(work: Path) -> tuple[int, str]:
    """A new run told to go on with a pushed branch of an earlier one: its id and the base commit."""
    _git(work, "checkout", "-q", "-b", "earlier")
    (work / "first.txt").write_text("one")
    _git(work, "add", "first.txt")
    _git(work, "commit", "-m", "first try")
    _git(work, "push", "origin", "HEAD:refs/heads/office/muai/run-7")
    first = _git(work, "rev-parse", "HEAD")
    return await _continuing("office/muai/run-7", first), first


async def _continuing(branch: str, sha: str) -> int:
    rid = await _run()
    async with get_session() as s:
        job = await s.get(DeepJobRow, rid)
        job.request = {**job.request, "base_branch": branch, "base_sha": sha}
    return rid


async def test_a_claude_run_continues_an_earlier_branch(agent_git, cfg, work):
    rid, first = await _earlier_run(work)
    register_adapter("agent:claude", lambda: FakeAgentCLI([
        ("write", "second.txt", "two"), ev.RunCompleted(final_text="done")]))
    assert await execute_run(rid, cfg) == "completed"
    events = await list_events(rid)
    assert (events[1].payload["branch"], events[1].payload["head_sha"]) == ("office/muai/run-7", first)
    done = _published(events)
    assert (done["branch"], done["error_class"], done["files"]) == ("office/muai/run-7", None, 1)
    _git(work, "fetch", "origin")
    assert _git(work, "rev-parse", "origin/office/muai/run-7") == done["head_sha"]
    assert _git(work, "diff", "--name-only", first, done["head_sha"]) == "second.txt"
    assert _git(work, "for-each-ref", "--format=%(refname:lstrip=3)", "refs/remotes/origin/office") == \
        "office/muai/run-7"


async def test_a_claude_run_does_not_start_on_a_branch_that_moved_on(agent_git, cfg, work):
    rid, _ = await _earlier_run(work)
    _git(work, "commit", "--allow-empty", "-m", "review")
    _git(work, "push", "origin", "HEAD:refs/heads/office/muai/run-7")
    fake = FakeAgentCLI([ev.RunCompleted(final_text="done")])
    register_adapter("agent:claude", lambda: fake)
    assert await execute_run(rid, cfg) == "failed"
    last = (await list_events(rid))[-1].payload
    assert last["error_class"] == "workspace_base_moved" and "office/muai/run-7" in last["message"]
    assert getattr(fake, "started", None) is None


@pytest.mark.parametrize("branch", ["master", "office/other/run-7"])
async def test_agent_git_itself_refuses_a_foreign_branch(agent_git, work, branch):
    rid = await _continuing(branch, _git(work, "rev-parse", "HEAD"))
    with pytest.raises(ExecutorRepoError, match="base_branch must be"):
        await git_client.sync_run(rid)


async def test_an_agent_git_that_ignores_the_branch_stops_the_run(agent_git, cfg, monkeypatch, work):
    """During a deploy agent-git may be older than the worker."""
    rid, _ = await _earlier_run(work)
    monkeypatch.setattr(git_service, "continued_branch", lambda *_a: None)
    register_adapter("agent:claude", lambda: FakeAgentCLI([ev.RunCompleted(final_text="done")]))
    assert await execute_run(rid, cfg) == "failed"
    assert (await list_events(rid))[-1].payload["error_class"] == "workspace_sync_failed"


@pytest.mark.parametrize("push", [":refs/heads/office/muai/run-7", "+HEAD~1:refs/heads/office/muai/run-7"])
async def test_a_branch_deleted_or_rolled_back_during_a_claude_run_is_left_alone(
        agent_git, cfg, monkeypatch, work, push):
    rid, first = await _earlier_run(work)
    real = git_client._run_call

    async def call(name, run_id):
        if name == "push":
            _git(work, "push", "origin", push)
        return await real(name, run_id)

    monkeypatch.setattr(git_client, "_run_call", call)
    register_adapter("agent:claude", lambda: FakeAgentCLI([
        ("write", "second.txt", "two"), ev.RunCompleted(final_text="done")]))
    assert await execute_run(rid, cfg) == "completed"
    done = _published(await list_events(rid))
    assert (done["error_class"], done["branch"]) == ("workspace_base_moved", None)
    assert first in done["message"]
    left = _git(work, "ls-remote", "origin", "refs/heads/office/*").split()[:1]
    assert left == ([] if push.startswith(":") else [_git(work, "rev-parse", "HEAD~1")])
    store = agent_git / ".git-store" / "muai.git"
    assert _git(store, "for-each-ref", "--format=%(refname)", "refs/heads/office") == \
        f"refs/heads/office/muai/run-{rid}"


# --- the imports of the changed files -----------------------------------------------


@pytest.mark.parametrize("reason", [None, "ruff is not installed"])
async def test_fixed_imports_are_committed_and_a_failure_is_only_noted(
        agent_git, cfg, monkeypatch, tmp_path, work, reason):
    asked = []

    async def fix(tree, base_sha, paths, git):
        asked.append(paths)
        (tree / "new.py").write_text("import os\n")
        return ([] if reason else ["new.py"]), reason

    monkeypatch.setattr(executor_publish, "fix_imports", fix)
    rid = await _run()
    register_adapter("agent:claude", lambda: FakeAgentCLI([
        ("write", "new.py", "import sys\n"), ("write", "notes.txt", "hi"), ev.RunCompleted(final_text="done")]))
    assert await execute_run(rid, cfg) == "completed"
    result = _published(await list_events(rid))
    assert (result["error_class"], result["files"], result["lint"]) == (None, 2, reason)
    assert asked == [["new.py", "notes.txt"]]
    _git(work, "fetch", "origin")
    assert _git(work, "show", f"origin/{result['branch']}:new.py") == ("import sys" if reason else "import os")
    ws = tmp_path / "volume" / "claude" / "muai"
    assert (ws / "new.py").read_text() == "import sys\n"         # the agent's own files are not touched


@pytest.mark.parametrize("when", ["before", "during"])
async def test_default_branch_conflict_is_resolved_without_git_in_the_executor(
        agent_git, cfg, work, when):
    _git(work, "checkout", "-q", "-b", "conflict-pr")
    (work / "run.sh").write_text("#!/bin/sh\n# PR change\n")
    _git(work, "add", "run.sh")
    _git(work, "commit", "-m", "PR change")
    branch = "office/muai/run-7"
    _git(work, "push", "origin", f"HEAD:refs/heads/{branch}")
    first = _git(work, "rev-parse", "HEAD")
    rid = await _continuing(branch, first)

    def advance_default():
        _git(work, "checkout", "-q", "master")
        (work / "run.sh").write_text("#!/bin/sh\n# default change\n")
        _git(work, "add", "run.sh")
        _git(work, "commit", "-m", "default change")
        _git(work, "push", "origin", "HEAD:master")
        return _git(work, "rev-parse", "HEAD")

    main = advance_default() if when == "before" else None

    class Resolver(FakeAgentCLI):
        calls = 0

        async def start(self, spec):
            nonlocal main
            self.calls += 1
            text = Path(spec.workspace, "run.sh").read_text()
            if when == "during" and self.calls == 1:
                main = advance_default()
                Path(spec.workspace, "notes.txt").write_text("work before the conflict")
            else:
                assert "<<<<<<<" in text and "default change" in text and "PR change" in text
                assert "do not run git" in spec.prompt
                Path(spec.workspace, "run.sh").write_text("#!/bin/sh\n# PR change\n# default change\n")
            yield ev.RunCompleted(final_text="resolved")

    fake = Resolver([])
    register_adapter("agent:claude", lambda: fake)
    assert await execute_run(rid, cfg) == "completed"
    assert fake.calls == (1 if when == "before" else 2)
    done = _published(list(reversed(await list_events(rid))))
    assert done["error_class"] is None and done["branch"] == branch
    _git(work, "fetch", "origin")
    head = done["head_sha"]
    parents = _git(work, "rev-list", "--parents", "-n", "1", head).split()[1:]
    assert len(parents) == 2 and main in parents
    _git(work, "merge-base", "--is-ancestor", first, head)
    assert _git(work, "show", f"{head}:run.sh") == "#!/bin/sh\n# PR change\n# default change"
    if when == "during":
        assert _git(work, "show", f"{head}:notes.txt") == "work before the conflict"


@pytest.fixture
async def direct_agent_git(monkeypatch, tmp_path, work):
    """In-process transport for a real git checkout and the service's API socket handler."""
    settings = get_settings()
    base = tmp_path / "stores"
    base.mkdir()
    (tmp_path / "volume").mkdir()
    for key, value in {
        "AGENT_EXECUTOR_ALLOW_FILE_REMOTES": True, "AGENT_EXECUTOR_GIT_TIMEOUT_S": 60.0,
        "AGENT_EXECUTOR_MIN_FREE_MB": 0, "AGENT_EXECUTOR_REPOS": json.dumps(
            {"muai": {"url": (tmp_path / "o" / "muai.git").as_uri(), "project_ids": [PID]}}),
    }.items():
        monkeypatch.setattr(settings, key, value)
    monkeypatch.setattr(git_service, "executor_profile_config",
                        lambda: replace(executor_profile_config(), workspace_root=str(base)))
    monkeypatch.setattr(git_service, "RUN_WORKSPACES", tmp_path / "volume")
    own_locks: dict[str, asyncio.Lock] = {}
    monkeypatch.setattr(git_service, "store_lock", lambda key: own_locks.setdefault(key, asyncio.Lock()))
    async def direct_call(name, body=None, *, socket=None, **kwargs):
        raw = await git_service.respond("GET" if body is None else "POST", "/internal/v1/" + name,
            json.dumps(body).encode() if body is not None else b"", for_workers=socket != git_client.GIT_API_SOCKET)
        headers, payload = raw.split(b"\r\n\r\n", 1)
        answer = json.loads(payload)
        if not headers.startswith(b"HTTP/1.1 200"):
            raise ExecutorRepoError(answer["error"])
        return answer

    monkeypatch.setattr(git_client, "_call", direct_call)
    async with get_session() as db:
        await db.execute(insert(ProjectRow).values(id=PID, name="muai", project_key_hash="h",
            project_key_prefix="p", allowed_scopes=[AGENT_SCOPE], is_active=True, notes=""))
    clear_adapters()
    run_workspace._BUSY.clear()
    run_workspace._STORE_LOCKS.clear()
    yield base
    clear_adapters()
    run_workspace._BUSY.clear()
    run_workspace._STORE_LOCKS.clear()


async def test_opencode_executor_uses_scoped_tools_and_publishes(direct_agent_git, cfg, tmp_path, work, monkeypatch):
    """Real private API handler, real local git remote, fake Go provider events."""
    from aibroker.agent import opencode_cli
    from aibroker.agent.executor_profile import OPENCODE_EXECUTOR_MODEL
    from aibroker.agent.opencode_workspace import TOOLS
    from aibroker.agent.runs import RunConflict

    settings = get_settings()
    for key, value in {
        "AGENT_EXECUTOR_CLAUDE_PROJECT": "*", "AGENT_OPENCODE_ENABLED": True,
        "AGENT_OPENCODE_RUNS_ENABLED": True, "AGENT_EXECUTOR_OPENCODE_ENABLED": True,
        "AGENT_OPENCODE_BALANCE_OFF_CONFIRMED": "2027-01-01 owner",
        "AGENT_WORKER_ENABLED": False,
        "AGENT_EXECUTOR_WORKSPACE_ROOT": str(tmp_path / "volume" / "opencode"),
    }.items():
        monkeypatch.setattr(settings, key, value)
    (tmp_path / "volume" / "opencode").mkdir()
    # A running Claude job is still inaccessible via the API socket.
    claude = await _run()
    with pytest.raises(ExecutorRepoError, match="only operate OpenCode"):
        await git_client._call("sync", {"run_id": claude}, socket=git_client.GIT_API_SOCKET)
    rid, _ = await create_run(project=SimpleNamespace(id=PID, total_request_cap=None),
        capability="agent:opencode", prompt="edit", task_id="T2", account_id="owner",
        session_id=None, idempotency_key=None, wall_timeout_s=30, idle_timeout_s=30,
        allowed_tools=[], executor_project_key="muai", model=OPENCODE_EXECUTOR_MODEL)
    with pytest.raises(RunConflict, match="slot is busy"):
        await create_run(project=SimpleNamespace(id=PID, total_request_cap=None),
            capability="agent:opencode", prompt="other", task_id="T3", account_id="owner",
            session_id=None, idempotency_key=None, wall_timeout_s=30, idle_timeout_s=30,
            allowed_tools=[], executor_project_key="muai", model=OPENCODE_EXECUTOR_MODEL)
    async with get_session() as db:
        (await db.get(DeepJobRow, rid)).status = "running"
    calls = []
    events = [
        {"type": "call", "id": 1, "name": "repo_write", "arguments": {"path": "notes.txt", "content": "hi"}},
        {"type": "call", "id": 2, "name": "repo_read", "arguments": {"path": "../../secrets"}},
        {"type": "file", "path": "scratch.txt", "data": "bm90IG9uIGJyYW5jaA=="},
        {"type": "model", "model": "kimi-k3.1-pro"},
        {"type": "text", "text": "done"},
        {"type": "end", "error": None, "reset_at": None},
    ]
    async def box(method, path, body=None, **kwargs):
        if path == "/v1/run/check":
            return {"problem": None}
        if path == "/v1/developer/run":
            assert body["model"] == OPENCODE_EXECUTOR_MODEL
            assert body["tools"] == TOOLS
            return {}
        if path == "/v1/run/poll":
            return {"events": events[body["after"]:], "next": len(events)}
        if path == "/v1/run/answer":
            calls.append(body)
            return {}
        raise AssertionError(path)

    monkeypatch.setattr(opencode_cli.ol, "call", box)
    register_adapter("agent:opencode", opencode_cli.OpenCodeCLI)
    assert await execute_run(rid, cfg) == "completed"
    assert calls[0]["text"] == "written" and not calls[0]["error"]
    assert calls[1]["error"]
    result = _published(await list_events(rid))
    assert result["error_class"] is None and result["branch"] == f"office/muai/run-{rid}"
    _git(work, "fetch", "origin")
    assert _git(work, "diff", "--name-only", "origin/master", f"origin/{result['branch']}") == "notes.txt"
    assert _git(work, "show", f"origin/{result['branch']}:notes.txt") == "hi"
    assert (direct_agent_git / ".opencode" / ".git-store" / "muai.git" / "objects").is_dir()
