"""Publish an agent-executor run's workspace edits as a new branch on the project's remote.

The run starts from origin/<branch> (executor_repo.sync_project_repo). When the CLI finishes with
edits, they are committed on `office/<project_key>/run-<run_id>` and pushed with the same per-repo
deploy key. The default branch is never pushed and no branch is force-pushed: review and merge
stay with the caller (Office opens the pull request).
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from aibroker.agent.executor_profile import ExecutorRepo
from aibroker.agent.executor_repo import ExecutorRepoError, _git, _git_env, ssh_env

AUTHOR_NAME = "Vera Office executor"
AUTHOR_EMAIL = "office-executor@users.noreply.github.com"
MESSAGE_CHARS = 200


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


def repo_config(workspace: Path) -> bytes | None:
    """`.git/config` as the sync left it; None when it cannot be read."""
    try:
        return (workspace / ".git" / "config").read_bytes()
    except OSError:
        return None


async def publish_project_changes(workspace: Path, repo: ExecutorRepo, credentials_dir: str,
                                  timeout_s: float, *, run_id: int, message: object = None,
                                  synced_config: bytes | None = None) -> PublishedBranch | None:
    """None when the run left the tree unchanged; raises ExecutorRepoError (exit code only).

    The worker's git runs outside the agent's sandbox and holds the deploy key, so a `.git/config`
    that differs from the synced one (filters, a changed remote) refuses the publish."""
    if synced_config is None or repo_config(workspace) != synced_config:
        raise ExecutorRepoError("the run changed the repo's git config")
    env = _git_env(ssh_env(credentials_dir, repo))
    status = await _git(["status", "--porcelain", "--untracked-files=all"], workspace, env,
                        timeout_s)
    if not status:
        return None
    branch = run_branch(repo.project_key, run_id)
    if branch == repo.branch:
        raise ExecutorRepoError("run branch equals the default branch")
    await _git(["checkout", "-B", branch], workspace, env, timeout_s)
    await _git(["add", "--all"], workspace, env, timeout_s)
    await _git(["-c", f"user.name={AUTHOR_NAME}", "-c", f"user.email={AUTHOR_EMAIL}",
                "commit", "--no-verify", "--no-gpg-sign", "-m", commit_message(message, run_id)],
               workspace, env, timeout_s)
    await _git(["push", "--no-verify", repo.url, f"HEAD:refs/heads/{branch}"], workspace, env,
               timeout_s)
    head = await _git(["rev-parse", "HEAD"], workspace, env, timeout_s)
    return PublishedBranch(branch=branch, head_sha=head, files=len(status.splitlines()))
