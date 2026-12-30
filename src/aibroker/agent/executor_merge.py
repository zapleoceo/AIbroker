"""Trusted merge snapshots; the executor sees project files, never the index or credentials."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from aibroker.agent.executor_profile import ExecutorRepo
from aibroker.agent.executor_repo import (
    ExecutorRepoError,
    _checkout,
    _fetch,
    _git,
    _git_env,
    project_git_dir,
    refuse_submodules,
    ssh_env,
)

AUTHOR = {"GIT_AUTHOR_NAME": "Vera Office executor", "GIT_AUTHOR_EMAIL": "office-executor@users.noreply.github.com",
          "GIT_COMMITTER_NAME": "Vera Office executor", "GIT_COMMITTER_EMAIL": "office-executor@users.noreply.github.com"}
GUIDANCE = ("\nThe broker merges the current default branch. Resolve any conflict markers in the project files, "
            "keep both intended changes and run the affected tests. The broker completes the merge; do not run git.\n")


class ExecutorMergeConflict(ExecutorRepoError):
    """The workspace has the merge result for the executor to resolve before publication."""


class ExecutorMergeUnresolved(ExecutorMergeConflict):
    """Conflict markers are still present; keep the executor's partial resolutions."""


@dataclass(frozen=True)
class MergeState:
    snapshot: str
    parents: tuple[str, ...]
    conflicts: tuple[str, ...] = ()


def _note(workspace: Path, run_id: int) -> Path:
    return project_git_dir(workspace).with_name(f"{workspace.name}.merge-{run_id}.json")


def read_merge(workspace: Path, run_id: int) -> MergeState | None:
    note = _note(workspace, run_id)
    if not note.exists():
        return None
    value = json.loads(note.read_text("utf-8"))
    return MergeState(value["snapshot"], tuple(value["parents"]), tuple(value["conflicts"]))


def save_merge(workspace: Path, run_id: int, state: MergeState) -> None:
    note = _note(workspace, run_id)
    part = note.with_suffix(".part")
    part.write_text(json.dumps({"snapshot": state.snapshot, "parents": state.parents,
                                "conflicts": state.conflicts}), "utf-8")
    part.replace(note)


async def merge_default(workspace: Path, repo: ExecutorRepo, timeout_s: float, head: str, *,
                        credentials_dir: str | None = None) -> MergeState | None:
    """None when head already includes the default branch; otherwise a two-parent snapshot."""
    store = project_git_dir(workspace)
    if credentials_dir is not None:
        await _fetch(store, repo, _git_env(ssh_env(credentials_dir, repo)), timeout_s)
    env = _git_env(AUTHOR)

    async def git(*args: str, allowed: tuple[int, ...] = (0,)) -> str:
        return await _git(list(args), store, env, timeout_s, store=store, allowed_codes=allowed)

    main = await git("rev-parse", f"refs/remotes/origin/{repo.branch}")
    ancestor = await git("merge-base", head, main)
    if ancestor == main:
        return None
    await refuse_submodules(store, main, timeout_s)
    result = await git("merge-tree", "--write-tree", "--name-only", "-z", head, main, allowed=(0, 1))
    tree, *fields = result.split("\0")
    conflicts = tuple(fields[:fields.index("")]) if "" in fields else ()
    snapshot = await git("commit-tree", tree, "-p", head, "-p", main, "-m", "office: merge default branch")
    return MergeState(snapshot, (head, main), conflicts)


async def prepare_merge(workspace: Path, repo: ExecutorRepo, timeout_s: float, run_id: int,
                        head: str) -> None:
    state = await merge_default(workspace, repo, timeout_s, head)
    if state is not None:
        save_merge(workspace, run_id, state)
        await pin_merge(workspace, run_id, state, timeout_s)
        await _checkout(project_git_dir(workspace), workspace, repo, timeout_s, state.snapshot)


async def finish_merge(workspace: Path, repo: ExecutorRepo, credentials_dir: str, timeout_s: float,
                       run_id: int, head: str) -> str:
    state = await merge_default(workspace, repo, timeout_s, head, credentials_dir=credentials_dir)
    if state is None:
        return head
    if state.conflicts:
        save_merge(workspace, run_id, state)
        await pin_merge(workspace, run_id, state, timeout_s)
        raise ExecutorMergeConflict("Resolve the default-branch merge in the workspace: "
                                    + ", ".join(state.conflicts))
    return state.snapshot


async def deliver_conflict(workspace: Path, repo: ExecutorRepo, timeout_s: float, run_id: int, *,
                           target: Path | None = None, limit_bytes: int = 2 * 1024**3,
                           for_claude: bool = False) -> None:
    from aibroker.agent.executor_repo import _discard, _in_thread
    from aibroker.agent.workspace_copy import is_claude_settings, replace_project_tree

    state = read_merge(workspace, run_id)
    if state is None:
        raise ExecutorRepoError("the merge snapshot is missing")
    store = project_git_dir(workspace)
    tree = workspace.with_name(f"{workspace.name}.merge-source")
    try:
        await _checkout(store, tree, repo, timeout_s, state.snapshot)
        listed = await _git(["ls-tree", "-r", "--name-only", "-z", state.parents[0]], store,
                            _git_env({}), timeout_s, store=store)

        def leave_out(parts: tuple[str, ...]) -> bool:
            return parts[0] == ".agent-home" or (for_claude and is_claude_settings(parts))

        await _in_thread(replace_project_tree, tree, target or workspace, limit_bytes, leave_out,
                         frozenset(filter(None, listed.split("\0"))))
    finally:
        await _in_thread(_discard, tree, store)


async def pin_merge(workspace: Path, run_id: int, state: MergeState, timeout_s: float) -> None:
    store = project_git_dir(workspace)
    await _git(["update-ref", f"refs/office-merges/{run_id}", state.snapshot], store, _git_env({}),
               timeout_s, store=store)
