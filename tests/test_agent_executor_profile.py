"""Profile agent-executor: config parsing, submit rules, per-project repo sync on a local bare
repo, the executor path (workspace.ready, persistent workspace) and the capacity read.
The ephemeral path is covered by test_agent_worker.py and must stay unchanged."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert

from aibroker.agent import events as ev
from aibroker.agent import (
    executor,
    executor_disk,
    executor_publish,
    executor_repo,
    run_workspace,
    worker,
)
from aibroker.agent.attachments import kept_attachments
from aibroker.agent.constants import AGENT_SCOPE
from aibroker.agent.executor import ExecConfig, execute_run
from aibroker.agent.executor_capacity import executor_capacity, project_key_in_flight
from aibroker.agent.executor_paths import normalize_paths, outside_reservation, paths_overlap
from aibroker.agent.executor_profile import (
    ExecutorProfileRefused,
    ExecutorRepo,
    check_executor_submit,
    continued_branch,
    executor_profile_config,
    parse_repos,
    parse_tools,
    profile_tools,
    project_workspace_path,
)
from aibroker.agent.executor_prune import prune_project_store, run_refs_in_files
from aibroker.agent.executor_publish import (
    ExecutorPathRefused,
    ExecutorPublishUnconfirmed,
    PublishedBranch,
    held_change,
    link_leaves_project,
    publish_project_changes,
    refused_change,
)
from aibroker.agent.executor_repo import (
    ExecutorBaseMoved,
    ExecutorRepoError,
    ExecutorRepoTimeout,
    project_git_dir,
    ssh_env,
    sync_project_repo,
)
from aibroker.agent.fake import FakeAgentCLI
from aibroker.agent.lock import owner_key
from aibroker.agent.registry import clear_adapters, register_adapter
from aibroker.agent.runs import ExecutorProjectBusy, append_event, create_run, list_events
from aibroker.auth import generate_project_key, hash_project_key
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AgentRunRow, DeepJobRow, ProjectRow
from aibroker.main import app

# publishing walks the workspace by directory descriptor, which only a POSIX system has
needs_git = pytest.mark.skipif(shutil.which("git") is None or os.name != "posix",
                               reason="needs git on a POSIX system")
_PID = [17000]
_GIT_ID = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *_GIT_ID, *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture
def upstream(tmp_path) -> tuple[str, Path]:
    """A bare repo with one commit on master, plus a work clone to push more commits."""
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    bare, work = tmp_path / "up.git", tmp_path / "up-work"
    _git(tmp_path, "init", "--bare", "-b", "master", str(bare))
    _git(tmp_path, "clone", str(bare), str(work))
    (work / "README").write_text("v1")
    _git(work, "add", "README")
    _git(work, "commit", "-m", "v1")
    _git(work, "push", "origin", "HEAD:master")
    return bare.resolve().as_uri(), work


@pytest.fixture
def profile(monkeypatch, tmp_path, upstream):
    s = get_settings()
    monkeypatch.setattr(s, "AGENT_EXECUTOR_ALLOW_FILE_REMOTES", True)
    monkeypatch.setattr(s, "AGENT_EXECUTOR_WORKSPACE_ROOT", str(tmp_path / "exec"))
    # no project bound yet (profile off); _project() binds each new project to every repo
    monkeypatch.setattr(s, "AGENT_EXECUTOR_REPOS", json.dumps(
        {"vera3": {"url": upstream[0], "project_ids": []}}))
    monkeypatch.setattr(s, "AGENT_EXECUTOR_SLOTS", 1)
    monkeypatch.setattr(s, "AGENT_EXECUTOR_GIT_TIMEOUT_S", 60.0)
    monkeypatch.setattr(s, "AGENT_EXECUTOR_MIN_FREE_MB", 0)
    monkeypatch.setattr(s, "AGENT_SUBSCRIPTION_CODEX_ENABLED", True)
    run_workspace._BUSY.clear()
    run_workspace._STORE_LOCKS.clear()       # a lock belongs to the event loop of one test
    clear_adapters()
    yield s
    clear_adapters()
    run_workspace._BUSY.clear()


@pytest.fixture
def cfg(tmp_path):
    return ExecConfig(workspace_root=str(tmp_path / "ws"), cancel_poll_s=0.05, cancel_grace_s=1.0,
                      env={}, paid_continuation_verified_off=True,
                      codex_paid_continuation_verified_off=True)


def _bind(pid: int, *keys: str) -> None:
    """Add pid to the project_ids of the named repos (all repos when none are named)."""
    s = get_settings()
    repos = json.loads(s.AGENT_EXECUTOR_REPOS)
    for key, spec in repos.items():
        if not keys or key in keys:
            spec["project_ids"] = sorted({*spec.get("project_ids", []), pid})
    s.AGENT_EXECUTOR_REPOS = json.dumps(repos)


def _unbind(pid: int, key: str) -> None:
    s = get_settings()
    repos = json.loads(s.AGENT_EXECUTOR_REPOS)
    repos[key]["project_ids"] = [p for p in repos[key]["project_ids"] if p != pid]
    s.AGENT_EXECUTOR_REPOS = json.dumps(repos)


async def _project(*, bind: bool = True) -> tuple[str, int]:
    _PID[0] += 1
    plain = generate_project_key()
    async with get_session() as s:
        await s.execute(insert(ProjectRow).values(
            id=_PID[0], name=f"ex_{_PID[0]}", project_key_hash=hash_project_key(plain),
            project_key_prefix=plain[:12], allowed_scopes=[AGENT_SCOPE], is_active=True, notes=""))
    if bind:
        _bind(_PID[0])
    return plain, _PID[0]


async def _run(pid: int, *, key: str | None = "vera3", cap: str = "agent:codex",
               idem: str | None = None, tools: list[str] | None = None, paths: list[str] | None = None) -> int:
    rid, _ = await create_run(
        project=SimpleNamespace(id=pid, total_request_cap=None), capability=cap, prompt="p",
        task_id=idem or "T", account_id="acc", session_id=None, idempotency_key=idem,
        wall_timeout_s=30, idle_timeout_s=30, allowed_tools=tools or [],
        executor_project_key=key, executor_paths=paths)
    async with get_session() as s:
        (await s.get(DeepJobRow, rid)).status = "running"
    return rid


# --- config and submit rules -------------------------------------------------


def test_parse_repos_takes_only_bound_deploy_key_ssh_remotes_of_github():
    ok = parse_repos('{"vera3": {"url": "git@github.com:o/r.git", "credential": "muai", '
                     '"project_ids": [7]}}')
    assert ok["vera3"] == ExecutorRepo("vera3", "git@github.com:o/r.git", "muai", "master",
                                       frozenset({7}))
    tail = ', "project_ids": [7]}}'
    for bad in ('{"vera3": {"url": "https://github.com/o/r.git", "credential": "muai"' + tail,
                '{"vera3": {"url": "https://x-access-token:t@github.com/o/r.git"' + tail,
                '{"vera3": {"url": "git@github.com:o/r.git"' + tail,
                '{"vera3": {"url": "git@evil.example:o/r.git", "credential": "muai"' + tail,
                '{"../x": {"url": "git@github.com:o/r.git", "credential": "muai"' + tail,
                '{"v": {"url": "ssh://github.com/o/r"' + tail,
                '{"v": {"url": "git@github.com:o/r.git", "credential": "known_hosts"' + tail,
                '{"v": {"url": "git@github.com:o/r.git", "credential": "muai"}}',
                '{"v": {"url": "git@github.com:o/r.git", "credential": "muai", '
                '"project_ids": [true]}}', "not json"):
        assert parse_repos(bad) == {}


def test_an_empty_binding_keeps_the_repo_but_lets_nobody_run_it():
    repos = parse_repos('{"v": {"url": "git@github.com:o/r.git", "credential": "muai", '
                        '"project_ids": []}}')
    assert repos["v"].project_ids == frozenset()


def test_file_remotes_only_in_the_test_environment():
    raw = '{"v": {"url": "file:///srv/r.git", "project_ids": [7]}}'
    assert parse_repos(raw) == {}
    assert parse_repos(raw, allow_file_remotes=True)["v"].url == "file:///srv/r.git"
    assert type(get_settings()).model_fields["AGENT_EXECUTOR_ALLOW_FILE_REMOTES"].default is False


def test_parse_tools_is_all_or_nothing():
    assert parse_tools("Read(**),Grep(**)") == ("Read(**)", "Grep(**)")
    assert parse_tools("Read(**),Bash(*)") == ()


def test_submit_rules(profile, upstream):
    cfg = executor_profile_config()
    with pytest.raises(ExecutorProfileRefused) as off:
        check_executor_submit(cfg, 1, "agent:codex", "vera3", [])
    assert off.value.status == 503            # no broker project bound yet: profile off
    profile.AGENT_EXECUTOR_REPOS = json.dumps({
        "vera3": {"url": upstream[0], "project_ids": [7]},
        "sim": {"url": upstream[0], "project_ids": [9]}})
    cfg = executor_profile_config()
    for pid, key, tools, status in ((8, "vera3", [], 403), (9, "vera3", [], 403),
                                    (7, "sim", [], 403), (7, "other", [], 422),
                                    (7, None, [], 422), (7, "vera3", ["Read(a)"], 422)):
        with pytest.raises(ExecutorProfileRefused) as err:
            check_executor_submit(cfg, pid, "agent:codex", key, tools)
        assert err.value.status == status
    with pytest.raises(ExecutorProfileRefused, match="agent:claude") as claude:
        check_executor_submit(cfg, 7, "agent:claude", "vera3", [])
    assert claude.value.status == 503
    assert check_executor_submit(cfg, 7, "agent:codex", "vera3", []) == []


def test_project_workspace_is_one_directory_per_key(tmp_path):
    assert project_workspace_path(str(tmp_path), "vera3") == tmp_path / "vera3"
    with pytest.raises(ValueError):
        project_workspace_path(str(tmp_path), "../vera3")


def test_ssh_env_uses_the_repos_own_deploy_key_and_pinned_hosts(tmp_path):
    key = tmp_path / "muai"
    key.write_text("-----BEGIN " + "OPENSSH PRIVATE KEY-----\nsecret\n")
    key.chmod(0o600)
    repo = ExecutorRepo("vera3", "git@github.com:o/r.git", "muai")
    with pytest.raises(ExecutorRepoError, match="known_hosts"):
        ssh_env(str(tmp_path), repo)
    (tmp_path / "known_hosts").write_text("github.com ssh-ed25519 AAAA\n")
    cmd = ssh_env(str(tmp_path), repo)["GIT_SSH_COMMAND"]
    assert str(key) in cmd and "secret" not in cmd
    for opt in ("IdentitiesOnly=yes", "StrictHostKeyChecking=yes", "BatchMode=yes",
                "IdentityAgent=none"):
        assert opt in cmd
    assert ssh_env(str(tmp_path), ExecutorRepo("v", "file:///r")) == {}
    with pytest.raises(ExecutorRepoError, match="not readable"):
        ssh_env(str(tmp_path), ExecutorRepo("v", "git@github.com:o/r.git", "missing"))
    with pytest.raises(ExecutorRepoError, match="names no deploy key"):
        ssh_env(str(tmp_path), ExecutorRepo("v", "git@github.com:o/r.git"))


@pytest.mark.skipif(os.name != "posix", reason="file modes are POSIX")
def test_ssh_env_refuses_a_readable_or_linked_key(tmp_path):
    (tmp_path / "known_hosts").write_text("github.com ssh-ed25519 AAAA\n")
    key = tmp_path / "muai"
    key.write_text("k")
    key.chmod(0o644)
    repo = ExecutorRepo("vera3", "git@github.com:o/r.git", "muai")
    with pytest.raises(ExecutorRepoError, match="0400/0600"):
        ssh_env(str(tmp_path), repo)
    key.unlink()
    (tmp_path / "real").write_text("k")
    (tmp_path / "real").chmod(0o600)
    key.symlink_to(tmp_path / "real")
    with pytest.raises(ExecutorRepoError, match="regular file"):
        ssh_env(str(tmp_path), repo)


# --- repo sync on a local bare repo ------------------------------------------


@needs_git
async def test_sync_clones_then_resets_to_the_remote(tmp_path, upstream):
    url, work = upstream
    repo = ExecutorRepo("vera3", url)
    ws = tmp_path / "exec" / "vera3"
    first = await sync_project_repo(ws, repo, str(tmp_path), 60)
    assert first.fresh_clone and first.head_sha == _git(work, "rev-parse", "HEAD")
    (ws / "README").write_text("local edit")
    (ws / "leftover.txt").write_text("x")
    (work / "README").write_text("v2")
    _git(work, "commit", "-am", "v2")
    _git(work, "push", "origin", "HEAD:master")
    second = await sync_project_repo(ws, repo, str(tmp_path), 60)
    assert not second.fresh_clone and second.head_sha == _git(work, "rev-parse", "HEAD")
    assert (ws / "README").read_text() == "v2" and not (ws / "leftover.txt").exists()
    assert not (ws / ".git").exists()                  # the agent gets files, never git metadata
    assert "ssh" not in (project_git_dir(ws) / "config").read_text().lower()


@needs_git
async def test_sync_refuses_a_workspace_of_another_remote(tmp_path, upstream):
    ws = tmp_path / "exec" / "vera3"
    await sync_project_repo(ws, ExecutorRepo("vera3", upstream[0]), str(tmp_path), 60)
    other = ExecutorRepo("vera3", (tmp_path / "other.git").resolve().as_uri())
    with pytest.raises(ExecutorRepoError, match="different remote"):
        await sync_project_repo(ws, other, str(tmp_path), 60)


# --- the executor path -------------------------------------------------------


@needs_git
async def test_executor_run_syncs_records_workspace_ready_and_keeps_workspace(profile, cfg):
    _, pid = await _project()
    rid = await _run(pid)
    fake = FakeAgentCLI([("write", "notes.txt", "hi"), ev.RunCompleted(final_text="done")])
    register_adapter("agent:codex", lambda: fake)
    assert await execute_run(rid, cfg) == "completed"
    types = [e.type for e in await list_events(rid)]
    assert types[:3] == ["run.started", "workspace.ready", "billing.attested"]
    ready = (await list_events(rid))[1].payload
    assert ready["project_key"] == "vera3" and ready["fresh_clone"] is True
    # owner/name from the worker's own config, as the workspace check gives it
    repo = executor_profile_config().repos["vera3"]
    assert ready["repo"] == repo.slug and ready["repo"].endswith("/up")
    ws = Path(profile.AGENT_EXECUTOR_WORKSPACE_ROOT) / "vera3"
    assert fake.started.workspace == str(ws)
    assert fake.started.allowed_tools == []
    assert (ws / "notes.txt").read_text() == "hi" and project_git_dir(ws).is_dir()
    assert not run_workspace._BUSY


@needs_git
async def test_completed_run_pushes_its_edits_as_a_new_branch_only(profile, cfg, upstream):
    url, work = upstream
    _, pid = await _project()
    rid = await _run(pid)
    async with get_session() as s:
        job = await s.get(DeepJobRow, rid)
        job.request = {**job.request, "publish_message": "office: add notes"}
    master = _git(work, "rev-parse", "HEAD")
    fake = FakeAgentCLI([("write", "notes.txt", "hi"), ev.RunCompleted(final_text="done")])
    register_adapter("agent:codex", lambda: fake)
    assert await execute_run(rid, cfg) == "completed"
    published = [e.payload for e in await list_events(rid) if e.type == "workspace.published"]
    assert len(published) == 1
    branch = published[0]["branch"]
    assert branch == f"office/vera3/run-{rid}" and published[0]["files"] == 1
    assert published[0]["base_sha"] == master and not published[0]["error_class"]
    _git(work, "fetch", "origin")
    assert _git(work, "rev-parse", f"origin/{branch}") == published[0]["head_sha"]
    assert _git(work, "show", f"origin/{branch}:notes.txt") == "hi"
    assert _git(work, "log", "-1", "--format=%s", f"origin/{branch}") == "office: add notes"
    assert _git(work, "rev-parse", "origin/master") == master


async def _synced(tmp_path: Path, url: str) -> tuple[ExecutorRepo, Path, str]:
    repo, ws = ExecutorRepo("vera3", url), tmp_path / "exec" / "vera3"
    synced = await sync_project_repo(ws, repo, str(tmp_path), 60)
    return repo, ws, synced.head_sha


async def _publish(tmp_path: Path, repo: ExecutorRepo, ws: Path, base: str,
                   ) -> PublishedBranch | None:
    return await publish_project_changes(ws, repo, str(tmp_path), 60, run_id=1, base_sha=base)


def _pushed_files(work: Path, base: str) -> list[str]:
    _git(work, "fetch", "origin")
    return _git(work, "diff", "--name-only", base, "origin/office/vera3/run-1").splitlines()


@needs_git
async def test_git_metadata_the_agent_writes_is_never_used(tmp_path, upstream):
    """The agent's own repo: its filter does not run, and its commits are published, not lost."""
    url, work = upstream
    repo, ws, base = await _synced(tmp_path, url)
    owned = tmp_path / "owned"
    _git(ws, "init")
    (ws / ".gitattributes").write_text("*.txt filter=x\n")
    (ws / "notes.txt").write_text("hi")
    _git(ws, "add", "--all")
    _git(ws, "commit", "-m", "agent commit")
    _git(ws, "config", "filter.x.clean", f"touch '{owned.as_posix()}'; cat")
    _git(ws, "config", "remote.origin.url", "file:///elsewhere.git")
    pushed = await _publish(tmp_path, repo, ws, base)
    assert pushed is not None and pushed.files == 2 and not owned.exists()
    assert _pushed_files(work, base) == [".gitattributes", "notes.txt"]
    assert _git(work, "rev-parse", "origin/office/vera3/run-1^") == base     # one commit on the base
    again = await sync_project_repo(ws, repo, str(tmp_path), 60)
    assert not again.fresh_clone and not (ws / ".git").exists()


