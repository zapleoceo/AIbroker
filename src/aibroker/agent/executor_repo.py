"""Clone or update one project's repo inside its persistent workspace with a per-repo deploy key.

The private key is the file AGENT_EXECUTOR_CREDENTIALS_DIR/<credential name> (a write deploy key
of exactly that repository, owner decision 13.12) and reaches only the ONE git process through
GIT_SSH_COMMAND: never .git/config, a remote URL, the argv of the agent CLI, a log line or an
event. Host keys are pinned (AGENT_EXECUTOR_CREDENTIALS_DIR/known_hosts, StrictHostKeyChecking).

The git directory is NOT in the workspace: it is <workspace root>/.git-store/<project_key>.git, which
the agent's sandbox can neither read nor write (the workspace root is denied to it). Every worker git
call names it with --git-dir, so a `.git` the agent makes in its workspace is never opened.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shlex
import shutil
import signal
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aibroker.agent.executor_profile import ExecutorRepo

log = logging.getLogger(__name__)

KNOWN_HOSTS = "known_hosts"
GIT_STORE_DIR = ".git-store"      # a project key cannot start with a dot, so no key collides with it
_CONFIG = (f"core.hooksPath={os.devnull}", "core.fsmonitor=false",
           # their defaults are under HOME, which the agent's sandbox may write
           f"core.excludesFile={os.devnull}", f"core.attributesFile={os.devnull}",
           # no background gc: every process must end with the git call that started it
           "gc.autoDetach=false", "maintenance.autoDetach=false")


class ExecutorRepoError(Exception):
    """The repo could not be synced; the message never carries a credential or git's output."""


class ExecutorRepoTimeout(ExecutorRepoError):
    """A git call ran into its time limit and was killed."""


@dataclass(frozen=True)
class SyncedRepo:
    head_sha: str
    branch: str
    fresh_clone: bool


def _private_file(path: Path, what: str) -> Path:
    """A regular file (not a symlink), unreadable by group/others, owned by this user."""
    try:
        info = path.lstat()
    except OSError as exc:
        raise ExecutorRepoError(f"{what} is not readable") from exc
    if not stat.S_ISREG(info.st_mode):
        raise ExecutorRepoError(f"{what} is not a regular file")
    if os.name == "posix" and (info.st_mode & 0o077 or info.st_uid != os.getuid()):
        raise ExecutorRepoError(f"{what} must be 0400/0600 and owned by the worker user")
    return path


def ssh_env(credentials_dir: str, repo: ExecutorRepo) -> dict[str, str]:
    """GIT_SSH_COMMAND with the repo's own deploy key and pinned host keys (none for file://)."""
    if repo.url.startswith("file://"):
        return {}
    if repo.credential is None:
        raise ExecutorRepoError(f"repo {repo.project_key!r} names no deploy key")
    root = Path(credentials_dir)
    key = _private_file(root / repo.credential, f"deploy key {repo.credential!r}")
    hosts = root / KNOWN_HOSTS
    if not hosts.is_file():
        raise ExecutorRepoError("pinned known_hosts is missing")
    return {"GIT_SSH_COMMAND": " ".join([
        "ssh", "-F", "/dev/null", "-i", shlex.quote(str(key)), "-o", "IdentitiesOnly=yes",
        "-o", "IdentityAgent=none", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
        "-o", f"UserKnownHostsFile={shlex.quote(str(hosts))}"])}


def project_git_dir(workspace: Path) -> Path:
    """The trusted git directory of a project workspace: a sibling the agent cannot reach."""
    return workspace.parent / GIT_STORE_DIR / f"{workspace.name}.git"


def _git_env(extra: dict[str, str]) -> dict[str, str]:
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "HOME", "TMPDIR", "TEMP")
           if k in os.environ}
    # HOME is writable by the agent's sandbox, so no global config may reach the worker's git
    env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_ASKPASS": "",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GCM_INTERACTIVE": "never", **extra})
    return env


async def _kill_group(proc: asyncio.subprocess.Process) -> None:
    """SIGKILL git together with its children (ssh, index-pack) and reap it."""
    with contextlib.suppress(ProcessLookupError):
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, signal.SIGKILL)       # git leads its own session/group
        else:
            proc.kill()
    await proc.wait()


