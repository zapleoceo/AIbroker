"""Disk limits of the agent-executor profile: free space before a sync, workspace size during a run.

The workspaces and git stores share the server's disk with the database, and a named volume has no
size limit of its own. Nothing is deleted here: a run is refused or stopped with a clear error."""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
from pathlib import Path

from aibroker.agent import events as ev
from aibroker.agent.executor_profile import ExecutorProfileConfig, executor_profile_config

log = logging.getLogger(__name__)

MIB = 1024 * 1024
ENTRY_BYTES = 1024          # every directory entry counts at least this much: empty files use inodes
WATCH_EVERY_S = 15.0


def free_space_problem(root: Path, min_free_mb: float) -> str | None:
    """Why an executor run may not use more disk now; None when there is room."""
    path = root
    while not path.exists() and path != path.parent:
        path = path.parent
    free = shutil.disk_usage(path).free / MIB
    if free >= min_free_mb:
        return None
    return f"only {free:.0f} MB of disk are free, executor runs need {min_free_mb:.0f} MB"


def tree_bytes(root: str, stop_above: int) -> int:
    """Bytes of the files below `root` (links not followed), counted until above `stop_above`. The
    apparent size counts for a sparse file, because a commit would read all of it. Directories that
    cannot be listed are left out: the publish refuses them, and the free-space limit still holds."""
    total, todo = 0, [root]
    while todo and total <= stop_above:
        try:
            with os.scandir(todo.pop()) as entries:
                for entry in entries:
                    info = entry.stat(follow_symlinks=False)
                    used = getattr(info, "st_blocks", 0) * 512
                    total += max(info.st_size, used, ENTRY_BYTES)
                    if entry.is_dir(follow_symlinks=False):
                        todo.append(entry.path)
        except OSError:          # gone or closed since it was listed
            continue
    return total


def workspace_problem(workspace: str, cfg: ExecutorProfileConfig) -> ev.RunFailed | None:
    """The limit a running workspace has crossed, as the event that ends the run. While a run is on,
    half of the start-up reserve must stay free."""
    limit = cfg.max_workspace_mb * MIB
    if tree_bytes(workspace, limit) > limit:
        return ev.RunFailed(error_class="workspace_too_large", message=(
            f"the workspace grew over {cfg.max_workspace_mb} MB; nothing was published, the files stay "
            "until the next run of this project"))
    problem = free_space_problem(Path(cfg.workspace_root), cfg.min_free_mb / 2)
    if problem is not None:
        return ev.RunFailed(error_class="workspace_disk_full",
                            message=f"{problem}; the run was stopped, its files stay until the next run")
    return None


async def watch_workspace(workspace: str, cfg: ExecutorProfileConfig | None = None) -> ev.RunFailed:
    """Runs beside the CLI and returns when a limit is crossed. A large tree is measured less often,
    so that measuring never takes more than a tenth of the time."""
    cfg = cfg or executor_profile_config()
    pause = WATCH_EVERY_S
    while True:
        await asyncio.sleep(pause)
        started = time.monotonic()
        try:
            problem = await asyncio.to_thread(workspace_problem, workspace, cfg)
        except OSError:
            log.exception("cannot measure an executor workspace")
            problem = None
        if problem is not None:
            return problem
        pause = max(WATCH_EVERY_S, 10 * (time.monotonic() - started))