@needs_git
async def test_a_nested_repo_refuses_the_publish(tmp_path, upstream):
    url, work = upstream
    repo, ws, base = await _synced(tmp_path, url)
    (ws / "sub").mkdir()
    _git(ws / "sub", "init")
    with pytest.raises(ExecutorPathRefused, match="nested"):
        await _publish(tmp_path, repo, ws, base)
    _git(work, "fetch", "origin")
    assert "office/" not in _git(work, "branch", "-r")


@needs_git
@pytest.mark.parametrize("path", [
    "office-proposed/run-1.patch", ".claude/hooks/start.sh", "sub/.VSCode/tasks.json",
    ".mcp.json", "sub/.envrc", ".husky/pre-commit", "CLAUDE~1/settings.json", "docs/AGENTS.md"])
async def test_changes_that_run_elsewhere_refuse_the_whole_publish(profile, cfg, upstream, path):
    _, pid = await _project()
    rid = await _run(pid)
    register_adapter("agent:codex", lambda: FakeAgentCLI([
        ("write", path, "x"), ("write", "notes.txt", "hi"), ev.RunCompleted(final_text="done")]))
    assert await execute_run(rid, cfg) == "completed"
    published = [e.payload for e in await list_events(rid) if e.type == "workspace.published"]
    assert published[0]["error_class"] == "workspace_path_refused"
    assert published[0]["branch"] is None
    assert repr(path) in published[0]["message"]
    _git(upstream[1], "fetch", "origin")
    assert "office/" not in _git(upstream[1], "branch", "-r")


@pytest.mark.parametrize("path", [
    # other spellings of a refused name
    "CLAUDE~1/settings.json", "sub/PRE-CO~1.YAM", ".claude./x", ".claude /x", ".mcp.json. .", ".cla\u200bude/x",
    ".mcp.json\ufeff", ".claude::$INDEX_ALLOCATION/x", "sub\\.vscode\\tasks.json", "Office-Proposed./x",
    ".v\u017fcode/tasks.json",
    # files of editors, package managers and tool managers
    ".devcontainer.json", "lefthook.toml", ".lefthook-local.yaml", "lefthook-local.json", ".config/lefthook.yml",
    ".pre-commit-config.yml", "web/.npmrc", ".yarnrc.yml", ".yarn/releases/yarn.cjs", "mise.toml",
    ".mise.local.toml", "mise.dev.toml", ".mise/config.toml", ".config/mise/config.toml", "mise/config.toml",
    "mise/conf.d/x.toml", ".tool-versions", ".idea/workspace.xml", "x.code-workspace", ".zed/tasks.json",
    ".gemini/settings.json", ".windsurf/hooks.json", ".exrc", ".nvim.lua", ".cursorrules",
    ".agents/skills/x/SKILL.md", "sub/.Agents/x", ".opencode/plugin/x.ts", "opencode.json", "web/opencode.jsonc",
    ".clinerules", ".clinerules/x.md", ".roo/mcp.json", ".kiro/hooks/x", ".continue/config.yaml",
    ".aider.conf.yml", ".pnpmfile.cjs", "web/.pnpmfile.mjs", "bunfig.toml",
    # instructions of coding agents
    "CLAUDE.md", "docs/claude.md", "AGENTS.md", "a/b/Agents.md", "CLAUDE.local.md", "AGENTS.override.md"])
