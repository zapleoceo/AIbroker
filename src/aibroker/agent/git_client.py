"""Calls to agent-git (git_service.py), the container that alone has deploy keys and git stores.

A worker names a run and nothing else: agent-git reads project, repo, base commit and message from the
database. The errors are those of the local git code, so callers do not care where git runs."""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx

from aibroker.agent import events as ev
from aibroker.agent.constants import GIT_API_SOCKET, GIT_WORKER_SOCKET
from aibroker.agent.executor_merge import ExecutorMergeConflict
from aibroker.agent.executor_publish import (
    ExecutorPathRefused,
    ExecutorPublishUnconfirmed,
    PublishedBranch,
)
from aibroker.agent.executor_repo import ExecutorBaseMoved, ExecutorRepoError, SyncedRepo
from aibroker.config import get_settings

log = logging.getLogger(__name__)

CONNECT_TRIES = 10          # a deploy recreates agent-git: wait for it instead of failing the run
CONNECT_PAUSE_S = 2.0
COMMIT_WAIT_S = 300.0       # a finished run asks for its commit again for this long
READY_CACHE_S = 5.0
_READY = {"until": float("-inf"), "value": False}


class GitServiceDown(ExecutorRepoError):
    """No connection to agent-git: it did not get the call."""


class GitServiceSilent(ExecutorRepoError):
    """agent-git got the call and did not answer: it may have done the work."""


class WorkspaceInTheWay(ExecutorRepoError):
    """Something is at the workspace path, so agent-git made no new one there."""


class _Unconfirmed(ExecutorRepoError):
    """agent-git could not learn what became of its push."""


_ERRORS: dict[object, type[ExecutorRepoError]] = {
    "path_refused": ExecutorPathRefused, "in_the_way": WorkspaceInTheWay, "unconfirmed": _Unconfirmed,
    "base_moved": ExecutorBaseMoved, "merge_conflict": ExecutorMergeConflict}


async def _call(name: str, body: dict[str, Any] | None = None, *, socket: Path | None = None,
                timeout_s: float = 5.0, tries: int = 1) -> dict[str, Any]:
    url = f"http://agent-git/internal/v1/{name}"
    limit = httpx.Timeout(timeout_s, connect=2.0)
    for attempt in range(1, tries + 1):
        try:
            transport = httpx.AsyncHTTPTransport(uds=str(socket or GIT_WORKER_SOCKET))
            async with httpx.AsyncClient(transport=transport, timeout=limit) as client:
                reply = await (client.get(url) if body is None else client.post(url, json=body))
            answer = reply.json()
            break
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            if attempt == tries:
                raise GitServiceDown("agent-git is not reachable") from exc
            await asyncio.sleep(CONNECT_PAUSE_S)
        except (httpx.HTTPError, ValueError) as exc:
            raise GitServiceSilent(f"agent-git did not answer the {name} call") from exc
    if not isinstance(answer, dict):
        raise GitServiceSilent(f"agent-git gave no valid answer to the {name} call")
    if reply.status_code != 200:
        error = _ERRORS.get(answer.get("kind"), ExecutorRepoError)
        raise error(str(answer.get("error") or f"agent-git refused the {name} call")[:300])
    return answer


async def _run_call(name: str, run_id: int) -> dict[str, Any]:
    # one call is several git calls, each with its own limit in agent-git; this only ends a hang
    timeout_s = 8 * get_settings().AGENT_EXECUTOR_GIT_TIMEOUT_S + 60
    socket = GIT_API_SOCKET if get_settings().AGENT_EXECUTOR_OPENCODE_ENABLED and not get_settings().AGENT_WORKER_ENABLED else None
    return await _call(name, {"run_id": run_id}, socket=socket, timeout_s=timeout_s, tries=CONNECT_TRIES)


async def sync_run(run_id: int) -> SyncedRepo:
    """agent-git fetches and puts a new checkout at the run's workspace path, which must be free."""
    answer = await _run_call("sync", run_id)
    return SyncedRepo(head_sha=str(answer["head_sha"]), branch=str(answer["branch"]),
                      fresh_clone=bool(answer["fresh_clone"]))


