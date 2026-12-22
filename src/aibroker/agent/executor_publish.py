"""Publish an agent-executor run's workspace edits as a new branch on the project's remote.

The run starts from origin/<branch> (executor_repo.sync_project_repo). When the CLI finishes with
edits, the final state of the workspace becomes ONE commit on top of that base, pushed as
`office/<project_key>/run-<run_id>` with the same per-repo deploy key. Commits the agent made in a
repo of its own do not matter: their files are in the workspace, and the diff is taken against the
base in the trusted store. The default branch is never pushed and no branch is force-pushed: review
and merge stay with the caller (Office opens the pull request).
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from aibroker.agent.attachments import INPUT_DIR
from aibroker.agent.codex_cli import AGENT_HOME_DIR
from aibroker.agent.executor_profile import ExecutorRepo
from aibroker.agent.executor_repo import (
    ExecutorRepoError,
    _git,
    _git_env,
    _in_thread,
    project_git_dir,
    ssh_env,
)
from aibroker.agent.images import OUT_DIR

AUTHOR_NAME = "Vera Office executor"
AUTHOR_EMAIL = "office-executor@users.noreply.github.com"
MESSAGE_CHARS = 200
REFUSED_TOP_DIR = ".github"      # workflows run with the repository's own secrets and token


class ExecutorPathRefused(ExecutorRepoError):
    """The run changed something an executor may not publish; nothing was pushed."""


@dataclass(frozen=True)
class PublishedBranch:
    branch: str
    head_sha: str
    files: int


def run_branch(project_key: str, run_id: int) -> str:
    return f"office/{project_key}/run-{run_id}"


def commit_message(message: object, run_id: int) -> str:
    text = " ".join(str(message or "").split())[:MESSAGE_CHARS]
    return text or f"office: agent-executor run {run_id}"


def _refuse_nested_repos(workspace: Path, skipped: list[str]) -> None:
    """A `.git` below the top level would make git open a repo (and config) the agent wrote. The
    one at the top level is harmless: git never looks at it when --git-dir names another."""
    for folder, dirs, files in os.walk(workspace):
        if Path(folder) == workspace:
            dirs[:] = [d for d in dirs if d not in skipped and d != ".git"]
        elif ".git" in dirs or ".git" in files:
            raise ExecutorPathRefused("the workspace holds a nested git repository")


async def publish_project_changes(workspace: Path, repo: ExecutorRepo, credentials_dir: str,
                                  timeout_s: float, *, run_id: int, base_sha: str,
                                  message: object = None) -> PublishedBranch | None:
    """None when the run left the tree as it was at `base_sha`; raises ExecutorRepoError (exit code
    only) or ExecutorPathRefused. Only the push gets the deploy key, and it reads the store alone."""
    branch = run_branch(repo.project_key, run_id)
    if branch == repo.branch:
        raise ExecutorRepoError("run branch equals the default branch")
    store = project_git_dir(workspace)
    env = _git_env({"GIT_AUTHOR_NAME": AUTHOR_NAME, "GIT_AUTHOR_EMAIL": AUTHOR_EMAIL,
                    "GIT_COMMITTER_NAME": AUTHOR_NAME, "GIT_COMMITTER_EMAIL": AUTHOR_EMAIL})

    async def git(*args: str) -> str:
        return await _git(list(args), workspace, env, timeout_s, store=store, work_tree=workspace)

    # The broker's own files. out/ and inputs/ may be real project directories: then they count.
    tracked = (await git("ls-tree", "--name-only", "-z", base_sha, "--", OUT_DIR, INPUT_DIR)
               ).split("\0")
    skipped = [AGENT_HOME_DIR, *(d for d in (OUT_DIR, INPUT_DIR) if d not in tracked)]
    await _in_thread(_refuse_nested_repos, workspace, skipped)
    await git("add", "--all", "--", ".", *(f":(top,exclude){d}" for d in skipped))
    # --no-renames: a file moved out of .github must show its old path too
    diff = await git("diff", "--cached", "--name-only", "--no-renames", "--no-ext-diff", "-z",
                     base_sha)
    paths = [p for p in diff.split("\0") if p]
    if not paths:
        return None
    if any(p.split("/", 1)[0].casefold() == REFUSED_TOP_DIR for p in paths):
        raise ExecutorPathRefused("the run changed files under .github/")
    tree = await git("write-tree")
    head = await git("commit-tree", tree, "-p", base_sha, "-m", commit_message(message, run_id))
    await git("update-ref", f"refs/heads/{branch}", head)       # kept if the push fails
    await _git(["push", "--no-verify", "--", repo.url, f"{head}:refs/heads/{branch}"], store,
               _git_env(ssh_env(credentials_dir, repo)), timeout_s, store=store)
    return PublishedBranch(branch=branch, head_sha=head, files=len(paths))
