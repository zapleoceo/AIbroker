"""Clone or update one project's repo inside its persistent workspace with a per-repo deploy key.

The private key is the file AGENT_EXECUTOR_CREDENTIALS_DIR/<credential name> (a write deploy key
of exactly that repository, owner decision 13.12) and reaches only the ONE git process through
GIT_SSH_COMMAND: never .git/config, a remote URL, the argv of the agent CLI, a log line or an
event. Host keys are pinned (AGENT_EXECUTOR_CREDENTIALS_DIR/known_hosts, StrictHostKeyChecking).
"""
from __future__ import annotations

import asyncio
import logging
import os
import shlex
import stat
from dataclasses import dataclass
from pathlib import Path

from aibroker.agent.executor_profile import ExecutorRepo

log = logging.getLogger(__name__)

KNOWN_HOSTS = "known_hosts"


class ExecutorRepoError(Exception):
    """The repo could not be synced; the message never carries a credential or git's output."""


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


def _git_env(extra: dict[str, str]) -> dict[str, str]:
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "HOME", "TMPDIR", "TEMP")
           if k in os.environ}
    # HOME is writable by the agent's sandbox, so no global config may reach the worker's git
    env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_ASKPASS": "",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GCM_INTERACTIVE": "never", **extra})
    return env


async def _git(args: list[str], cwd: Path, env: dict[str, str], timeout_s: float) -> str:
    proc = await asyncio.create_subprocess_exec(
        "git", "-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false", *args,
        cwd=str(cwd), env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, _err = await asyncio.wait_for(proc.communicate(), timeout_s)
    except TimeoutError as exc:
        proc.kill()
        await proc.wait()
        raise ExecutorRepoError(f"git {args[0]} timed out after {timeout_s:.0f}s") from exc
    if proc.returncode != 0:
        # git's stderr can echo the remote URL or a header: only the exit code leaves this function
        raise ExecutorRepoError(f"git {args[0]} failed with exit code {proc.returncode}")
    return out.decode("utf-8", "replace").strip()


async def sync_project_repo(workspace: Path, repo: ExecutorRepo, credentials_dir: str,
                            timeout_s: float) -> SyncedRepo:
    """Clone into an empty workspace, else fetch and hard-reset to origin/<branch>. Local edits
    of an earlier run are discarded: the run starts from the remote branch, never from leftovers."""
    workspace.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(workspace, 0o700)
    env = _git_env(ssh_env(credentials_dir, repo))
    fresh = not (workspace / ".git").is_dir()
    if fresh:
        if any(workspace.iterdir()):
            raise ExecutorRepoError("workspace is not empty and holds no repo")
        await _git(["clone", "--no-tags", "--branch", repo.branch, "--", repo.url, "."],
                   workspace, env, timeout_s)
    else:
        remote = await _git(["remote", "get-url", "origin"], workspace, env, timeout_s)
        if remote != repo.url:
            raise ExecutorRepoError("workspace repo points at a different remote")
        await _git(["fetch", "--no-tags", "--prune", "origin", repo.branch], workspace, env,
                   timeout_s)
        await _git(["checkout", "--force", "-B", repo.branch, f"origin/{repo.branch}"],
                   workspace, env, timeout_s)
        await _git(["reset", "--hard", f"origin/{repo.branch}"], workspace, env, timeout_s)
        await _git(["clean", "-fdx"], workspace, env, timeout_s)
    head = await _git(["rev-parse", "HEAD"], workspace, env, timeout_s)
    return SyncedRepo(head_sha=head, branch=repo.branch, fresh_clone=fresh)