async def _git(args: list[str], cwd: Path, env: dict[str, str], timeout_s: float, *,
               store: Path | None = None, work_tree: Path | None = None) -> str:
    """One git call. However it ends (timeout and cancellation included), no process of it is left:
    a survivor could still write the store while the next run uses it."""
    argv = ["git"]
    for option in _CONFIG:
        argv += ["-c", option]
    if store is not None:
        argv.append(f"--git-dir={store}")
    if work_tree is not None:
        argv.append(f"--work-tree={work_tree}")
    proc = await asyncio.create_subprocess_exec(
        *argv, *args, cwd=str(cwd), env=env, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True)
    try:
        out, _err = await asyncio.wait_for(proc.communicate(), timeout_s)
    except BaseException as exc:
        await _kill_group(proc)
        if isinstance(exc, TimeoutError):
            raise ExecutorRepoTimeout(f"git {args[0]} timed out after {timeout_s:.0f}s") from exc
        raise
    if proc.returncode != 0:
        # git's stderr can echo the remote URL or a header: only the exit code leaves this function
        raise ExecutorRepoError(f"git {args[0]} failed with exit code {proc.returncode}")
    return out.decode("utf-8", "replace").strip()


async def _in_thread(func: Callable[..., None], *args: Any) -> None:
    """to_thread that a cancellation cannot outrun: the file work ends before the run does."""
    task = asyncio.ensure_future(asyncio.to_thread(func, *args))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.wait({task})
        raise


def _remove_tree(path: Path) -> None:
    """Delete a directory whatever modes the agent left in it; links are removed, not followed."""
    if path.is_symlink():
        raise ExecutorRepoError("workspace path is a symlink")
    if not path.exists():
        return
    path.chmod(0o700)
    for folder, dirs, _files in os.walk(path):
        for name in dirs:
            entry = Path(folder, name)
            if not entry.is_symlink():
                entry.chmod(0o700)
    shutil.rmtree(path)


def _empty_workspace(workspace: Path) -> None:
    _remove_tree(workspace)
    workspace.mkdir(parents=True, mode=0o700)


def _swap_store(fresh: Path, store: Path) -> None:
    _remove_tree(store)
    fresh.replace(store)


async def _fetch(store: Path, repo: ExecutorRepo, env: dict[str, str], timeout_s: float) -> None:
    refspec = f"+refs/heads/{repo.branch}:refs/remotes/origin/{repo.branch}"
    await _git(["fetch", "--no-tags", "--", repo.url, refspec], store, env, timeout_s, store=store)


async def _checkout(store: Path, workspace: Path, repo: ExecutorRepo, timeout_s: float) -> str:
    """Fill an EMPTIED workspace from the store (no key needed) -> the base commit id."""
    await _in_thread(_empty_workspace, workspace)
    env = _git_env({})
    await _git(["checkout", "--force", "--detach", f"refs/remotes/origin/{repo.branch}"],
               workspace, env, timeout_s, store=store, work_tree=workspace)
    return await _git(["rev-parse", "HEAD"], store, env, timeout_s, store=store)


async def _stored_url(store: Path, timeout_s: float) -> str | None:
    """The remote the store was made for; None when there is no usable store."""
    if not store.is_dir():
        return None
    try:
        return await _git(["config", "--get", "remote.origin.url"], store, _git_env({}), timeout_s,
                          store=store)
    except ExecutorRepoTimeout:
        raise
    except ExecutorRepoError:
        return None


async def sync_project_repo(workspace: Path, repo: ExecutorRepo, credentials_dir: str,
                            timeout_s: float) -> SyncedRepo:
    """Fetch into the project's store, then fill an emptied workspace from origin/<branch>: the run
    starts from the remote branch, never from leftovers.

    A store that a killed git left locked or damaged is rebuilt once, beside the old one, and
    replaces it only when complete. A timeout is not retried: the next run finds the leftovers."""
    env = _git_env(ssh_env(credentials_dir, repo))
    store = project_git_dir(workspace)
    store.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    url = await _stored_url(store, timeout_s)
    if url is not None and url != repo.url:
        raise ExecutorRepoError("workspace repo points at a different remote")
    if url is not None:
        try:
            await _fetch(store, repo, env, timeout_s)
            head = await _checkout(store, workspace, repo, timeout_s)
            return SyncedRepo(head_sha=head, branch=repo.branch, fresh_clone=False)
        except ExecutorRepoTimeout:
            raise
        except ExecutorRepoError as exc:
            log.warning("git store of %s is unusable (%s): rebuilding it", repo.project_key, exc)
    fresh = store.with_name(f"{store.name}.new")
    await _in_thread(_remove_tree, fresh)
    await _git(["init", "--quiet", "--bare", "--template=", "--", str(fresh)], store.parent,
               _git_env({}), timeout_s)
    await _git(["config", "remote.origin.url", repo.url], fresh, _git_env({}), timeout_s,
               store=fresh)
    await _fetch(fresh, repo, env, timeout_s)
    await _in_thread(_swap_store, fresh, store)
    head = await _checkout(store, workspace, repo, timeout_s)
    return SyncedRepo(head_sha=head, branch=repo.branch, fresh_clone=True)
