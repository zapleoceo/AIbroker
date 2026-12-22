"""Publish an agent-executor run's workspace edits as a new branch on the project's remote.

The run starts from origin/<branch> (executor_repo.sync_project_repo). When the CLI finishes with
edits, the final state of the workspace becomes ONE commit on top of that base, pushed as
`office/<project_key>/run-<run_id>` with the same per-repo deploy key. Commits the agent made in a
repo of its own do not matter: their files are in the workspace, and the diff is taken against the
base in the trusted store. The default branch is never pushed and no branch is force-pushed: review
and merge stay with the caller (Office opens the pull request).

git never reads the live workspace, because a process of the run may have outlived the CLI and could
add a repository (whose filters git would run with the worker's rights) after any check. The worker
hard-links the files into a directory the agent cannot reach, refuses nested repositories while doing
so, and git works on that copy.
"""
from __future__ import annotations

import logging
import os
import stat
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from aibroker.agent.attachments import INPUT_DIR
from aibroker.agent.codex_cli import AGENT_HOME_DIR
from aibroker.agent.executor_profile import ExecutorRepo
from aibroker.agent.executor_repo import (
    ExecutorRepoError,
    _discard,
    _git,
    _git_env,
    _in_thread,
    _new_dir,
    project_git_dir,
    refuse_submodules,
    remote_head,
    ssh_env,
)
from aibroker.agent.images import OUT_DIR

log = logging.getLogger(__name__)

AUTHOR_NAME = "Vera Office executor"
AUTHOR_EMAIL = "office-executor@users.noreply.github.com"
MESSAGE_CHARS = 200
REFUSED_TOP_DIR = ".github"      # workflows run with the repository's own secrets and token
# Read by an agent CLI, an editor, a shell or a git hook on the machine of whoever checks the branch out,
# before anybody reviewed it: refused in every directory.
REFUSED_DIRS = frozenset({".claude", ".codex", ".cursor", ".devcontainer", ".githooks", ".husky", ".vscode"})
REFUSED_FILES = frozenset({".envrc", ".lefthook.yml", ".mcp.json", ".pre-commit-config.yaml", "lefthook.yml"})
MAX_DEPTH = 100                  # directories inside each other; bounds the recursion and the open files
CONFIRM_TIMEOUT_S = 30.0         # asking the remote what became of a push


class ExecutorPathRefused(ExecutorRepoError):
    """The run changed something an executor may not publish; nothing was pushed."""


@dataclass(frozen=True)
class PublishedBranch:
    branch: str
    head_sha: str
    files: int


class ExecutorPublishUnconfirmed(ExecutorRepoError):
    """The push did not report success and the remote could not be asked: the branch may exist."""

    def __init__(self, made: PublishedBranch) -> None:
        super().__init__("the push result is unknown")
        self.made = made


def run_branch(project_key: str, run_id: int) -> str:
    return f"office/{project_key}/run-{run_id}"


def refused_change(path: str) -> str | None:
    """Why an executor may not publish a change of this repo path; None when it may."""
    parts = path.casefold().split("/")
    if parts[0] == REFUSED_TOP_DIR:
        return "the run changed files under .github/"
    if REFUSED_DIRS.intersection(parts) or parts[-1] in REFUSED_FILES:
        return f"the run changed a file that runs on a developer's machine: {path[:160]!r}"
    return None


def commit_message(message: object, run_id: int) -> str:
    text = " ".join(str(message or "").split())[:MESSAGE_CHARS]
    return text or f"office: agent-executor run {run_id}"


def _link_files(source: int, target: Path, skipped: list[str], depth: int = 0) -> None:
    """Hard-link every file below the open directory `source` into `target`. Directories are opened by
    descriptor and links are never followed, so a swap during the walk cannot lead outside. Anything
    that cannot be listed is refused: git would still have looked inside it."""
    for name in os.listdir(source):
        if depth == 0 and (name == ".git" or name in skipped):
            continue             # git never looks at a top-level .git when --git-dir names another
        if name.casefold() == ".git":
            raise ExecutorPathRefused("the workspace holds a nested git repository")
        mode = os.stat(name, dir_fd=source, follow_symlinks=False).st_mode
        if stat.S_ISREG(mode) or stat.S_ISLNK(mode):
            os.link(name, target / name, src_dir_fd=source, follow_symlinks=False)
        elif stat.S_ISDIR(mode):       # sockets and pipes are left out, as git does
            if depth >= MAX_DEPTH:
                raise ExecutorPathRefused("the workspace directories are nested too deeply")
            (target / name).mkdir(mode=0o700)
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=source)
            try:
                _link_files(child, target / name, skipped, depth + 1)
            finally:
                os.close(child)


def _copy_workspace(workspace: Path, copy: Path, store: Path, skipped: list[str]) -> None:
    _new_dir(copy, store)
    try:
        source = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            _link_files(source, copy, skipped)
        finally:
            os.close(source)
    except PermissionError as exc:
        raise ExecutorPathRefused("the workspace has a directory that cannot be read") from exc