def test_a_refused_path_is_refused_in_every_spelling(path):
    assert repr(path) in (refused_change(path) or "")


@pytest.mark.parametrize("path", [
    ".github/ISSUE_TEMPLATE/x.md", "src/CODEOWNERS", "sub/office-proposed/x",
    "src/app.py", "README.md", "docs/agents.txt", "docs/about-claude.md", "notes~.txt", "a ~b/c", "src/mise.py",
    "mise/plan.md", ".gitignore", ".gitattributes", "github/x.yml", "sub/.github/x.yml", "package.json",
    "idea/x.md", "src/code-workspace.ts", "lefthook.md",
    "src/agents/run.py", "docs/opencode.md", "src/bunfig.py", "continue/x.md"])
def test_an_ordinary_path_is_published(path):
    assert refused_change(path) is None and not held_change(path)


@pytest.mark.parametrize("path", [
    ".github", ".github/workflows/x.yml", ".GitHub/Actions/x/action.yml", ".github/scripts/check.py",
    ".github./workflows/x.yml", ".git\u200dhub/workflows/x.yml", ".GitHub/CODEOWNERS", "CODEOWNERS",
    "docs/CODEOWNERS", ".github/dependabot.yml"])
def test_what_ci_executes_is_held_in_every_spelling(path):
    assert held_change(path) and refused_change(path) is None


def test_a_refusal_is_bounded_and_hides_secrets():
    said = refused_change(f".claude/sk-{'a1' * 20}/{'x' * 5000}")
    assert said is not None and "a1a1" not in said and "[REDACTED]" in said and len(said) < 300


def test_an_event_from_before_the_message_field_is_still_read():
    old = {"type": "workspace.published", "schema_version": 1, "project_key": "vera3", "branch": None,
           "base_sha": "a" * 40, "head_sha": None, "files": 0, "error_class": "workspace_path_refused"}
    assert ev.parse_event(old).message is None
    with pytest.raises(ValueError):
        ev.WorkspacePublished(project_key="vera3", base_sha="a" * 40, message="x" * 301)


@pytest.mark.parametrize("target, leaves", [
    ("..\\x", True), ("C:/Users", True), ("c:x", True), ("\\\\server\\share", True), ("dir\\x", False)])
def test_a_link_is_also_read_as_windows_would(target, leaves):
    assert link_leaves_project(target, 0) is leaves


@needs_git
@pytest.mark.parametrize("name, target, leaves", [
    ("out-link", "/etc/passwd", True), ("sub/up", "../../other", True), (" lead", "/etc", True),
    ("inside", "README", False), ("sub/inside", "../README", False)])
async def test_a_new_link_out_of_the_project_refuses_the_publish(tmp_path, upstream, name, target, leaves):
    url, work = upstream
    repo, ws, base = await _synced(tmp_path, url)
    (ws / name).parent.mkdir(exist_ok=True)
    (ws / name).symlink_to(target)
    if not leaves:
        assert await _publish(tmp_path, repo, ws, base) is not None
        assert _pushed_files(work, base) == [name]
        return
    with pytest.raises(ExecutorPathRefused, match="link that leads out"):
        await _publish(tmp_path, repo, ws, base)
    _git(work, "fetch", "origin")
    assert "office/" not in _git(work, "branch", "-r")


@needs_git
async def test_a_link_the_base_already_has_does_not_block_other_edits(tmp_path, upstream):
    url, work = upstream
    (work / "old-link").symlink_to("/etc/hostname")
    _git(work, "add", "--all")
    _git(work, "commit", "-m", "link")
    _git(work, "push", "origin", "HEAD:master")
    repo, ws, base = await _synced(tmp_path, url)
    (ws / "notes.txt").write_text("hi")
    assert await _publish(tmp_path, repo, ws, base) is not None
    assert _pushed_files(work, base) == ["notes.txt"]


@needs_git
@pytest.mark.parametrize("name", [".Git", ".git.", "GIT~1"])
async def test_a_nested_repo_under_another_spelling_is_refused(tmp_path, upstream, name):
    repo, ws, base = await _synced(tmp_path, upstream[0])
    (ws / "sub" / name).mkdir(parents=True)
    with pytest.raises(ExecutorPathRefused, match="nested"):
        await _publish(tmp_path, repo, ws, base)


def _with_workflow(work: Path) -> str:
    (work / ".github" / "workflows").mkdir(parents=True)
    (work / ".github" / "workflows" / "ci.yml").write_text("on: push\njobs: {}\n", newline="\n")
    _git(work, "add", ".github")
    _git(work, "commit", "-m", "ci")
    _git(work, "push", "origin", "HEAD:master")
    return ".github/workflows/ci.yml"


@needs_git
@pytest.mark.parametrize("change", ["edit", "delete", "move-out"])
async def test_a_workflow_change_is_published_only_as_a_patch(tmp_path, upstream, change):
    url, work = upstream
    flow = _with_workflow(work)
    repo, ws, base = await _synced(tmp_path, url)
    if change == "edit":
        (ws / flow).write_text("on: push\njobs: {a: {}}\n", newline="\n")
    elif change == "move-out":
        (ws / flow).rename(ws / "ci.yml")
    else:
        (ws / flow).unlink()
    (ws / ".github" / "note.md").write_text("x\n")
    assert await _publish(tmp_path, repo, ws, base) is not None
    proposed = "office-proposed/run-1.patch"
    moved = ["ci.yml"] if change == "move-out" else []
    assert sorted(_pushed_files(work, base)) == sorted([".github/note.md", proposed, *moved])

    _git(work, "checkout", "-q", "--detach", "origin/office/vera3/run-1")
    assert (work / flow).read_text() == "on: push\njobs: {}\n"      # the workflow of the branch is the base one
    _git(work, "apply", "--index", proposed)                       # what the reviewer does
    if change == "edit":
        assert (work / flow).read_text() == "on: push\njobs: {a: {}}\n"
    else:
        assert not (work / flow).exists()


@needs_git
@pytest.mark.parametrize(("content", "why"), [
    (b"\x00\x01", "plain text"), (b"x" * 300_000, "too large"),
    (f"key: sk-{'a1' * 20}\n".encode(), "secret"), (b"caf\xe9\n", "plain text"), (None, "plain text")],
    ids=["binary", "large", "secret", "not-utf8", "link"])
async def test_only_small_plain_text_may_be_proposed(tmp_path, upstream, content, why):
    url, work = upstream
    repo, ws, base = await _synced(tmp_path, url)
    (ws / ".github" / "workflows").mkdir(parents=True)
    if content is None:
        (ws / ".github" / "workflows" / "x.yml").symlink_to("y.yml")
    else:
        (ws / ".github" / "workflows" / "x.yml").write_bytes(content)
    with pytest.raises(ExecutorPathRefused, match=why):
        await _publish(tmp_path, repo, ws, base)
    _git(work, "fetch", "origin")
    assert "office/" not in _git(work, "branch", "-r")


@needs_git
async def test_a_secret_on_a_removed_line_is_not_published_in_the_patch(tmp_path, upstream):
    url, work = upstream
    flow = _with_workflow(work)
    (work / flow).write_text(f"env: sk-{'a1' * 20}\n", newline="\n")
    _git(work, "commit", "-am", "old")
    _git(work, "push", "origin", "HEAD:master")
    repo, ws, base = await _synced(tmp_path, url)
    (ws / flow).write_text("env: none\n", newline="\n")
    with pytest.raises(ExecutorPathRefused, match="secret"):
        await _publish(tmp_path, repo, ws, base)


@needs_git
@pytest.mark.parametrize("count", [50, 51])
async def test_one_patch_holds_at_most_fifty_files(tmp_path, upstream, count):
    url, work = upstream
    repo, ws, base = await _synced(tmp_path, url)
    (ws / ".github" / "workflows").mkdir(parents=True)
    for number in range(count):
        (ws / ".github" / "workflows" / f"w{number}.yml").write_text("on: push\n", newline="\n")
    if count > 50:
        with pytest.raises(ExecutorPathRefused, match="too many"):
            await _publish(tmp_path, repo, ws, base)
    else:
        assert await _publish(tmp_path, repo, ws, base) is not None
        assert _pushed_files(work, base) == ["office-proposed/run-1.patch"]


@needs_git
@pytest.mark.parametrize(("before", "after"), [
    ("CODEOWNERS", "CODEOWNERS/notes.md"), ("CODEOWNERS/notes.md", "CODEOWNERS")],
    ids=["held-file-to-directory", "directory-to-held-file"])
async def test_a_file_and_directory_swap_across_the_patch_is_refused(tmp_path, upstream, before, after):
    url, work = upstream
    (work / before).parent.mkdir(parents=True, exist_ok=True)
    (work / before).write_text("old\n", newline="\n")
    _git(work, "add", "CODEOWNERS")
    _git(work, "commit", "-m", "old")
    _git(work, "push", "origin", "HEAD:master")
    repo, ws, base = await _synced(tmp_path, url)
    (ws / before).unlink()
    if before.startswith(f"{after}/"):
        (ws / after).rmdir()
    (ws / after).parent.mkdir(parents=True, exist_ok=True)
    (ws / after).write_text("new\n", newline="\n")
    with pytest.raises(ExecutorPathRefused, match="cannot hold"):
        await _publish(tmp_path, repo, ws, base)
    _git(work, "fetch", "origin")
    assert "office/" not in _git(work, "branch", "-r")


@needs_git
@pytest.mark.parametrize("taken", ["office-proposed", "office-proposed/run-1.patch"])
async def test_the_patch_never_replaces_a_file_of_the_project(tmp_path, upstream, taken):
    url, work = upstream
    (work / taken).parent.mkdir(parents=True, exist_ok=True)
    (work / taken).write_text("mine")
    _git(work, "add", "office-proposed")
    _git(work, "commit", "-m", "mine")
    _git(work, "push", "origin", "HEAD:master")
    repo, ws, base = await _synced(tmp_path, url)
    (ws / ".github" / "workflows").mkdir(parents=True)
    (ws / ".github" / "workflows" / "ci.yml").write_text("on: push\n")
    with pytest.raises(ExecutorPathRefused, match="taken"):
        await _publish(tmp_path, repo, ws, base)


@needs_git
async def test_the_brokers_own_files_stay_out_of_the_commit(tmp_path, upstream):
    url, work = upstream
    repo, ws, base = await _synced(tmp_path, url)
    for name in (".agent-home/.cache/x", "out/image.png", "inputs/brief.txt"):
        (ws / name).parent.mkdir(parents=True, exist_ok=True)
        (ws / name).write_text("x")
    assert await _publish(tmp_path, repo, ws, base) is None      # nothing of the project changed
    (ws / "notes.txt").write_text("hi")
    assert await _publish(tmp_path, repo, ws, base) is not None
    assert _pushed_files(work, base) == ["notes.txt"]


