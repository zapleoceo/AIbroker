"""Merge orchestration without git processes or external credentials."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from aibroker.agent import executor_merge as merge
from aibroker.agent import executor_publish as publish
from aibroker.agent.executor_profile import ExecutorRepo
from aibroker.agent.executor_repo import ExecutorBaseMoved, ExecutorRepoTimeout, project_git_dir
from aibroker.agent.workspace_copy import is_claude_settings, replace_project_tree

HEAD, MAIN, TREE, SNAPSHOT = (letter * 40 for letter in "abcd")


@pytest.fixture
def repo() -> ExecutorRepo:
    return ExecutorRepo(project_key="sample", url="file:///unused", branch="master")


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "sample"
    path.mkdir()
    project_git_dir(path).mkdir(parents=True)
    return path


@pytest.mark.parametrize("conflicts", [(), ("docs/one.md", "docs/line\nbreak.md")])
async def test_merge_records_both_parents_and_conflict_paths(monkeypatch, workspace, repo, conflicts):
    calls = []

    async def git(args, *rest, **kwargs):
        calls.append((args, kwargs))
        if args[0] == "rev-parse":
            return MAIN
        if args[0] == "merge-base":
            return "e" * 40
        if args[0] == "merge-tree":
            return "\0".join([TREE, *conflicts, "", "message with private details"])
        if args[0] == "commit-tree":
            return SNAPSHOT
        return ""

    monkeypatch.setattr(merge, "_git", git)
    monkeypatch.setattr(merge, "refuse_submodules", AsyncMock())
    state = await merge.merge_default(workspace, repo, 5, HEAD)
    assert state == merge.MergeState(SNAPSHOT, (HEAD, MAIN), conflicts)
    command, options = next(c for c in calls if c[0][0] == "merge-tree")
    assert command[-2:] == [HEAD, MAIN] and options["allowed_codes"] == (0, 1)
    commit = next(c[0] for c in calls if c[0][0] == "commit-tree")
    assert commit[2:6] == ["-p", HEAD, "-p", MAIN]


async def test_main_already_included_needs_no_merge(monkeypatch, workspace, repo):
    git = AsyncMock(side_effect=[MAIN, MAIN])
    monkeypatch.setattr(merge, "_git", git)
    assert await merge.merge_default(workspace, repo, 5, HEAD) is None
    assert git.await_count == 2


async def test_publication_fetches_fresh_default_with_service_credentials(monkeypatch, workspace, repo):
    fetch = AsyncMock()
    monkeypatch.setattr(merge, "_fetch", fetch)
    monkeypatch.setattr(merge, "ssh_env", lambda credentials, _repo: {"SERVICE_KEY": credentials})
    monkeypatch.setattr(merge, "_git", AsyncMock(side_effect=[MAIN, MAIN]))
    await merge.merge_default(workspace, repo, 5, HEAD, credentials_dir="private-service")
    assert fetch.await_args.args[2]["SERVICE_KEY"] == "private-service"


async def test_fetch_timeout_is_not_treated_as_a_conflict(monkeypatch, workspace, repo):
    monkeypatch.setattr(merge, "_fetch", AsyncMock(side_effect=ExecutorRepoTimeout("timeout")))
    with pytest.raises(ExecutorRepoTimeout):
        await merge.merge_default(workspace, repo, 5, HEAD, credentials_dir="")
    assert merge.read_merge(workspace, 7) is None


async def test_prepare_pins_snapshot_before_replacing_workspace(monkeypatch, workspace, repo):
    state = merge.MergeState(SNAPSHOT, (HEAD, MAIN), ("docs/readme.md",))
    monkeypatch.setattr(merge, "merge_default", AsyncMock(return_value=state))
    pin, checkout = AsyncMock(), AsyncMock()
    monkeypatch.setattr(merge, "pin_merge", pin)
    monkeypatch.setattr(merge, "_checkout", checkout)
    await merge.prepare_merge(workspace, repo, 5, 7, HEAD)
    assert merge.read_merge(workspace, 7) == state
    assert merge.read_merge(workspace, 8) is None
    assert checkout.await_args.args[-1] == SNAPSHOT
    pin.assert_awaited_once()
    assert not list(project_git_dir(workspace).parent.glob("*.part"))
    from aibroker.agent.run_workspace import RunWorkspace, workspace_merge_guidance

    guidance = await workspace_merge_guidance(RunWorkspace(str(workspace), "sample", run_id=7))
    assert "docs/readme.md" in guidance and "non-text conflicts" in guidance


@pytest.mark.parametrize("conflicts", [(), ("docs/readme.md",)])
async def test_publication_conflict_is_persisted_for_retry(monkeypatch, workspace, repo, conflicts):
    state = merge.MergeState(SNAPSHOT, (HEAD, MAIN), conflicts)
    monkeypatch.setattr(merge, "merge_default", AsyncMock(return_value=state))
    monkeypatch.setattr(merge, "pin_merge", AsyncMock())
    if conflicts:
        with pytest.raises(merge.ExecutorMergeConflict, match="docs/readme.md"):
            await merge.finish_merge(workspace, repo, "", 5, 7, HEAD)
        assert merge.read_merge(workspace, 7) == state
    else:
        assert await merge.finish_merge(workspace, repo, "", 5, 7, HEAD) == SNAPSHOT


async def test_resolution_compares_snapshot_but_commits_original_parents(monkeypatch, workspace, repo):
    state = merge.MergeState(SNAPSHOT, (HEAD, MAIN))
    merge.save_merge(workspace, 7, state)
    monkeypatch.setattr(publish, "refuse_submodules", AsyncMock())
    commit = AsyncMock(return_value=publish.PublishedBranch("office/sample/run-7", TREE, 1))
    monkeypatch.setattr(publish, "_commit_changes", commit)
    monkeypatch.setattr(publish, "_discard", lambda *args: None)
    result = await publish.commit_run_changes(workspace, repo, 5, run_id=7, base_sha=HEAD)
    assert result.head_sha == TREE
    args = commit.await_args.args
    assert args[6] == SNAPSHOT and args[-2:] == ((HEAD, MAIN), True)


async def test_unresolved_markers_are_not_published(monkeypatch, workspace, repo):
    merge.save_merge(workspace, 7, merge.MergeState(SNAPSHOT, (HEAD, MAIN), ("docs/one.md",)))
    monkeypatch.setattr(publish, "refuse_submodules", AsyncMock())
    monkeypatch.setattr(publish, "_commit_changes", AsyncMock(
        return_value=publish.PublishedBranch("office/sample/run-7", TREE, 1)))
    monkeypatch.setattr(publish, "_git", AsyncMock(return_value="docs/one.md"))
    monkeypatch.setattr(publish, "_discard", lambda *args: None)
    with pytest.raises(merge.ExecutorMergeUnresolved):
        await publish.commit_run_changes(workspace, repo, 5, run_id=7, base_sha=HEAD)


async def test_push_is_normal_and_removes_only_completed_merge_state(monkeypatch, workspace, repo):
    merge.save_merge(workspace, 7, merge.MergeState(SNAPSHOT, (HEAD, MAIN)))
    monkeypatch.setattr(publish, "remote_head", AsyncMock(return_value=HEAD))
    git = AsyncMock(return_value="")
    monkeypatch.setattr(publish, "_git", git)
    await publish.push_run_branch(project_git_dir(workspace), repo, "", 5,
                                  publish.PublishedBranch("office/sample/run-6", TREE, 1), 7, expected=HEAD)
    command = git.await_args_list[0].args[0]
    assert command[0] == "push" and not any("force" in arg for arg in command)
    assert merge.read_merge(workspace, 7) is None


async def test_moved_pr_is_not_pushed(monkeypatch, workspace, repo):
    monkeypatch.setattr(publish, "remote_head", AsyncMock(return_value=MAIN))
    git = AsyncMock()
    monkeypatch.setattr(publish, "_git", git)
    with pytest.raises(ExecutorBaseMoved):
        await publish.push_run_branch(project_git_dir(workspace), repo, "", 5,
                                      publish.PublishedBranch("office/sample/run-6", TREE, 1), 7, expected=HEAD)
    git.assert_not_awaited()


def test_conflict_delivery_preserves_cli_home_inputs_and_settings(tmp_path):
    source, target = tmp_path / "trusted", tmp_path / "shared"
    source.mkdir()
    target.mkdir()
    (source / "readme.md").write_text("<<<<<<< branch\nours\n=======\ntheirs\n>>>>>>> main\n")
    for directory in (".agent-home", "inputs", "out", ".claude"):
        (target / directory).mkdir()
    (target / ".agent-home" / "state").write_text("session")
    (target / ".claude" / "settings.json").write_text("local settings")
    (target / "readme.md").write_text("old")
    replace_project_tree(source, target, 100000, is_claude_settings)
    assert "<<<<<<<" in (target / "readme.md").read_text()
    assert (target / ".agent-home" / "state").read_text() == "session"
    assert (target / ".claude" / "settings.json").read_text() == "local settings"
    assert (target / "inputs").is_dir() and (target / "out").is_dir()


def test_merge_keeps_ignored_files_and_respects_tracked_deletions(tmp_path):
    source, target = tmp_path / "trusted", tmp_path / "shared"
    source.mkdir()
    target.mkdir()
    (source / "docs").mkdir()
    (source / "docs" / "new.md").write_text("merged")
    (target / "docs").mkdir()
    (target / "docs" / "removed.md").write_text("tracked and deleted by main")
    (target / "docs" / "scratch.txt").write_text("untracked work")
    (target / ".venv").mkdir()
    (target / ".venv" / "installed").write_text("keep environment")
    replace_project_tree(source, target, 100000, lambda _parts: False,
                         frozenset({"docs/removed.md"}))
    assert not (target / "docs" / "removed.md").exists()
    assert (target / "docs" / "scratch.txt").read_text() == "untracked work"
    assert (target / ".venv" / "installed").read_text() == "keep environment"


def test_merge_does_not_follow_a_workspace_directory_link(tmp_path):
    source, target, outside = tmp_path / "trusted", tmp_path / "shared", tmp_path / "outside"
    for path in (source, target, outside):
        path.mkdir()
    (outside / "important").write_text("unchanged")
    (target / "docs").symlink_to(outside, target_is_directory=True)
    (source / "docs").mkdir()
    (source / "docs" / "important").write_text("merged")
    replace_project_tree(source, target, 100000, lambda _parts: False, frozenset({"docs/important"}))
    assert (outside / "important").read_text() == "unchanged"
    assert not (target / "docs").is_symlink()
    assert (target / "docs" / "important").read_text() == "merged"


@pytest.mark.parametrize("resolution_ok", [True, False])
async def test_worker_requests_resolution_before_announcing_a_push(monkeypatch, tmp_path, resolution_ok):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from sqlalchemy import insert

    from aibroker.agent import events as ev
    from aibroker.agent import executor, runs
    from aibroker.agent.fake import FakeAgentCLI
    from aibroker.agent.run_workspace import RunWorkspace
    from aibroker.agent.runs import create_run, list_events
    from aibroker.db import get_session
    from aibroker.db.models import AgentRunRow, DeepJobRow, ProjectRow

    async with get_session() as session:
        await session.execute(insert(ProjectRow).values(
            id=18993, name="merge-test", project_key_hash="test-hash", project_key_prefix="test",
            allowed_scopes=["agent:run"], is_active=True, notes=""))
    rid, _ = await create_run(
        project=SimpleNamespace(id=18993, total_request_cap=None), capability="agent:codex",
        prompt="Keep the owner's requirements", task_id="merge-test", account_id="merge-test",
        session_id=None, idempotency_key=None, wall_timeout_s=30, idle_timeout_s=30,
        allowed_tools=[], executor_project_key="sample")
    async with get_session() as session:
        run = await session.get(AgentRunRow, rid)
        job = await session.get(DeepJobRow, rid)
        job.status = "running"
        request = {**job.request, "client_job": {"no_shell": True}}
    ws = RunWorkspace(str(tmp_path), "sample", True, rid)
    ready = ev.WorkspaceReady(project_key="sample", head_sha=HEAD, branch="master", fresh_clone=False)
    monkeypatch.setattr(executor, "open_run_workspace", lambda *args, **kwargs: ws)
    monkeypatch.setattr(executor, "free_slot", AsyncMock(return_value=1))
    monkeypatch.setattr(executor, "prepare_run_workspace", AsyncMock(return_value=ready))
    monkeypatch.setattr(executor, "note_finished_run", Mock())
    monkeypatch.setattr(executor, "executor_profile_config", lambda: None)
    monkeypatch.setattr(executor, "workspace_problem", lambda *args: None)
    monkeypatch.setattr(runs, "get_settings", lambda: SimpleNamespace(AGENT_FILES_IN_TABLE=False))
    failure = ev.RunFailed(error_class="adapter_error", message="resolution failed")
    stream = AsyncMock(side_effect=[
        (ev.RunCompleted(final_text="first turn"), []),
        (ev.RunCompleted(final_text="resolved") if resolution_ok else failure, [])])
    monkeypatch.setattr(executor, "_stream", stream)
    conflict = ev.WorkspacePublished(project_key="sample", base_sha=HEAD,
                                     error_class="workspace_merge_conflict", message="docs/readme.md")
    calls = []

    async def publication(ws, prepared, run_id, req, **kwargs):
        calls.append(run_id)
        if len(calls) == 1:
            return conflict
        made = publish.PublishedBranch("office/sample/run-7", SNAPSHOT, 1)
        await kwargs["before_push"](made)
        return ev.WorkspacePublished(project_key="sample", base_sha=HEAD, head_sha=SNAPSHOT,
                                     branch=made.branch, files=1)

    monkeypatch.setattr(executor, "publish_run_workspace", publication)
    cfg = executor.ExecConfig(workspace_root=str(tmp_path), env={},
                              codex_paid_continuation_verified_off=True)
    result = await executor._drive_held_gate(run, job, FakeAgentCLI([]), cfg, None, request, {}, None)
    assert result == ("completed" if resolution_ok else "failed")
    assert len(calls) == 2      # a failed resolution saves the work of the run too
    second_spec = stream.await_args_list[1].args[2]
    assert "Keep the owner's requirements" in second_spec.prompt
    assert "docs/readme.md" in second_spec.prompt
    assert stream.await_args_list[1].args[4] <= 30
    events = await list_events(rid)
    assert sum(e.type == "workspace.published" and e.payload["error_class"] == "workspace_merge_conflict"
               for e in events) == 1
    announcements = [e for e in events if e.type == "workspace.publishing"]
    assert len(announcements) == 1
