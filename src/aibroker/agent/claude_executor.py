"""Claude executor readiness: a dedicated login and container without deploy keys or git stores.

The selector enables all bound repositories (*) or the legacy single-project mode.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from pathlib import Path

from sqlalchemy import or_, select

from aibroker.agent import events as ev
from aibroker.agent.codex_cli import _empty_image_dir
from aibroker.agent.constants import GIT_STORES_ROOT
from aibroker.agent.db_role import database_role_problem
from aibroker.agent.executor_profile import (
    CLAUDE_EXECUTOR_ACCOUNT,
    claude_executor_project,
    executor_profile_config,
    reserved_run_problem,
)
from aibroker.agent.executor_repo import GIT_STORE_DIR, ExecutorRepoError
from aibroker.agent.git_client import announce_claude_worker
from aibroker.agent.runs import RunConflict, append_event
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AgentRunRow, DeepJobRow

log = logging.getLogger(__name__)

CHECK_EVERY_S = 15.0
PROC_STATUS = Path("/proc/self/status")
_STATE: dict[str, str | None] = {"problem": "the isolation checks have not run yet"}


def is_claude_executor_worker() -> bool:
    """This process is the worker of the login reserved for the executor."""
    s = get_settings()
    return (bool(claude_executor_project()) and s.AGENT_ACCOUNT_ID.strip() == CLAUDE_EXECUTOR_ACCOUNT
            and "agent:claude" in s.AGENT_WORKER_CAPABILITIES)


def _privilege_problem() -> str | None:
    try:
        lines = (line.split(":", 1) for line in PROC_STATUS.read_text("ascii").splitlines() if ":" in line)
        status = {name: value.strip() for name, value in lines}
    except OSError:
        return "the process privileges cannot be read"
    if status.get("NoNewPrivs") != "1":
        return "no-new-privileges is not set"
    if int(status.get("CapBnd", "1"), 16) != 0:
        return "the container has capabilities (cap_drop ALL is missing)"
    return None


def container_problem() -> str | None:
    """Why this container may not run the Claude executor; None when it is isolated as designed."""
    cfg, project = executor_profile_config(), claude_executor_project()
    if get_settings().AGENT_WORKER_CAPABILITIES.strip() != "agent:claude":
        return "the worker has other capabilities than agent:claude"
    if not cfg.enabled_for("agent:claude") or (
            project != "*" and not cfg.repos[project].project_ids):
        return f"AGENT_EXECUTOR_REPOS binds no broker project to {project!r}"
    if not cfg.allowed_tools:
        return "AGENT_EXECUTOR_ALLOWED_TOOLS is empty or refused"
    for path, what in ((cfg.credentials_dir, "deploy keys"), (str(GIT_STORES_ROOT), "git stores")):
        if os.path.lexists(path) and not _empty_image_dir(path):
            return f"{what} are mounted in this container"
    root = Path(cfg.workspace_root)
    try:
        # .git-store holds only this worker's own notes, trash and unsaved edits; the stores are in agent-git
        projects = set(cfg.repos) if project == "*" else {project}
        def permitted(name: str) -> bool:
            key, dot, slot = name.partition(".")
            return key in projects and (not dot or (project == "*" and slot.isdigit() and int(slot) > 1))

        found = {p.name for p in root.iterdir() if p.name != GIT_STORE_DIR and not permitted(p.name)}
        own = root / GIT_STORE_DIR
        if own.is_dir() and project != "*":
            found |= {p.name for p in own.iterdir()
                      if not p.name.startswith(f"{project}.unsaved-")} - {
                f"{project}.git.trash", f"{project}.run", f"{project}.run.part", f"{project}.unsaved"}
        elif own.is_dir():
            for entry in own.iterdir():
                name = entry.name
                match = next((suffix for suffix in (".git.trash", ".run", ".run.part", ".unsaved")
                              if name.endswith(suffix)), None)
                stem = name[:-len(match)] if match else name.partition(".unsaved-")[0]
                if not permitted(stem) or (match is None and ".unsaved-" not in name):
                    found.add(name)
    except OSError:
        return "the workspace volume cannot be read"
    if found:
        return f"the workspace volume holds more than {project!r}: {sorted(found)[0][:80]!r}"
    if not os.access(root, os.W_OK | os.X_OK):
        return "the workspace volume is not writable"
    return _privilege_problem()


async def refresh_isolation() -> str | None:
    """Check this container and agent-git now -> the problem, or None: then runs may be claimed."""
    try:
        problem = await asyncio.to_thread(container_problem) or await database_role_problem()
        if problem is None:
            await announce_claude_worker(claude_executor_project())
    except (ExecutorRepoError, OSError, ValueError) as exc:
        problem = str(exc) if isinstance(exc, ExecutorRepoError) else type(exc).__name__
    if problem != _STATE["problem"]:
        if problem is None:
            log.info("Claude executor is open for %s", claude_executor_project())
        else:
            log.error("Claude executor is closed: %s", problem)
    _STATE["problem"] = problem
    return problem


def claude_executor_open() -> bool:
    return _STATE["problem"] is None


async def isolation_loop(stop: asyncio.Event) -> None:
    """Repeat the checks until shutdown. A failure closes the claim; it does not stop a run that is on."""
    while not stop.is_set():
        try:
            await refresh_isolation()
        except Exception as exc:  # noqa: BLE001 - an unknown result is a failed check
            log.exception("Claude executor check crashed")
            _STATE["problem"] = type(exc).__name__
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), CHECK_EVERY_S)


async def fail_reserved_runs() -> int:
    """End the queued runs that nobody may start any more: ordinary runs on the reserved login (from
    before the setting was turned on), and runs of the executor's project on another login."""
    project = claude_executor_project()
    if not project:
        return 0
    key, account = AgentRunRow.executor_project_key, AgentRunRow.account_id
    async with get_session() as s:
        rows = (await s.execute(
            select(AgentRunRow.run_id, account, key)
            .join(DeepJobRow, DeepJobRow.id == AgentRunRow.run_id).where(
                DeepJobRow.status == "pending", AgentRunRow.capability == "agent:claude",
                AgentRunRow.outcome.is_(None),
                or_(account == CLAUDE_EXECUTOR_ACCOUNT,
                    key.is_not(None) if project == "*" else key == project)))).all()
    done = 0
    for run_id, run_account, run_key in rows:
        problem = reserved_run_problem(run_account, run_key)
        if problem is None:
            continue
        with contextlib.suppress(RunConflict):
            await append_event(run_id, ev.RunFailed(error_class="account_unavailable", message=problem),
                               only_if_pending=True)
            done += 1
    return done