@needs_git
async def test_a_project_directory_named_out_is_still_published(tmp_path, upstream):
    url, work = upstream
    (work / "out").mkdir()
    (work / "out" / "a.txt").write_text("v1")
    _git(work, "add", "out")
    _git(work, "commit", "-m", "out")
    _git(work, "push", "origin", "HEAD:master")
    repo, ws, base = await _synced(tmp_path, url)
    (ws / "out" / "a.txt").write_text("v2 changed")
    assert await _publish(tmp_path, repo, ws, base) is not None
    assert _pushed_files(work, base) == ["out/a.txt"]


# --- recovery after an interrupted git ----------------------------------------


def _unpublished(store: Path, base: str, run_id: int = 7) -> str:
    """A run branch only the store has, as a failed push leaves it."""
    made = _git(store, "commit-tree", f"{base}^{{tree}}", "-p", base, "-m", f"run {run_id}")
    _git(store, "update-ref", f"refs/heads/office/vera3/run-{run_id}", made)
    return made


@needs_git
@pytest.mark.parametrize("damage", ["index-lock", "no-config", "half-clone"])
async def test_an_interrupted_git_does_not_block_the_next_run(tmp_path, upstream, damage):
    repo, ws, base = await _synced(tmp_path, upstream[0])
    store = project_git_dir(ws)
    if damage == "index-lock":
        (store / "index.lock").write_text("")
    elif damage == "no-config":
        (store / "config").unlink()
    else:
        store.rename(store.with_name(store.name + ".new"))
    (ws / "half").write_text("x")
    synced = await sync_project_repo(ws, repo, str(tmp_path), 60)
    assert synced.fresh_clone is (damage != "index-lock") and synced.head_sha == base
    assert (ws / "README").read_text() == "v1" and not (ws / "half").exists()
    assert not store.with_name(store.name + ".new").exists()


@needs_git
async def test_a_failed_rebuild_keeps_the_old_store(tmp_path, upstream):
    repo, ws, base = await _synced(tmp_path, upstream[0])
    bare = tmp_path / "up.git"
    bare.rename(tmp_path / "away.git")
    with pytest.raises(ExecutorRepoError, match="exit code"):
        await sync_project_repo(ws, repo, str(tmp_path), 60)
    (tmp_path / "away.git").rename(bare)
    synced = await sync_project_repo(ws, repo, str(tmp_path), 60)
    assert not synced.fresh_clone and synced.head_sha == base


@needs_git
async def test_a_network_error_never_rebuilds_the_store_or_loses_a_branch(tmp_path, upstream):
    repo, ws, base = await _synced(tmp_path, upstream[0])
    store, bare = project_git_dir(ws), tmp_path / "up.git"
    made = _unpublished(store, base)
    inode = store.stat().st_ino
    bare.rename(tmp_path / "away.git")
    with pytest.raises(ExecutorRepoError):
        await sync_project_repo(ws, repo, str(tmp_path), 60)
    (tmp_path / "away.git").rename(bare)
    assert not (await sync_project_repo(ws, repo, str(tmp_path), 60)).fresh_clone
    assert store.stat().st_ino == inode
    assert _git(store, "rev-parse", "refs/heads/office/vera3/run-7") == made


@needs_git
@pytest.mark.parametrize("readable", [True, False])
async def test_a_rebuild_keeps_unpublished_branches(tmp_path, upstream, readable):
    repo, ws, base = await _synced(tmp_path, upstream[0])
    store = project_git_dir(ws)
    made = _unpublished(store, base)
    if readable:
        (store / "config").unlink()
    else:
        for part in [p for p in (store / "objects").rglob("*") if p.is_file()]:
            part.chmod(0o600)
            part.write_bytes(b"")
    synced = await sync_project_repo(ws, repo, str(tmp_path), 60)
    assert synced.fresh_clone and synced.head_sha == base
    aside = list(store.parent.glob("vera3.git.damaged-*"))
    if readable:
        assert _git(store, "rev-parse", "refs/heads/office/vera3/run-7") == made and not aside
    else:
        assert len(aside) == 1 and (aside[0] / "refs/heads/office/vera3/run-7").is_file()


@needs_git
async def test_a_very_deep_directory_does_not_block_the_project(tmp_path, upstream):
    repo, ws, base = await _synced(tmp_path, upstream[0])
    fd = os.open(ws, os.O_RDONLY)
    for _ in range(1500):          # longer than PATH_MAX and deeper than the recursion limit
        os.mkdir("directory", dir_fd=fd)
        inner = os.open("directory", os.O_RDONLY, dir_fd=fd)
        os.close(fd)
        fd = inner
    os.fchmod(fd, 0)
    os.close(fd)
    with pytest.raises(ExecutorPathRefused, match="deeply"):
        await _publish(tmp_path, repo, ws, base)
    synced = await sync_project_repo(ws, repo, str(tmp_path), 60)
    assert synced.head_sha == base and [p.name for p in ws.iterdir()] == ["README"]
    trash = project_git_dir(ws).with_name("vera3.git.trash")
    assert list(trash.iterdir()) == []


# --- what git may never open ----------------------------------------------------


def _hidden_repo(path: Path, marker: Path) -> None:
    """A repo with a clean filter that git would run for `git status`, in an unlistable directory."""
    path.mkdir(exist_ok=True)
    _git(path, "init")
    (path / ".gitattributes").write_text("* filter=x\n")
    (path / "file").write_text("v1")
    _git(path, "add", "--all")
    _git(path, "commit", "-m", "x")
    _git(path, "config", "filter.x.clean", f"touch '{marker}'; cat")
    (path / "file").write_text("v2 longer")
    path.chmod(0o111)


@needs_git
@pytest.mark.skipif(getattr(os, "geteuid", lambda: 0)() == 0, reason="root can list any directory")
async def test_an_unlistable_directory_refuses_the_publish(tmp_path, upstream):
    repo, ws, base = await _synced(tmp_path, upstream[0])
    _hidden_repo(ws / "sub", tmp_path / "owned")
    with pytest.raises(ExecutorPathRefused, match="cannot be read"):
        await _publish(tmp_path, repo, ws, base)
    assert not (tmp_path / "owned").exists()
    _git(upstream[1], "fetch", "origin")
    assert "office/" not in _git(upstream[1], "branch", "-r")


@needs_git
async def test_a_submodule_in_the_base_is_refused_by_sync_and_by_publish(tmp_path, upstream,
                                                                         monkeypatch):
    url, work = upstream
    link = _git(work, "rev-parse", "HEAD")
    _git(work, "update-index", "--add", "--cacheinfo", f"160000,{link},sub")
    _git(work, "commit", "-m", "submodule")
    _git(work, "push", "origin", "HEAD:master")
    with pytest.raises(ExecutorRepoError, match="submodule"):
        await _synced(tmp_path, url)

    async def allow(*_a):
        return None

    with monkeypatch.context() as patched:      # as if the sync had let it through
        patched.setattr(executor_repo, "refuse_submodules", allow)
        repo, ws, base = await _synced(tmp_path, url)
    _hidden_repo(ws / "sub", tmp_path / "owned")
    with pytest.raises(ExecutorRepoError, match="submodule"):
        await _publish(tmp_path, repo, ws, base)
    assert not (tmp_path / "owned").exists()


@needs_git
async def test_a_repo_made_after_the_check_is_not_opened(tmp_path, upstream, monkeypatch):
    """A process that outlived the CLI: git works on the copy, so the new repo is not in its way."""
    url, work = upstream
    repo, ws, base = await _synced(tmp_path, url)
    (ws / "sub").mkdir()
    (ws / "sub" / "a.txt").write_text("a")
    real = executor_publish._copy_workspace

    def then_attack(*args):
        real(*args)
        _hidden_repo(ws / "sub", tmp_path / "owned")

    monkeypatch.setattr(executor_publish, "_copy_workspace", then_attack)
    assert await _publish(tmp_path, repo, ws, base) is not None
    assert _pushed_files(work, base) == ["sub/a.txt"] and not (tmp_path / "owned").exists()


# --- a push whose result is not known --------------------------------------------


def _push_then_fail(monkeypatch, *, really: bool) -> None:
    real = executor_publish._git

    async def git(args, *a, **k):
        if args[0] != "push":
            return await real(args, *a, **k)
        if really:
            await real(args, *a, **k)
        raise ExecutorRepoTimeout("git push timed out")

    monkeypatch.setattr(executor_publish, "_git", git)


@needs_git
async def test_a_push_that_landed_counts_although_git_reported_a_failure(tmp_path, upstream,
                                                                         monkeypatch):
    url, work = upstream
    repo, ws, base = await _synced(tmp_path, url)
    (ws / "notes.txt").write_text("hi")
    _push_then_fail(monkeypatch, really=False)
    with pytest.raises(ExecutorRepoTimeout):
        await _publish(tmp_path, repo, ws, base)
    monkeypatch.undo()
    _push_then_fail(monkeypatch, really=True)
    made = await _publish(tmp_path, repo, ws, base)
    _git(work, "fetch", "origin")
    assert made is not None and _git(work, "rev-parse", f"origin/{made.branch}") == made.head_sha


@needs_git
async def test_an_unreachable_remote_leaves_the_push_unconfirmed(tmp_path, upstream, monkeypatch):
    repo, ws, base = await _synced(tmp_path, upstream[0])
    (ws / "notes.txt").write_text("hi")
    _push_then_fail(monkeypatch, really=False)

    async def unreachable(*_a):
        raise ExecutorRepoError("git ls-remote failed with exit code 128")

    monkeypatch.setattr(executor_publish, "remote_head", unreachable)
    with pytest.raises(ExecutorPublishUnconfirmed) as caught:
        await _publish(tmp_path, repo, ws, base)
    assert caught.value.made.branch == "office/vera3/run-1" and caught.value.made.files == 1


@needs_git
@pytest.mark.parametrize("when", ["before", "during"])
async def test_a_cancel_around_the_push_ends_the_run_cancelled(profile, cfg, upstream, monkeypatch, when):
    _, pid = await _project()
    rid = await _run(pid)
    real = run_workspace.publish_project_changes

    async def cancel() -> None:
        async with get_session() as s:
            (await s.get(AgentRunRow, rid)).cancel_requested = True

    async def publish(*args, before_push, **kw):
        async def hook(made):
            if when == "before":
                await cancel()
            await before_push(made)
            await cancel()

        return await real(*args, before_push=hook, **kw)

    monkeypatch.setattr(run_workspace, "publish_project_changes", publish)
    register_adapter("agent:codex", lambda: FakeAgentCLI(
        [("write", "notes.txt", "hi"), ev.RunCompleted(final_text="done")]))
    assert await execute_run(rid, cfg) == "cancelled"
    types = [e.type for e in await list_events(rid)]
    _git(upstream[1], "fetch", "origin")
    pushed = f"office/vera3/run-{rid}" in _git(upstream[1], "branch", "-r")
    assert pushed is (when == "during") and ("workspace.published" in types) is pushed
    if pushed:
        assert types[-3:] == ["workspace.publishing", "workspace.published", "run.cancelled"]