async def commit_run_changes(workspace: Path, repo: ExecutorRepo, timeout_s: float, *, run_id: int,
                             base_sha: str, message: object = None,
                             leave_out: tuple[str, ...] = ()) -> PublishedBranch | None:
    """The workspace as one commit on `base_sha`, on the run's branch in the store only. None when
    nothing changed. `leave_out`: exclude pathspecs whose paths stay as they are in the base."""
    branch = run_branch(repo.project_key, run_id)
    if branch == repo.branch:
        raise ExecutorRepoError("run branch equals the default branch")
    store = project_git_dir(workspace)
    await refuse_submodules(store, base_sha, timeout_s)
    copy = store.with_name(f"{workspace.name}.publish")
    try:
        return await _commit_changes(workspace, copy, store, timeout_s, branch, run_id, base_sha, message,
                                     leave_out)
    finally:
        await _in_thread(_discard, copy, store)


async def push_run_branch(store: Path, repo: ExecutorRepo, credentials_dir: str, timeout_s: float,
                          made: PublishedBranch) -> None:
    """Push that commit as that branch. Only the push and the question about its result get the deploy
    key, and they read the store alone. Raises ExecutorPublishUnconfirmed when nobody knows."""
    try:
        await _git(["push", "--no-verify", "--", repo.url, f"{made.head_sha}:refs/heads/{made.branch}"],
                   store, _git_env(ssh_env(credentials_dir, repo)), timeout_s, store=store)
    except ExecutorRepoError:       # the remote may have taken it all the same (a timeout, a lost answer)
        try:
            found = await remote_head(repo, made.branch, credentials_dir, store.parent,
                                      min(timeout_s, CONFIRM_TIMEOUT_S))
        except ExecutorRepoError as exc:
            raise ExecutorPublishUnconfirmed(made) from exc
        if found != made.head_sha:
            raise
    try:                            # the remote has it now, so the store need not keep it
        await _git(["update-ref", "-d", f"refs/heads/{made.branch}", made.head_sha], store, _git_env({}),
                   timeout_s, store=store)
    except ExecutorRepoError as exc:
        log.warning("could not drop the published %s from the store: %s", made.branch, exc)


async def publish_project_changes(workspace: Path, repo: ExecutorRepo, credentials_dir: str,
                                  timeout_s: float, *, run_id: int, base_sha: str,
                                  message: object = None,
                                  before_push: Callable[[PublishedBranch], Awaitable[None]] | None = None,
                                  ) -> PublishedBranch | None:
    """None when the run left the tree as it was at `base_sha`; raises ExecutorRepoError (exit code
    only), ExecutorPathRefused or ExecutorPublishUnconfirmed. `before_push` is awaited with the exact
    branch and commit right before the push; what it raises stops the push."""
    made = await commit_run_changes(workspace, repo, timeout_s, run_id=run_id, base_sha=base_sha,
                                    message=message)
    if made is None:
        return None
    if before_push is not None:
        await before_push(made)
    await push_run_branch(project_git_dir(workspace), repo, credentials_dir, timeout_s, made)
    return made


async def _commit_changes(workspace: Path, copy: Path, store: Path, timeout_s: float, branch: str,
                          run_id: int, base_sha: str, message: object,
                          leave_out: tuple[str, ...]) -> PublishedBranch | None:
    env = _git_env({"GIT_AUTHOR_NAME": AUTHOR_NAME, "GIT_AUTHOR_EMAIL": AUTHOR_EMAIL,
                    "GIT_COMMITTER_NAME": AUTHOR_NAME, "GIT_COMMITTER_EMAIL": AUTHOR_EMAIL})

    # The broker's own files. out/ and inputs/ may be real project directories: then they count.
    tracked = (await _git(["ls-tree", "--name-only", "-z", base_sha, "--", OUT_DIR, INPUT_DIR], store,
                          env, timeout_s, store=store)).split("\0")
    skipped = [AGENT_HOME_DIR, *(d for d in (OUT_DIR, INPUT_DIR) if d not in tracked)]
    await _in_thread(_copy_workspace, workspace, copy, store, skipped)

    async def git(*args: str) -> str:
        return await _git(list(args), copy, env, timeout_s, store=store, work_tree=copy)

    # The index of the checkout may be gone (a workspace check drops it while a run is parked). Without
    # it, a tracked file that .gitignore matches would look deleted.
    await git("read-tree", base_sha)
    await git("add", "--all", "--", ".", *(f":(top,exclude){d}" for d in skipped), *leave_out)
    # --no-renames: a file moved out of .github must show its old path too
    diff = await git("diff", "--cached", "--name-only", "--no-renames", "--no-ext-diff", "-z",
                     base_sha)
    paths = [p for p in diff.split("\0") if p]
    if not paths:
        return None
    if (refused := next(filter(None, map(refused_change, paths)), None)) is not None:
        raise ExecutorPathRefused(refused)
    tree = await git("write-tree")
    head = await git("commit-tree", tree, "-p", base_sha, "-m", commit_message(message, run_id))
    await git("update-ref", f"refs/heads/{branch}", head)       # kept if the push fails
    return PublishedBranch(branch=branch, head_sha=head, files=len(paths))
