"""Clone or update one project's repo inside its persistent workspace with a per-repo credential.

The token is read from AGENT_EXECUTOR_CREDENTIALS_DIR/<credential name> and handed to the ONE git
process through GIT_CONFIG_* environment entries: it is never written to .git/config, a remote
URL, the argv, a log line or an event, so the agent CLI that later works in the same directory
cannot read it there.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import os
from dataclasses import dataclass
from pathlib import Path

from aibroker.agent.executor_profile import ExecutorRepo

log = logging.getLogger(__name__)

_MAX_TOKEN_BYTES = 4096


class ExecutorRepoError(Exception):
    """The repo could not be synced; the message never carries a credential or git's output."""


@dataclass(frozen=True)
class SyncedRepo:
    head_sha: str
    branch: str
    fresh_clone: bool


def credential_env(credentials_dir: str, repo: ExecutorRepo) -> dict[str, str]:
    """GIT_CONFIG_* entries carrying the repo's own token as an HTTP header (none for file://)."""
    if repo.credential is None:
        return {}
    path = Path(credentials_dir) / repo.credential
    try:
        raw = path.read_bytes()[: _MAX_TOKEN_BYTES + 1]
    except OSError as exc:
        raise ExecutorRepoError(f"credential {repo.credential!r} is not readable") from exc
    token = raw.decode("utf-8", "replace").strip()
    if not token or len(raw) > _MAX_TOKEN_BYTES or any(c.isspace() for c in token):
        raise ExecutorRepoError(f"credential {repo.credential!r} is empty or malformed")
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    host = repo.url.split("//", 1)[1].split("/", 1)[0]
    return {"GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"http.https://{host}/.extraheader",
            "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}"}


def _git_env(extra: dict[str, str]) -> dict[str, str]:
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "HOME", "TMPDIR", "TEMP")
           if k in os.environ}
    env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_ASKPASS": "",
                "GCM_INTERACTIVE": "never", **extra})
    return env


async def _git(args: list[str], cwd: Path, env: dict[str, str], timeout_s: float) -> str:
    proc = await asyncio.create_subprocess_exec(
        "git", *args, cwd=str(cwd), env=env,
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
    env = _git_env(credential_env(credentials_dir, repo))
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