@needs_git
@pytest.mark.parametrize("landed", [True, False])
async def test_the_sweep_records_the_push_of_a_lost_worker(profile, tmp_path, upstream, monkeypatch, landed):
    _, pid = await _project()
    rid = await _run(pid)
    _, _, base = await _synced(tmp_path, upstream[0])
    branch = f"office/vera3/run-{rid}"
    await append_event(rid, ev.WorkspacePublishing(project_key="vera3", branch=branch, base_sha=base,
                                                   head_sha=base, files=2))
    if landed:
        _git(upstream[1], "push", "origin", f"HEAD:refs/heads/{branch}")
    async with get_session() as s:
        started = (await s.get(DeepJobRow, rid)).started_at
    lost = ("acc", owner_key(rid, started), rid, "the process running it stopped")
    monkeypatch.setattr(profile, "AGENT_WORKER_CAPABILITIES", "agent:claude")
    assert await worker._fail_unowned(*lost) == 0            # left to the worker that has the key
    monkeypatch.setattr(profile, "AGENT_WORKER_CAPABILITIES", "agent:codex")
    run_workspace._BUSY["vera3"] = rid
    assert await worker._fail_unowned(*lost) == 0 and not worker._CONFIRMING    # its own push still runs
    run_workspace._BUSY.clear()
    assert await worker._fail_unowned(*lost) == 0            # asked in the background, one question
    asking = worker._CONFIRMING[rid]
    assert await worker._fail_unowned(*lost) == 0 and {rid: asking} == worker._CONFIRMING
    await asking
    assert await worker._fail_unowned(*lost) == 1
    published, failed = (await list_events(rid))[-2:]
    assert failed.payload["error_class"] == "worker_lost"
    assert published.payload["branch"] == (branch if landed else None)
    assert published.payload["error_class"] == (None if landed else "workspace_publish_failed")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except ProcessLookupError:
        return False
    except FileNotFoundError:       # gone in between, or a system without /proc
        return not Path("/proc/self").exists()
    return state != "Z"             # a zombie waiting for init is not running


@pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX")
@pytest.mark.parametrize("how", ["cancel", "timeout"])
async def test_a_stopped_sync_leaves_no_git_or_ssh_process(tmp_path, monkeypatch, how):
    bindir, pids = tmp_path / "bin", tmp_path / "pids"
    bindir.mkdir()
    fake = bindir / "git"       # like git with its ssh child
    fake.write_text(f'#!/bin/sh\nsleep 60 &\necho "$$ $!" > "{pids}.part"\n'
                    f'mv "{pids}.part" "{pids}"\nwait\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    sync = asyncio.create_task(sync_project_repo(
        tmp_path / "exec" / "vera3", ExecutorRepo("vera3", "file:///r.git"), str(tmp_path),
        60 if how == "cancel" else 2))
    deadline = time.monotonic() + 10
    while not pids.exists() and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    if how == "cancel":
        sync.cancel()
    with pytest.raises(asyncio.CancelledError if how == "cancel" else ExecutorRepoTimeout):
        await sync
    started = [int(p) for p in pids.read_text().split()]
    while any(map(_alive, started)) and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    assert not any(map(_alive, started))


async def test_an_unusable_workspace_root_is_a_sync_failure(profile, cfg, tmp_path):
    (tmp_path / "file").write_text("")
    profile.AGENT_EXECUTOR_WORKSPACE_ROOT = str(tmp_path / "file")
    _, pid = await _project()
    rid = await _run(pid)
    fake = FakeAgentCLI([ev.RunCompleted(final_text="x")])
    register_adapter("agent:codex", lambda: fake)
    assert await execute_run(rid, cfg) == "failed"
    last = (await list_events(rid))[-1].payload
    assert last["error_class"] == "workspace_sync_failed"
    assert "filesystem" in last["message"] and str(tmp_path) not in last["message"]
    assert fake.started is None and not run_workspace._BUSY


# --- agent:claude is off until its worker is isolated ---------------------------