async def base_kept(run_id: int) -> bool:
    """Whether agent-git's store still has the commit this run started from."""
    return (await _run_call("keep", run_id)).get("kept") is True


async def merge_conflicts(run_id: int) -> list[str]:
    """Conflict paths of the trusted snapshot, including conflicts without textual markers."""
    return [str(path) for path in (await _run_call("keep", run_id)).get("conflicts", [])]


async def confirm_push(run_id: int) -> ev.WorkspacePublished:
    """What became of the push announced in the run's workspace.publishing event."""
    return ev.WorkspacePublished.model_validate(await _run_call("confirm", run_id))


async def _push(run_id: int, made: PublishedBranch) -> None:
    try:
        await _run_call("push", run_id)
    except _Unconfirmed as exc:
        raise ExecutorPublishUnconfirmed(made) from exc
    except GitServiceSilent as exc:            # agent-git stopped in the middle: ask the next one
        try:
            result = await confirm_push(run_id)
        except ExecutorRepoError:
            raise ExecutorPublishUnconfirmed(made) from exc
        if result.error_class == "workspace_publish_unconfirmed":
            raise ExecutorPublishUnconfirmed(made) from exc
        if result.error_class is not None:
            raise ExecutorRepoError("the push did not reach the remote") from exc


async def _commit(run_id: int) -> dict[str, Any]:
    """The run's edits exist only in its workspace until this answers, so an agent-git that is away or
    stopped in the middle is asked again. It may repeat a commit that was not announced yet."""
    give_up = time.monotonic() + COMMIT_WAIT_S
    while True:
        try:
            return await _run_call("commit", run_id)
        except (GitServiceDown, GitServiceSilent) as exc:
            if time.monotonic() >= give_up:
                raise
            log.warning("the commit of run %d is tried again: %s", run_id, exc)
        await asyncio.sleep(CONNECT_PAUSE_S)


async def publish_run(run_id: int, before_push: Callable[[PublishedBranch], Awaitable[None]],
                      ) -> PublishedBranch | None:
    """Commit the run's edits in agent-git, record them, push them. `before_push` must store the
    workspace.publishing event: agent-git pushes exactly the commit that event names, and nothing
    without it."""
    answer = await _commit(run_id)
    if answer.get("branch") is None:
        return None
    made = PublishedBranch(branch=str(answer["branch"]), head_sha=str(answer["head_sha"]),
                           files=int(answer["files"]), lint=answer.get("lint"))
    await before_push(made)
    await _push(run_id, made)
    return made


async def announce_claude_worker(project_key: str) -> None:
    """The Claude executor container passed its isolation checks. Raises when agent-git is away or
    cannot serve the project; repeated all the time, because agent-git forgets it after a minute."""
    await _call("ready", {"project_key": project_key})


async def claude_executor_ready() -> bool:
    """For the API: agent-git answers, serves the Claude project, and its worker reported in lately."""
    now = time.monotonic()
    if now < _READY["until"]:
        return bool(_READY["value"])
    try:
        value = (await _call("health", socket=GIT_API_SOCKET, timeout_s=2.0)).get("claude_ready") is True
    except ExecutorRepoError as exc:
        log.warning("Claude executor is not available: %s", exc)
        value = False
    _READY.update(until=now + READY_CACHE_S, value=value)
    return value


async def opencode_executor_projects() -> list[str]:
    """Only configured projects with a usable agent-git key and its OpenCode mount."""
    cfg = get_settings()
    if not cfg.AGENT_EXECUTOR_OPENCODE_ENABLED or not cfg.opencode_runs:
        return []
    root = Path(cfg.AGENT_EXECUTOR_WORKSPACE_ROOT)
    # os.path.ismount cannot recognise same-device bind mounts. The mount table can.
    try:
        mounted = any(line.split()[4] == str(root) for line in Path("/proc/self/mountinfo").read_text().splitlines())
    except (OSError, IndexError):
        mounted = False
    if not mounted:
        return []
    try:
        answer = await _call("health", socket=GIT_API_SOCKET, timeout_s=2.0)
        if answer.get("opencode_ready") is True:
            return [p for p in answer.get("projects", []) if isinstance(p, str)]
    except ExecutorRepoError:
        pass
    return []
