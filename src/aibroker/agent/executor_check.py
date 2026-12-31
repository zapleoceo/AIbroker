"""Worker side of POST /v1/agent/executor/workspace-check: a fresh fetch and both heads of a project.

It runs in the worker because only the worker has the deploy keys and the git stores. The API sends the
project over the private RPC socket (rpc.py) and gets commit ids back: never a key, a path or git's
output. No CLI, model or subscription is involved, and the workspace directory is not opened."""
from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

from aibroker.agent.executor_disk import free_space_problem
from aibroker.agent.executor_profile import (
    ExecutorProfileConfig,
    ExecutorRepo,
    executor_profile_config,
    parallel_runs,
    project_workspace_path,
)
from aibroker.agent.executor_repo import ExecutorRepoError, ExecutorRepoTimeout, read_project_heads
from aibroker.agent.run_workspace import free_slot, store_lock, workspace_in_use

log = logging.getLogger(__name__)

CHECK_WAIT_S = 40.0       # the caller's time limit; Office waits 50 s and its nonce lives 60 s
CHECK_EVERY_S = 10.0      # one check per project key in this many seconds
_RUNNING: dict[str, asyncio.Task[tuple[str, str]]] = {}
_LAST_START: dict[str, float] = {}      # only configured keys get here, so it stays small

CheckReply = tuple[int, dict[str, object]]


class _InUse(Exception):
    """A run took the project before the check got the store."""


async def _heads(cfg: ExecutorProfileConfig, repo: ExecutorRepo, capability: str) -> tuple[str, str]:
    slot = await free_slot(capability, repo.project_key, cfg=cfg)      # the store the next run would get
    workspace = project_workspace_path(cfg.workspace_root, repo.project_key, slot)
    async with store_lock(workspace.name):
        # Asked under the lock: a run that opens from here on waits for the lock before its sync, so
        # the store cannot be replaced under a run that already has its base commit from it.
        if workspace_in_use(workspace.name):
            raise _InUse
        problem = free_space_problem(Path(cfg.workspace_root), cfg.min_free_mb)
        if problem is not None:
            raise ExecutorRepoError(problem)
        return await read_project_heads(workspace, repo, cfg.credentials_dir, cfg.git_timeout_s)


def _finished(key: str, task: asyncio.Task[tuple[str, str]]) -> None:
    _RUNNING.pop(key, None)
    if not task.cancelled() and (exc := task.exception()) is not None:
        reason = exc if isinstance(exc, ExecutorRepoError) else type(exc).__name__
        log.warning("workspace check of %s failed: %s", key, reason)


def _busy(key: str) -> CheckReply:
    return 409, {"error": f"project_workspace_busy: a run holds {key}"}


async def check_workspace(capability: str, project_id: int, project_key: str, *,
                          cfg: ExecutorProfileConfig | None = None) -> CheckReply:
    """(HTTP status, body). Never raises for a failed check.

    The caller waits CHECK_WAIT_S at most. A fetch that takes longer goes on in the background, each
    git call bounded by AGENT_EXECUTOR_GIT_TIMEOUT_S: the first check of a large repo builds its store,
    and stopping it would make every later check start from nothing."""
    cfg = cfg or executor_profile_config()
    if not cfg.enabled_for(capability):
        return 503, {"error": f"agent-executor is not enabled for {capability} in the worker"}
    repo = cfg.repo_for(project_id, project_key)       # the worker's own config decides, not the API
    if repo is None or not cfg.serves(capability, project_key):
        return 403, {"error": "this project is not bound to that project_key"}
    if not parallel_runs(capability) and workspace_in_use(project_key):
        return _busy(project_key)
    now = time.monotonic()
    left = _LAST_START.get(project_key, float("-inf")) + CHECK_EVERY_S - now
    if project_key in _RUNNING or left > 0:
        return 429, {"error": "workspace_check_rate_limited",
                     "retry_after_s": max(1, round(left)) if left > 0 else 10}
    _LAST_START[project_key] = now
    task = asyncio.create_task(_heads(cfg, repo, capability))
    _RUNNING[project_key] = task
    task.add_done_callback(lambda done: _finished(project_key, done))
    await asyncio.wait({task}, timeout=CHECK_WAIT_S)
    if not task.done():
        return 504, {"error": "workspace_check_timeout: the fetch goes on, retry later"}
    if task.cancelled():
        return 503, {"error": "the worker is stopping"}
    exc = task.exception()
    if exc is None:
        local, remote = task.result()
        return 200, {"repo": repo.slug, "branch": repo.branch, "local_head": local,
                     "remote_head": remote}
    if isinstance(exc, _InUse):
        return _busy(project_key)
    if isinstance(exc, ExecutorRepoTimeout):
        return 504, {"error": f"workspace_check_timeout: {exc}"}
    reason = str(exc) if isinstance(exc, ExecutorRepoError) else "workspace filesystem error"
    return 502, {"error": f"workspace_check_failed: {reason}"}


async def stop_checks() -> None:
    """Worker shutdown: end the checks in flight; each kills and reaps its git process."""
    tasks = list(_RUNNING.values())
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