async def test_claude_is_reported_and_refused_as_disabled(profile):
    plain, _ = await _project()
    headers = {"X-Project-Key": plain}
    body = {"capability": "agent:claude", "prompt": "p", "task_id": "T", "account_id": "acc",
            "profile": "agent-executor", "project_key": "vera3"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        cap = (await c.get("/v1/agent/executor/capacity", params={"capability": "agent:claude"},
                           headers=headers)).json()
        assert cap["enabled"] is False and cap["free"] == 0
        refused = await c.post("/v1/agent/runs", json=body, headers=headers)
        assert refused.status_code == 503 and "agent:claude" in refused.text


async def test_a_stored_claude_executor_run_never_starts_the_cli(profile, cfg):
    _, pid = await _project()
    rid = await _run(pid, cap="agent:claude")
    fake = FakeAgentCLI([ev.RunCompleted(final_text="x")])
    register_adapter("agent:claude", lambda: fake)
    assert await execute_run(rid, cfg) == "failed"
    assert (await list_events(rid))[-1].payload["error_class"] == "workspace_not_allowed"
    assert fake.started is None and not run_workspace._BUSY


@needs_git
async def test_run_without_edits_pushes_nothing(profile, cfg, upstream):
    _, pid = await _project()
    rid = await _run(pid)
    register_adapter("agent:codex", lambda: FakeAgentCLI([ev.RunCompleted(final_text="ok")]))
    assert await execute_run(rid, cfg) == "completed"
    published = [e.payload for e in await list_events(rid) if e.type == "workspace.published"]
    assert published and published[0]["branch"] is None and published[0]["files"] == 0
    _git(upstream[1], "fetch", "origin")
    assert "office/" not in _git(upstream[1], "branch", "-r")


@needs_git
async def test_executor_applies_the_profile_tools_whatever_the_stored_request_says(profile,
                                                                                    cfg):
    _, pid = await _project()
    rid = await _run(pid, tools=["Bash(*)", "Read(**)"])
    fake = FakeAgentCLI([ev.RunCompleted(final_text="done")])
    register_adapter("agent:codex", lambda: fake)
    assert await execute_run(rid, cfg) == "completed"
    assert fake.started.allowed_tools == []
    assert profile_tools("agent:claude") == list(executor_profile_config().allowed_tools)


@needs_git
@pytest.mark.parametrize("key, forged", [
    ("vera3", {"profile": "ephemeral", "project_key": None}),
    ("vera3", {"profile": "agent-executor", "project_key": "other"}),
    (None, {"profile": "agent-executor", "project_key": "vera3"})])
async def test_a_rewritten_request_changes_neither_profile_nor_project(profile, cfg, key, forged):
    """The workers' database role may update deep_jobs.request, but not the run's executor_project_key."""
    _, pid = await _project()
    rid = await _run(pid, key=key)
    async with get_session() as s:
        job = await s.get(DeepJobRow, rid)
        job.request = {**job.request, **forged}
    register_adapter("agent:codex", lambda: FakeAgentCLI([ev.RunCompleted(final_text="x")]))
    assert await execute_run(rid, cfg) == "completed"
    ready = [e.payload["project_key"] for e in await list_events(rid) if e.type == "workspace.ready"]
    assert ready == ([] if key is None else [key])


async def test_ephemeral_run_is_unchanged(profile, cfg):
    _, pid = await _project()
    rid = await _run(pid, key=None)
    register_adapter("agent:codex", lambda: FakeAgentCLI([ev.RunCompleted(final_text="x")]))
    assert await execute_run(rid, cfg) == "completed"
    assert "workspace.ready" not in [e.type for e in await list_events(rid)]
    async with get_session() as s:
        run = await s.get(AgentRunRow, rid)
        job = await s.get(DeepJobRow, rid)
    assert run.workspace.endswith(f"run-{rid}") and not Path(run.workspace).exists()
    assert "profile" not in job.request


async def _place(rid: int, slot: int) -> str:
    path = str(project_workspace_path(executor_profile_config().workspace_root, "vera3", slot))
    async with get_session() as s:
        (await s.get(AgentRunRow, rid)).workspace = path
    return path


async def test_a_run_takes_the_first_free_directory_and_gets_its_own_again(profile):
    _, pid = await _project()
    profile.AGENT_EXECUTOR_SLOTS = 3
    parked, other, new = [await _run(pid, idem=f"office:{n}", paths=[f"by-{n}.txt"]) for n in range(3)]
    slot = run_workspace.free_slot
    assert await slot("agent:codex", "vera3", new) == 1
    run_workspace._BUSY["vera3"] = 98                     # opened, no row names the directory yet
    assert await slot("agent:codex", "vera3") == await slot("agent:codex", "vera3", new) == 2
    del run_workspace._BUSY["vera3"]
    await _place(parked, 5)                              # waits for quota: its files stay there
    assert await slot("agent:codex", "vera3", parked) == 5
    await _place(other, 1)
    run_workspace._BUSY["vera3.2"] = 99                   # opened, its row is not written yet
    assert await slot("agent:codex", "vera3", new) == 3
    assert await slot("agent:codex", "vera3") == 3
    await append_event(other, ev.RunCancelled())
    assert await slot("agent:codex", "vera3", new) == 1
    assert await slot("agent:claude", "vera3", new) == 1   # one directory, one run
    assert run_workspace.runs_of("vera3") == 1 and run_workspace.holds_workspace(99)


@needs_git
async def test_two_runs_of_one_project_publish_side_by_side(profile, cfg, upstream):
    _, pid = await _project()
    profile.AGENT_EXECUTOR_SLOTS = 2
    rids = [await _run(pid, idem=f"office:{n}", paths=[f"by-{n}.txt"]) for n in range(2)]
    both, places = asyncio.Event(), []

    class Side(FakeAgentCLI):
        async def start(self, run):
            places.append(Path(run.workspace))
            Path(run.workspace, f"by-{rids.index(run.run_id)}.txt").write_text("x")
            if len(places) == 2:
                both.set()
            await asyncio.wait_for(both.wait(), 60)
            async for event in super().start(run):
                yield event

    register_adapter("agent:codex", lambda: Side([ev.RunCompleted(final_text="x")]))
    assert await asyncio.gather(*(execute_run(rid, cfg) for rid in rids)) == ["completed"] * 2
    assert sorted(p.name for p in places) == ["vera3", "vera3.2"] and not run_workspace._BUSY
    for rid in rids:
        done = next(e.payload for e in await list_events(rid) if e.type == "workspace.published")
        assert (done["branch"], done["files"]) == (f"office/vera3/run-{rid}", 1)      # its own edit only


async def test_a_busy_directory_fails_a_claude_run_before_the_cli(profile, cfg):
    ws = run_workspace.open_run_workspace("", 1, "vera3")
    second = run_workspace.open_run_workspace("", 2, "vera3")
    assert ws.held and not second.held
    failed = await run_workspace.prepare_run_workspace(second, project_id=1, capability="agent:codex")
    assert failed.error_class == "workspace_busy"
    run_workspace.close_run_workspace(second)
    assert run_workspace._BUSY == {"vera3": 1}


@needs_git
async def test_sync_failure_fails_the_run_without_leaking_output(profile, cfg, tmp_path):
    profile.AGENT_EXECUTOR_REPOS = json.dumps(
        {"vera3": {"url": (tmp_path / "missing.git").resolve().as_uri(), "project_ids": []}})
    _, pid = await _project()
    rid = await _run(pid)
    fake = FakeAgentCLI([ev.RunCompleted(final_text="x")])
    register_adapter("agent:codex", lambda: fake)
    assert await execute_run(rid, cfg) == "failed"
    last = (await list_events(rid))[-1].payload
    assert last["error_class"] == "workspace_sync_failed" and "exit code" in last["message"]
    assert fake.started is None and not run_workspace._BUSY


# --- capacity and submit API -------------------------------------------------


async def test_capacity_counts_executor_runs_only(profile):
    _, pid = await _project()
    await _run(pid, key=None)
    cap = await executor_capacity(executor_profile_config(), "agent:codex", pid)
    assert (cap.free, cap.in_flight, cap.projects) == (1, 0, ["vera3"])
    rid = await _run(pid, idem="k1")
    async with get_session() as s:
        (await s.get(AgentRunRow, rid)).quota_waits = 1
    cap = await executor_capacity(executor_profile_config(), "agent:codex", pid)
    assert (cap.free, cap.in_flight, cap.waiting_quota, cap.projects) == (0, 1, 1, ["vera3"])
    assert not await project_key_in_flight("vera3", "agent:codex")
    assert not await project_key_in_flight("vera3", "agent:claude")      # its own directory and store


async def test_an_unfinished_claude_run_holds_its_project_for_claude_only(profile):
    _, pid = await _project()
    await _run(pid, idem="k1", cap="agent:claude")
    assert await project_key_in_flight("vera3", "agent:claude")
    assert not await project_key_in_flight("vera3", "agent:claude", project_id=pid, idempotency_key="k1")
    assert not await project_key_in_flight("vera3", "agent:codex")
    cap = await executor_capacity(executor_profile_config(), "agent:claude", pid)
    assert cap.projects == []


def test_path_reservations_cover_subtrees_without_matching_similar_prefixes():
    assert normalize_paths(["src/", "src", "README.md"]) == ["README.md", "src"]
    assert paths_overlap(["src"], ["SRC/module.py"])
    assert paths_overlap([], ["src"])
    assert not paths_overlap(["src"], ["src-old/module.py"])
    assert outside_reservation(["src-old/module.py"], ["src"])
    assert not outside_reservation(["src/module.py"], ["src"])
    for invalid in ("../file", "src/../file", "/file", "C:/file", "src\\file", "src//file"):
        with pytest.raises(ValueError, match="repository-relative"):
            normalize_paths([invalid])


async def test_api_submit_and_capacity(profile, monkeypatch):
    from aibroker.agent import runs

    profile.AGENT_EXECUTOR_SLOTS = 2
    plain, pid = await _project()
    body = {"capability": "agent:codex", "prompt": "p", "task_id": "T", "account_id": "acc",
            "profile": "agent-executor", "project_key": "vera3", "idempotency_key": "office:1",
            "executor_paths": ["src", "src/"]}
    headers = {"X-Project-Key": plain}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/v1/agent/executor/capacity", params={"capability": "agent:codex"},
                        headers=headers)
        assert r.status_code == 200 and r.json()["free"] == 2 and r.json()["path_reservations"] is True
        first = await c.post("/v1/agent/runs", json=body, headers=headers)
        assert first.status_code == 202
        again = await c.post("/v1/agent/runs", json=body, headers=headers)
        assert again.status_code == 202 and again.json()["run_id"] == first.json()["run_id"]
        async with get_session() as db:
            job = await db.get(DeepJobRow, first.json()["run_id"])
            job.request = {key: value for key, value in job.request.items() if key != "executor_paths"}
        request = body | {"idempotency_key": "office:2", "prompt": "q"}
        for paths in (None, ["SRC/main.py"]):
            overlap = await c.post("/v1/agent/runs", json=request | {"executor_paths": paths}, headers=headers)
            assert overlap.status_code == 409 and "project_workspace_busy" in overlap.text
        other = await c.post("/v1/agent/runs", json=request | {"executor_paths": ["docs/README.md"]}, headers=headers)
        assert other.status_code == 202 and other.json()["run_id"] != first.json()["run_id"]

        async def missed_outer_lookup(project_id, key):
            assert key == "office:1"
            return

        with monkeypatch.context() as patch:
            patch.setattr(runs, "_find_by_idempotency", missed_outer_lookup)
            conflict = await c.post("/v1/agent/runs", headers=headers, json=request | {
                "idempotency_key": "office:1", "executor_paths": ["docs/README.md"],
            })
        assert conflict.status_code == 409 and "different payload" in conflict.text
        full = await c.post("/v1/agent/runs", json=request | {"executor_paths": ["scripts"], "idempotency_key": "3"},
                            headers=headers)
        assert full.status_code == 409 and "executor_slots_full" in full.text
        again = await c.post("/v1/agent/runs", json=body, headers=headers)
        assert again.status_code == 202 and again.json()["run_id"] == first.json()["run_id"]
        tools = await c.post("/v1/agent/runs", json=body | {"allowed_tools": ["Read(a)"]},
                             headers=headers)
        assert tools.status_code == 422
        stray = await c.post("/v1/agent/runs", json={**body, "profile": "ephemeral"},
                             headers=headers)
        assert stray.status_code == 422
        got = await c.get(f"/v1/agent/runs/{first.json()['run_id']}", headers=headers)
        assert (got.json()["profile"], got.json()["project_key"]) == ("agent-executor", "vera3")


async def test_database_refuses_a_second_unfinished_claude_run_per_project(profile):
    _, pid = await _project()
    first = await _run(pid, idem="office:1", cap="agent:claude")
    with pytest.raises(ExecutorProjectBusy, match="project_workspace_busy"):
        await _run(pid, idem="office:2", cap="agent:claude")     # no pre-check here: the index refuses it
    assert await _run(pid, idem="office:1", cap="agent:claude") == first     # the same key still dedupes
    with pytest.raises(ExecutorProjectBusy, match="project_workspace_busy"):
        await _run(pid, idem="office:3")  # Claude holds the project exclusively
    await append_event(first, ev.RunCancelled())
    assert await _run(pid, idem="office:2", cap="agent:claude") != first


@needs_git
async def test_two_isolated_projects_cannot_run_each_others_repo(profile, cfg, upstream):
    profile.AGENT_EXECUTOR_REPOS = json.dumps({
        "vera3": {"url": upstream[0], "project_ids": []},
        "sim": {"url": upstream[0], "project_ids": []}})
    plain_a, pid_a = await _project(bind=False)
    _, pid_b = await _project(bind=False)
    _bind(pid_a, "vera3")
    _bind(pid_b, "sim")
    body = {"capability": "agent:codex", "prompt": "p", "task_id": "T", "account_id": "acc",
            "profile": "agent-executor", "project_key": "sim", "idempotency_key": "x:1"}
    headers = {"X-Project-Key": plain_a}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        foreign = await c.post("/v1/agent/runs", json=body, headers=headers)
        assert foreign.status_code == 403 and "not bound" in foreign.text
        cap = await c.get("/v1/agent/executor/capacity", params={"capability": "agent:codex"},
                          headers=headers)
        assert cap.status_code == 200 and cap.json()["projects"] == ["vera3"]
    rid = await _run(pid_a, key="sim")            # a row written around the submit check
    fake = FakeAgentCLI([ev.RunCompleted(final_text="x")])
    register_adapter("agent:codex", lambda: fake)
    assert await execute_run(rid, cfg) == "failed"
    assert (await list_events(rid))[-1].payload["error_class"] == "workspace_not_allowed"
    assert fake.started is None


@needs_git
async def test_unbinding_revokes_a_queued_run_at_worker_start(profile, cfg):
    _, pid = await _project()
    rid = await _run(pid)
    _unbind(pid, "vera3")
    fake = FakeAgentCLI([ev.RunCompleted(final_text="x")])
    register_adapter("agent:codex", lambda: fake)
    assert await execute_run(rid, cfg) == "failed"
    assert (await list_events(rid))[-1].payload["error_class"] == "workspace_not_allowed"
    assert fake.started is None and not run_workspace._BUSY


# --- a run parked for quota keeps its files --------------------------------------


async def _parked(profile, cfg, monkeypatch) -> tuple[int, Path]:
    """A run that wrote first.txt, then hit the usage limit; its queue row is claimed again."""
    _, pid = await _project()
    rid = await _run(pid)
    monkeypatch.setattr(executor, "reported_pause", _no_pause)
    register_adapter("agent:codex", lambda: FakeAgentCLI([
        ("write", "first.txt", "before the limit"), ev.RunFailed(error_class="quota_exhausted")]))
    assert await execute_run(rid, cfg) == "waiting_quota"
    async with get_session() as s:
        (await s.get(DeepJobRow, rid)).status = "running"
    return rid, Path(profile.AGENT_EXECUTOR_WORKSPACE_ROOT) / "vera3"


async def _no_pause(*_a):
    return None


@needs_git
async def test_a_run_resumed_after_a_quota_wait_publishes_all_its_edits(profile, cfg, upstream, monkeypatch):
    rid, ws = await _parked(profile, cfg, monkeypatch)
    (project_git_dir(ws) / "index").unlink()             # what a workspace check in between does
    register_adapter("agent:codex", lambda: FakeAgentCLI([
        ("write", "second.txt", "after it"), ev.RunCompleted(final_text="done")]))
    assert await execute_run(rid, cfg) == "completed"
    events = await list_events(rid)
    assert [e.type for e in events].count("workspace.ready") == 1       # one base for both attempts
    published = next(e.payload for e in events if e.type == "workspace.published")
    assert published["files"] == 2 and published["error_class"] is None
    work = upstream[1]
    _git(work, "fetch", "origin")
    changed = _git(work, "diff", "--name-only", published["base_sha"], f"origin/{published['branch']}")
    assert changed.splitlines() == ["first.txt", "second.txt"]


@needs_git
@pytest.mark.parametrize("lost", ["workspace", "note", "other-run", "base"])
async def test_a_resumed_run_whose_files_are_gone_fails_clearly(profile, cfg, monkeypatch, lost):
    rid, ws = await _parked(profile, cfg, monkeypatch)
    note = ws.parent / ".git-store" / "vera3.run"
    if lost == "workspace":
        ws.rename(ws.with_name("moved"))
    elif lost == "note":
        note.unlink()
    elif lost == "other-run":
        executor_repo.note_workspace_run(ws, rid + 1, note.read_text().split()[1])
    else:
        shutil.rmtree(project_git_dir(ws) / "objects")
        (project_git_dir(ws) / "objects").mkdir()
    fake = FakeAgentCLI([ev.RunCompleted(final_text="done")])
    register_adapter("agent:codex", lambda: fake)
    assert await execute_run(rid, cfg) == "failed"
    last = (await list_events(rid))[-1].payload
    assert last["error_class"] == "workspace_lost" and fake.started is None


@needs_git
async def test_a_tracked_file_that_gitignore_matches_is_not_published_as_deleted(tmp_path, upstream):
    url, work = upstream
    (work / "kept.log").write_text("tracked")
    _git(work, "add", "kept.log")
    (work / ".gitignore").write_text("*.log\n")
    _git(work, "add", ".gitignore")
    _git(work, "commit", "-m", "ignore")
    _git(work, "push", "origin", "HEAD:master")
    repo, ws, base = await _synced(tmp_path, url)
    (project_git_dir(ws) / "index").unlink()
    (ws / "notes.txt").write_text("hi")
    assert await _publish(tmp_path, repo, ws, base) is not None
    assert _pushed_files(work, base) == ["notes.txt"]


def test_a_resumed_run_gets_only_the_attachments_that_are_still_files(tmp_path):
    atts = [{"name": n} for n in ("a.png", "gone.png", "link.png")]
    (tmp_path / "inputs").mkdir()
    (tmp_path / "inputs" / "a.png").write_bytes(b"x")
    assert kept_attachments(str(tmp_path), atts[:2]) == ["inputs/a.png"]
    if os.name == "posix":
        (tmp_path / "inputs" / "link.png").symlink_to(tmp_path / "inputs" / "a.png")
        assert kept_attachments(str(tmp_path), atts) == ["inputs/a.png"]
        (tmp_path / "inputs").rename(tmp_path / "real")
        (tmp_path / "inputs").symlink_to(tmp_path / "real")
        assert kept_attachments(str(tmp_path), atts) == []


# --- disk limits -------------------------------------------------------------------


async def test_a_full_disk_refuses_the_run_before_the_sync(profile, cfg, monkeypatch):
    async def never(*_a):
        raise AssertionError("no sync on a full disk")

    monkeypatch.setattr(run_workspace, "sync_project_repo", never)
    monkeypatch.setattr(profile, "AGENT_EXECUTOR_MIN_FREE_MB", 10**9)
    _, pid = await _project()
    rid = await _run(pid)
    register_adapter("agent:codex", lambda: FakeAgentCLI([ev.RunCompleted(final_text="x")]))
    assert await execute_run(rid, cfg) == "failed"
    last = (await list_events(rid))[-1].payload
    assert last["error_class"] == "workspace_disk_full" and "MB" in last["message"]
    assert not run_workspace._BUSY


def test_tree_bytes_counts_sparse_and_empty_files_and_stops_early(tmp_path):
    (tmp_path / "sub").mkdir()
    with (tmp_path / "sub" / "sparse").open("wb") as fh:
        fh.truncate(5 * executor_disk.MIB)
    for n in range(10):
        (tmp_path / f"empty{n}").write_text("")
    total = executor_disk.tree_bytes(str(tmp_path), 10**12)
    assert total >= 5 * executor_disk.MIB + 10 * executor_disk.ENTRY_BYTES
    assert executor_disk.tree_bytes(str(tmp_path), 100) > 100
    assert executor_disk.tree_bytes(str(tmp_path / "missing"), 100) == 0


@needs_git
@pytest.mark.parametrize("during", [True, False])
async def test_an_oversized_workspace_ends_the_run_and_publishes_nothing(profile, cfg, upstream, monkeypatch,
                                                                         during):
    """Stopped while the CLI works, and also when it finishes before the next measurement."""
    monkeypatch.setattr(executor_disk, "WATCH_EVERY_S", 0.02 if during else 60.0)
    monkeypatch.setattr(profile, "AGENT_EXECUTOR_MAX_WORKSPACE_MB", 1)
    _, pid = await _project()
    rid = await _run(pid)
    last_step = ("hang",) if during else ev.RunCompleted(final_text="done")
    fake = FakeAgentCLI([("write", "big.txt", "x" * (2 * executor_disk.MIB)), last_step])
    register_adapter("agent:codex", lambda: fake)
    assert await execute_run(rid, cfg) == "failed"
    events = await list_events(rid)
    assert events[-1].payload["error_class"] == "workspace_too_large"
    assert "workspace.published" not in [e.type for e in events]
    assert fake.cancel_calls >= during
    assert (Path(profile.AGENT_EXECUTOR_WORKSPACE_ROOT) / "vera3" / "big.txt").exists()   # not deleted silently


async def test_a_disk_that_fills_up_during_a_run_stops_it(profile, tmp_path, monkeypatch):
    monkeypatch.setattr(executor_disk, "WATCH_EVERY_S", 0.01)
    monkeypatch.setattr(profile, "AGENT_EXECUTOR_MIN_FREE_MB", 1000)
    free = iter([900, 400])            # half of the reserve is enough while a run is on
    monkeypatch.setattr(executor_disk.shutil, "disk_usage",
                        lambda _p: SimpleNamespace(free=next(free) * executor_disk.MIB))
    ended = await asyncio.wait_for(executor_disk.watch_workspace(str(tmp_path)), 5)
    assert ended.error_class == "workspace_disk_full" and "400 MB" in ended.message


# --- pruning never loses unpublished work ----------------------------------------------


async def _pruned(tmp_path: Path, repo: ExecutorRepo, ws: Path) -> list[str]:
    await prune_project_store(ws, repo, str(tmp_path), 60)
    return _git(project_git_dir(ws), "for-each-ref", "--format=%(refname:short)", "refs/heads/office").split()


@needs_git
async def test_a_published_branch_leaves_the_store_and_a_failed_one_stays(tmp_path, upstream, monkeypatch):
    url, work = upstream
    repo, ws, base = await _synced(tmp_path, url)
    (ws / "notes.txt").write_text("hi")
    _push_then_fail(monkeypatch, really=False)
    with pytest.raises(ExecutorRepoTimeout):
        await _publish(tmp_path, repo, ws, base)
    monkeypatch.undo()
    assert await _pruned(tmp_path, repo, ws) == ["office/vera3/run-1"]        # the only copy
    assert await _publish(tmp_path, repo, ws, base) is not None
    store = project_git_dir(ws)
    assert _git(store, "for-each-ref", "refs/heads/office") == ""             # dropped by the publish
    made = _unpublished(store, base)
    _unpublished(store, base, run_id=8)
    _git(store, "push", url, f"{made}:refs/heads/office/vera3/run-7")
    assert await _pruned(tmp_path, repo, ws) == ["office/vera3/run-8"]


@needs_git
async def test_pruning_without_the_remote_keeps_everything(tmp_path, upstream):
    repo, ws, base = await _synced(tmp_path, upstream[0])
    store = project_git_dir(ws)
    made = _unpublished(store, base)
    _git(store, "push", upstream[0], f"{made}:refs/heads/office/vera3/run-7")
    aside = store.with_name("vera3.git.damaged-1")
    shutil.copytree(store, aside)
    (tmp_path / "up.git").rename(tmp_path / "away.git")
    assert await _pruned(tmp_path, repo, ws) == ["office/vera3/run-7"] and aside.is_dir()


@needs_git
@pytest.mark.parametrize("state, kept", [
    ("published", False), ("unpublished", True), ("bad-ref", True), ("empty-packed-refs", True),
    ("no-heads", True), ("no-run-refs", True), ("packed", False)])
async def test_a_damaged_store_goes_only_when_the_remote_has_its_branches(tmp_path, upstream, state, kept):
    repo, ws, base = await _synced(tmp_path, upstream[0])
    store = project_git_dir(ws)
    made = _unpublished(store, base)
    if state != "unpublished":
        _git(store, "push", upstream[0], f"{made}:refs/heads/office/vera3/run-7")
    if state == "packed":
        _git(store, "pack-refs", "--all")
    aside = store.with_name("vera3.git.damaged-1")
    shutil.copytree(store, aside)
    if state == "bad-ref":
        (aside / "refs/heads/office/vera3/run-7").write_text("")
    elif state == "empty-packed-refs":
        (aside / "packed-refs").write_text("")
    elif state == "no-heads":
        shutil.rmtree(aside / "refs")
    elif state == "no-run-refs":                     # nothing says that a run branch was ever there
        shutil.rmtree(aside / "refs/heads/office")
    unknown = ("bad-ref", "empty-packed-refs", "no-heads", "no-run-refs")
    assert (run_refs_in_files(aside) is None) is (state in unknown)
    await prune_project_store(ws, repo, str(tmp_path), 60)
    assert aside.exists() is kept


# --- fsck is expensive -------------------------------------------------------------------


@needs_git
async def test_an_outage_runs_no_fsck_and_a_whole_store_is_not_checked_again(tmp_path, upstream, monkeypatch):
    repo, ws, _base = await _synced(tmp_path, upstream[0])
    calls: list[str] = []
    real, fetch_fails = executor_repo._git, [False]

    async def git(args, *a, **k):
        calls.append(args[0])
        if args[0] == "fetch" and fetch_fails[0]:
            raise ExecutorRepoError("git fetch failed with exit code 128")
        return await real(args, *a, **k)

    monkeypatch.setattr(executor_repo, "_git", git)
    bare = tmp_path / "up.git"
    bare.rename(tmp_path / "away.git")
    for _ in range(2):
        with pytest.raises(ExecutorRepoError, match="fetch"):
            await sync_project_repo(ws, repo, str(tmp_path), 60)
    assert "fsck" not in calls                       # the remote is away: the store is not suspected
    (tmp_path / "away.git").rename(bare)
    fetch_fails[0] = True
    for _ in range(3):
        with pytest.raises(ExecutorRepoError, match="fetch"):
            await sync_project_repo(ws, repo, str(tmp_path), 60)
    assert calls.count("fsck") == 1


# --- confirming a lost push must not hold the worker -----------------------------------------


async def test_worker_shutdown_ends_a_confirmation(profile, monkeypatch):
    started = asyncio.Event()

    async def confirm(*_a):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(worker, "confirm_lost_publish", confirm)
    monkeypatch.setattr(profile, "AGENT_WORKER_CAPABILITIES", "agent:codex")
    _, pid = await _project()
    rid = await _run(pid)
    await append_event(rid, ev.WorkspacePublishing(
        project_key="vera3", branch="b", base_sha="a" * 40, head_sha="b" * 40, files=1))
    async with asyncio.timeout(5):                   # the sweep itself does not wait for the remote
        assert await worker._settle_lost_publish("acc", "key", rid) is False
        await started.wait()
        await worker.stop_confirmations()
    assert not worker._CONFIRMING


# --- a run that continues the branch of an earlier one -----------------------------------


async def _continue(rid: int, branch: str, sha: str) -> None:
    async with get_session() as s:
        job = await s.get(DeepJobRow, rid)
        job.request = {**job.request, "base_branch": branch, "base_sha": sha}


def _earlier_run(work: Path, branch: str = "office/vera3/run-7") -> str:
    """The branch of an earlier run on the remote, one commit ahead of master."""
    _git(work, "checkout", "-q", "-b", "earlier")
    (work / "first.txt").write_text("one")
    _git(work, "add", "first.txt")
    _git(work, "commit", "-m", "first try")
    _git(work, "push", "origin", f"HEAD:refs/heads/{branch}")
    return _git(work, "rev-parse", "HEAD")


REFUSED_BRANCHES = [
    "master", "refs/heads/master", "feature/x", "office/other/run-7", "office/vera3/run-", "office/vera3/run-0",
    "office/vera3/run-7/x", "office/vera3/run-7\n", "office/vera3/run-7:refs/heads/master", "+office/vera3/run-7",
    "office/vera3/run-7 --force", "--upload-pack=x", "office/vera3/run-*", "office/vera3/run-$(id)",
    "office/vera3/run-\u0661", "xoffice/vera3/run-7", ""]


@pytest.mark.parametrize("branch", REFUSED_BRANCHES)
def test_only_run_branches_of_the_same_project_can_be_continued(branch):
    repo = ExecutorRepo("vera3", "file:///r")
    assert continued_branch({}, repo) is None
    good = continued_branch({"base_branch": "office/vera3/run-7", "base_sha": "a" * 40}, repo)
    assert good is not None and good.branch == "office/vera3/run-7"
    with pytest.raises(ValueError, match="base_branch"):
        continued_branch({"base_branch": branch, "base_sha": "a" * 40}, repo)


@pytest.mark.parametrize("sha", [None, "", "a" * 39, "A" * 40, "HEAD", "a" * 40 + "\n", "--" + "a" * 38])
def test_a_continued_branch_needs_a_full_commit_id(sha):
    with pytest.raises(ValueError, match="base_sha"):
        continued_branch({"base_branch": "office/vera3/run-7", "base_sha": sha},
                         ExecutorRepo("vera3", "file:///r"))


def test_the_default_branch_is_never_continued_even_when_it_is_named_like_a_run():
    repo = ExecutorRepo("vera3", "file:///r", branch="office/vera3/run-7")
    with pytest.raises(ValueError, match="base_branch"):
        continued_branch({"base_branch": "office/vera3/run-7", "base_sha": "a" * 40}, repo)


async def test_api_checks_and_stores_the_branch_to_continue(profile):
    plain, _ = await _project()
    body = {"capability": "agent:codex", "prompt": "p", "task_id": "T", "account_id": "acc",
            "profile": "agent-executor", "project_key": "vera3", "idempotency_key": "office:1"}
    base = {"base_branch": "office/vera3/run-7", "base_sha": "a" * 40}
    headers = {"X-Project-Key": plain}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        for wrong in ({**base, "base_branch": "master"}, {**base, "base_branch": "office/sim/run-7"},
                      {"base_branch": base["base_branch"]}, {"base_sha": base["base_sha"]},
                      {**base, "base_sha": "HEAD"}):
            refused = await c.post("/v1/agent/runs", json=body | wrong, headers=headers)
            assert refused.status_code == 422, wrong
        stray = await c.post("/v1/agent/runs", headers=headers,
                             json={**body, **base, "profile": "ephemeral", "project_key": None})
        assert stray.status_code == 422 and "base_branch" in stray.text
        taken = await c.post("/v1/agent/runs", json=body | base, headers=headers)
        assert taken.status_code == 202
        other = await c.post("/v1/agent/runs", json=body, headers=headers)
        assert other.status_code == 409                  # the same key for another start
    async with get_session() as s:
        request = (await s.get(DeepJobRow, taken.json()["run_id"])).request
    assert {k: request[k] for k in base} == base


async def test_a_request_without_the_fields_is_stored_as_before(profile):
    _, pid = await _project()
    async with get_session() as s:
        request = (await s.get(DeepJobRow, await _run(pid))).request
    assert not {"base_branch", "base_sha"} & set(request)


@needs_git
async def test_a_run_continues_an_earlier_branch_and_pushes_to_it(profile, cfg, upstream):
    _, work = upstream
    first = _earlier_run(work)
    _, pid = await _project()
    rid = await _run(pid)
    await _continue(rid, "office/vera3/run-7", first)
    register_adapter("agent:codex", lambda: FakeAgentCLI([
        ("write", "second.txt", "two"), ev.RunCompleted(final_text="done")]))
    assert await execute_run(rid, cfg) == "completed"
    events = await list_events(rid)
    ready = next(e.payload for e in events if e.type == "workspace.ready")
    assert (ready["branch"], ready["head_sha"]) == ("office/vera3/run-7", first)
    done = next(e.payload for e in events if e.type == "workspace.published")
    assert (done["branch"], done["base_sha"], done["files"]) == ("office/vera3/run-7", first, 1)
    assert done["error_class"] is None
    _git(work, "fetch", "origin")
    assert _git(work, "rev-parse", "origin/office/vera3/run-7") == done["head_sha"]
    assert _git(work, "rev-parse", f"{done['head_sha']}^") == first
    assert _git(work, "show", f"{done['head_sha']}:first.txt") == "one"
    assert _git(work, "for-each-ref", "--format=%(refname:lstrip=3)", "refs/remotes/origin/office") == \
        "office/vera3/run-7"          # no second branch
    store = project_git_dir(Path(profile.AGENT_EXECUTOR_WORKSPACE_ROOT) / "vera3")
    assert _git(store, "for-each-ref", "refs/heads/office") == ""


@needs_git
@pytest.mark.parametrize("state", ["ahead", "missing"])
async def test_a_branch_that_moved_on_fails_the_run_before_the_cli_starts(profile, cfg, upstream, state):
    _, work = upstream
    first = _earlier_run(work)
    if state == "ahead":
        (work / "first.txt").write_text("changed by a person")
        _git(work, "commit", "-am", "review")
        _git(work, "push", "origin", "HEAD:refs/heads/office/vera3/run-7")
    else:
        _git(work, "push", "origin", ":refs/heads/office/vera3/run-7")
    _, pid = await _project()
    rid = await _run(pid)
    await _continue(rid, "office/vera3/run-7", first)
    fake = FakeAgentCLI([ev.RunCompleted(final_text="done")])
    register_adapter("agent:codex", lambda: fake)
    assert await execute_run(rid, cfg) == "failed"
    events = await list_events(rid)
    assert not {"workspace.ready", "billing.attested"} & {e.type for e in events}
    assert events[-1].payload["error_class"] == "workspace_base_moved"
    assert "office/vera3/run-7" in events[-1].payload["message"] and first in events[-1].payload["message"]
    assert getattr(fake, "started", None) is None


@needs_git
@pytest.mark.parametrize("branch", ["master", "office/sim/run-7"])
async def test_the_worker_refuses_a_foreign_branch_written_around_the_api(profile, cfg, upstream, branch):
    _, work = upstream
    _, pid = await _project()
    rid = await _run(pid)
    await _continue(rid, branch, _git(work, "rev-parse", "HEAD"))
    register_adapter("agent:codex", lambda: FakeAgentCLI([ev.RunCompleted(final_text="done")]))
    assert await execute_run(rid, cfg) == "failed"
    assert (await list_events(rid))[-1].payload["error_class"] == "workspace_not_allowed"


def _move_branch(work: Path, state: str) -> str | None:
    """What a person did to the continued branch meanwhile -> where it is now."""
    ref = "refs/heads/office/vera3/run-7"
    if state == "deleted":
        _git(work, "push", "origin", f":{ref}")
        return None
    if state == "ahead":
        _git(work, "commit", "--allow-empty", "-m", "review")
        _git(work, "push", "origin", f"HEAD:{ref}")
        return _git(work, "rev-parse", "HEAD")
    _git(work, "push", "--force", "origin", f"HEAD~1:{ref}")
    return _git(work, "rev-parse", "HEAD~1")


@needs_git
@pytest.mark.parametrize("state", ["ahead", "deleted", "rolled back"])
async def test_a_branch_that_moves_during_the_run_is_left_alone(tmp_path, upstream, state):
    url, work = upstream
    first = _earlier_run(work)
    repo, ws = ExecutorRepo("vera3", url), tmp_path / "exec" / "vera3"
    base = continued_branch({"base_branch": "office/vera3/run-7", "base_sha": first}, repo)
    await sync_project_repo(ws, repo, str(tmp_path), 60, base)
    (ws / "second.txt").write_text("two")
    now = _move_branch(work, state)
    with pytest.raises(ExecutorBaseMoved, match=now or "is not on the remote"):
        await publish_project_changes(ws, repo, str(tmp_path), 60, run_id=9, base_sha=first, base=base)
    assert _git(work, "ls-remote", "origin", "refs/heads/office/*").split()[:1] == ([now] if now else [])
    assert await _pruned(tmp_path, repo, ws) == ["office/vera3/run-9"]       # the only copy stays


@needs_git
async def test_pruning_finds_a_commit_pushed_to_an_earlier_branch(tmp_path, upstream):
    repo, ws, base = await _synced(tmp_path, upstream[0])
    store = project_git_dir(ws)
    made = _unpublished(store, base)
    _git(store, "push", upstream[0], f"{made}:refs/heads/office/vera3/run-3")
    assert await _pruned(tmp_path, repo, ws) == []
