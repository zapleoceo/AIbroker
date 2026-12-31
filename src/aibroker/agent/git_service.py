"""agent-git: the only process with deploy keys and git stores of the Claude executor (and of Codex once
it is switched). `python -m aibroker.agent.git_service`; see docs/agent-runs.md, "Claude executor".

It has no model login and takes no prompt. A process of an agent container may reach its socket, so a
call only names a run. Project, repo and message come from the database, whose URL the CLI does not get;
the base commit is the one agent-git synced and noted itself. A push needs the workspace.publishing event
of the worker and pushes the commit it names."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import signal
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any

from sqlalchemy import select

from aibroker.agent.codex_cli import AGENT_HOME_DIR
from aibroker.agent.constants import GIT_API_SOCKET, GIT_WORKER_SOCKET, SUBSCRIPTION_CAPABILITIES
from aibroker.agent.db_role import database_role_problem
from aibroker.agent.executor_capacity import project_key_in_flight
from aibroker.agent.executor_check import CheckReply, check_workspace, stop_checks
from aibroker.agent.executor_disk import MIB, free_space_problem
from aibroker.agent.executor_merge import (
    ExecutorMergeConflict,
    deliver_conflict,
    prepare_merge,
    read_merge,
)
from aibroker.agent.executor_profile import (
    OPENCODE_EXECUTOR_ACCOUNT,
    OPENCODE_EXECUTOR_MODEL,
    ContinuedBranch,
    ExecutorProfileConfig,
    ExecutorRepo,
    continued_branch,
    executor_profile_config,
    opencode_workspace_mounted,
    project_workspace_path,
    reserved_run_problem,
)
from aibroker.agent.executor_prune import prune_project_store
from aibroker.agent.executor_publish import (
    ExecutorPathRefused,
    ExecutorPublishUnconfirmed,
    PublishedBranch,
    commit_run_changes,
    merge_for_publication,
    push_run_branch,
    run_branch,
)
from aibroker.agent.executor_repo import (
    ExecutorBaseMoved,
    ExecutorRepoError,
    _discard,
    _drop_leftovers,
    _git,
    _git_env,
    _in_thread,
    empty_project_trash,
    has_commit,
    note_workspace_run,
    noted_base,
    project_git_dir,
    ssh_env,
    sync_project_repo,
)
from aibroker.agent.rpc import close_private, json_reply, listen_private
from aibroker.agent.run_workspace import confirm_lost_publish, store_lock
from aibroker.agent.workspace_copy import copy_project_tree, is_claude_settings
from aibroker.config import get_settings
from aibroker.db import close_engine, get_session, init_engine
from aibroker.db.models import AgentRunEventRow, AgentRunRow, DeepJobRow
from aibroker.logging_setup import configure_logging

log = logging.getLogger(__name__)

# <capability name>/<project key>: the workspace volumes of the workers, one mount per worker
RUN_WORKSPACES = Path("/var/lib/aibroker/run-workspaces")
READY_FOR_S = 60.0           # how long a report of the Claude worker counts
STOP_WAIT_S = 45.0
CLAUDE_SETTINGS_SPEC = ":(top,exclude,glob,icase).claude/settings*.json"
_CLAUDE_SEEN = {"at": float("-inf")}
_COMMIT_ID = re.compile(r"[0-9a-f]{40,64}")
COMMIT_COPIES = 3            # how often this process copies the edits of one run for its commit
_COPIED: dict[int, int] = {}         # run id -> copies made
_NOT_SERVED: dict[str, str] = {}      # project key -> the reason in the log, so it is written once


class _Refused(Exception):
    """The database does not allow this call for this run."""


@dataclass(frozen=True)
class _Run:
    run_id: int
    project_id: int
    capability: str
    message: object
    repo: ExecutorRepo
    cfg: ExecutorProfileConfig
    base: ContinuedBranch | None = None
    slot: int = 1

    @property
    def target(self) -> str:
        """The one branch this run may push."""
        return self.base.branch if self.base else run_branch(self.repo.project_key, self.run_id)

    @property
    def staging(self) -> Path:
        """Here git works, on the volume of the stores; it exists only during a call."""
        return project_workspace_path(self.cfg.workspace_root, self.repo.project_key, self.slot)

    @property
    def shared(self) -> Path:
        """The agent's workspace, on the volume of its worker."""
        return project_workspace_path(str(RUN_WORKSPACES / self.capability.removeprefix("agent:")),
                                      self.repo.project_key, self.slot)

    @property
    def limit_bytes(self) -> int:
        return self.cfg.max_workspace_mb * MIB

    @property
    def for_claude(self) -> bool:
        return self.capability == "agent:claude"


def _keeps_key_from(capability: str, project_key: str | None) -> bool:
    """The Claude project's key here is closed to Codex, which has a key of its own in its container.
    OpenCode has none: agent-git works for it in a separate namespace (`_git_config`)."""
    return capability == "agent:codex" and project_key == (executor_profile_config().claude_project or None)


def _git_config(capability: str) -> ExecutorProfileConfig:
    cfg = executor_profile_config()
    if capability == "agent:opencode" and cfg.opencode_enabled:
        # Never share Claude/Codex's staging checkout, base note or git store,
        # even if they work on the same project simultaneously.
        root = Path(cfg.workspace_root) / ".opencode"
        root.mkdir(mode=0o700, exist_ok=True)
        cfg = replace(cfg, workspace_root=str(root))
    return cfg


async def _running(run_id: int) -> _Run:
    """The run as the database has it now, or _Refused. A lost run stays `running` until it is swept."""
    async with get_session() as s:
        run = await s.get(AgentRunRow, run_id)
        job = await s.get(DeepJobRow, run_id)
    if run is None or job is None or run.outcome is not None or job.status != "running":
        raise _Refused("the run is not running")
    cfg = _git_config(run.capability)
    key = run.executor_project_key
    repo = cfg.repo_for(run.project_id, key)
    if (repo is None or not cfg.enabled_for(run.capability) or not cfg.serves(run.capability, repo.project_key)
            or _keeps_key_from(run.capability, key)
            or (run.capability == "agent:claude" and reserved_run_problem(run.account_id, key))):
        raise _Refused("the run may not use this project")
    if run.capability == "agent:opencode" and (run.account_id != OPENCODE_EXECUTOR_ACCOUNT
            or run.model != OPENCODE_EXECUTOR_MODEL):
        raise _Refused("OpenCode executor account or model refused")
    request = job.request or {}
    try:
        base = continued_branch(request, repo)
    except ValueError as exc:
        raise _Refused(str(exc)) from exc
    slot = 1
    if run.workspace is not None:
        name = Path(run.workspace).name
        if name != repo.project_key:
            suffix = name.removeprefix(repo.project_key + ".")
            if not suffix.isdigit() or int(suffix) < 2 or name != f"{repo.project_key}.{int(suffix)}":
                raise _Refused("the run has an invalid workspace slot")
            slot = int(suffix)
    return _Run(run_id=run_id, project_id=run.project_id, capability=run.capability,
                message=request.get("publish_message"), repo=repo, cfg=cfg, base=base, slot=slot)


async def _event(run_id: int, event_type: str) -> dict[str, Any] | None:
    async with get_session() as s:
        payload = (await s.execute(
            select(AgentRunEventRow.payload).where(
                AgentRunEventRow.run_id == run_id, AgentRunEventRow.type == event_type)
            .order_by(AgentRunEventRow.seq.desc()).limit(1))).scalar_one_or_none()
    return None if payload is None else dict(payload)


def _commit_id(value: object) -> str:
    """Events are written with the workers' database role, so what git gets from one is checked."""
    if not isinstance(value, str) or not _COMMIT_ID.fullmatch(value):
        raise _Refused("an event of the run names no commit id")
    return value


async def _base_of(run: _Run) -> str:
    """The commit agent-git synced for the run, from its own note beside the store. The event must name the
    same one: the workers' role can write events, and a false base would hide changes from the checks."""
    ready = await _event(run.run_id, "workspace.ready")
    if ready is None:
        raise _Refused("the run has no synced workspace")
    base = _commit_id(ready["head_sha"])
    if base != noted_base(run.staging, run.run_id):
        raise _Refused("agent-git did not sync the run from the commit its event names")
    return base


async def _announced(run: _Run) -> dict[str, Any]:
    """The run's workspace.publishing event: its own project and branch, and real commit ids."""
    event = await _event(run.run_id, "workspace.publishing")
    if event is None or (event["project_key"], event["branch"]) != (run.repo.project_key, run.target):
        raise _Refused("the run announced no push")
    _commit_id(event["base_sha"])
    _commit_id(event["head_sha"])
    return event


async def _stored_head(run: _Run) -> str | None:
    """The commit of the run's own branch in the store; None when the store has no such branch."""
    ref = f"refs/heads/{run_branch(run.repo.project_key, run.run_id)}"
    store = project_git_dir(run.staging)
    return await _git(["for-each-ref", "--format=%(objectname)", ref], store, _git_env({}),
                      run.cfg.git_timeout_s, store=store) or None


async def _drop_staging(run: _Run) -> None:
    await _in_thread(_discard, run.staging, project_git_dir(run.staging))


async def _sync(run: _Run) -> dict[str, Any]:
    if await _event(run.run_id, "workspace.ready") is not None:
        raise _Refused("the run already has its workspace")
    cfg = run.cfg
    await asyncio.to_thread(empty_project_trash, run.staging)
    problem = free_space_problem(Path(cfg.workspace_root), cfg.min_free_mb)
    if problem is not None:
        raise ExecutorRepoError(problem)
    synced = await sync_project_repo(run.staging, run.repo, cfg.credentials_dir, cfg.git_timeout_s,
                                     run.base)
    leave_out = is_claude_settings if run.for_claude else (lambda _parts: False)
    try:
        if run.base is not None:
            await prepare_merge(run.staging, run.repo, cfg.git_timeout_s, run.run_id, synced.head_sha)
        # the CLI's file tools follow links, so none in the workspace may lead out of the project
        await _in_thread(copy_project_tree, run.staging, run.shared, run.limit_bytes, leave_out, True)
        note_workspace_run(run.staging, run.run_id, synced.head_sha)
    finally:
        await _drop_staging(run)
    await prune_project_store(run.staging, run.repo, cfg.credentials_dir, cfg.git_timeout_s)
    return {"head_sha": synced.head_sha, "branch": synced.branch, "fresh_clone": synced.fresh_clone}


async def _keep(run: _Run) -> dict[str, Any]:
    if (await _event(run.run_id, "workspace.ready") is not None
            and noted_base(run.staging, run.run_id) is None):
        return {"kept": False}           # the volume of the stores was replaced meanwhile
    base = await _base_of(run)
    state = read_merge(run.staging, run.run_id)
    return {"kept": await has_commit(project_git_dir(run.staging), base, run.cfg.git_timeout_s),
            "conflicts": list(state.conflicts) if state else []}


async def _commit(run: _Run) -> dict[str, Any]:
    """The run's edits as its one commit. The worker asks again when it got no answer; the files are then
    copied anew, because the commit in the store may be from a call made before the CLI ended. Once a
    push is announced its commit stays. The copies are limited: each costs disk and time."""
    base = await _base_of(run)
    if await _event(run.run_id, "workspace.publishing") is not None:
        raise _Refused("the run already announced its push")
    copies = _COPIED.get(run.run_id, 0)
    if copies >= COMMIT_COPIES:
        raise _Refused("the run asked for its commit too often")
    # half of the start-up reserve, as while the CLI works: a run that was allowed to start can publish
    problem = free_space_problem(Path(run.cfg.workspace_root), run.cfg.min_free_mb / 2)
    if problem is not None:
        raise ExecutorRepoError(problem)
    _COPIED[run.run_id] = copies + 1

    def leave_out(parts: tuple[str, ...]) -> bool:
        return parts in ((".git",), (AGENT_HOME_DIR,)) or (run.for_claude and is_claude_settings(parts))

    await _drop_staging(run)
    await _in_thread(_drop_leftovers, project_git_dir(run.staging))      # of a commit that was killed
    try:
        await _in_thread(copy_project_tree, run.shared, run.staging, run.limit_bytes, leave_out)
        made = await commit_run_changes(
            run.staging, run.repo, run.cfg.git_timeout_s, run_id=run.run_id, base_sha=base,
            message=run.message, leave_out=(CLAUDE_SETTINGS_SPEC,) if run.for_claude else (), base=run.base,
            lint=True)
        if made is not None:
            try:
                made = await merge_for_publication(run.staging, run.repo, run.cfg.credentials_dir,
                                                   run.cfg.git_timeout_s, run.run_id, made)
            except ExecutorMergeConflict:
                await deliver_conflict(run.staging, run.repo, run.cfg.git_timeout_s, run.run_id,
                                       target=run.shared, limit_bytes=run.limit_bytes,
                                       for_claude=run.for_claude)
                _COPIED.pop(run.run_id, None)
                raise
    finally:
        await _drop_staging(run)
    if made is None:
        return {"branch": None}
    return {"branch": made.branch, "head_sha": made.head_sha, "files": made.files, "lint": made.lint}


async def _push(run: _Run) -> dict[str, Any]:
    announced = await _announced(run)
    base = await _base_of(run)
    if announced["base_sha"] != base:
        raise _Refused("the announced push starts from another commit than the run")
    if announced["head_sha"] != await _stored_head(run):
        raise _Refused("the announced commit is not the one agent-git made for the run")
    made = PublishedBranch(branch=str(announced["branch"]), head_sha=str(announced["head_sha"]),
                           files=int(announced["files"]))
    await push_run_branch(project_git_dir(run.staging), run.repo, run.cfg.credentials_dir,
                          run.cfg.git_timeout_s, made, run.run_id, expected=base if run.base else None)
    return {"pushed": True}


async def _confirm(run: _Run) -> dict[str, Any]:
    result = await confirm_lost_publish(await _announced(run), run.project_id)
    # without empty fields: during a deploy the worker may be older and refuse a field it does not know
    return result.model_dump(mode="json", exclude_none=True)


_RUN_CALLS: dict[str, Callable[[_Run], Awaitable[dict[str, Any]]]] = {
    "sync": _sync, "keep": _keep, "commit": _commit, "push": _push, "confirm": _confirm}


async def _answer_run_call(name: str, run_id: int, *, only_opencode: bool = False) -> CheckReply:
    try:
        run = await _running(run_id)
        if only_opencode and run.capability != "agent:opencode":
            raise _Refused("the API may only operate OpenCode executor runs")
        key = run.repo.project_key
        async with store_lock(key):
            # read again: the call may have waited for another run's push, or for its own first one
            return 200, await _RUN_CALLS[name](await _running(run_id))
    except _Refused as exc:
        log.warning("agent-git refused %s of run %d: %s", name, run_id, exc)
        return 409, {"error": str(exc), "kind": "refused"}
    except ExecutorMergeConflict as exc:
        _COPIED.pop(run_id, None)
        return 409, {"error": str(exc)[:300], "kind": "merge_conflict"}
    except ExecutorPublishUnconfirmed as exc:
        return 502, {"error": str(exc), "kind": "unconfirmed"}
    except ExecutorPathRefused as exc:
        return 422, {"error": str(exc), "kind": "path_refused"}
    except ExecutorBaseMoved as exc:
        return 409, {"error": str(exc)[:300], "kind": "base_moved"}
    except FileExistsError:
        return 409, {"error": "the workspace path is not free", "kind": "in_the_way"}
    except ExecutorRepoError as exc:
        log.warning("agent-git %s of run %d failed: %s", name, run_id, exc)
        return 502, {"error": str(exc)[:300], "kind": "git"}
    except Exception as exc:  # noqa: BLE001 - the caller needs an answer; no path or text of it leaves
        log.exception("agent-git %s of run %d failed", name, run_id)
        return 500, {"error": f"agent-git error: {type(exc).__name__}", "kind": "internal"}


def served_projects() -> list[str]:
    """The bound projects whose deploy key and pinned host keys are usable now. Asked every few seconds,
    so a reason is logged when it appears or changes. A project of Codex has no key here: that is normal."""
    cfg = executor_profile_config()
    served = []
    for key, repo in sorted(cfg.repos.items()):
        try:
            if repo.project_ids:
                ssh_env(cfg.credentials_dir, repo)
                served.append(key)
                _NOT_SERVED.pop(key, None)
        except ExecutorRepoError as exc:
            if _NOT_SERVED.get(key) != str(exc):
                _NOT_SERVED[key] = str(exc)
                log.warning("agent-git cannot serve %s: %s", key, exc)
    return served


async def _check(value: dict[str, Any]) -> CheckReply:
    capability, project_id, key = (value.get(k) for k in ("capability", "project_id", "project_key"))
    if capability not in SUBSCRIPTION_CAPABILITIES or type(project_id) is not int or not isinstance(key, str):
        raise ValueError("invalid workspace check")
    if _keeps_key_from(capability, key):
        return 403, {"error": f"agent-git does not serve {key} to Codex"}
    if await project_key_in_flight(key, capability):
        return 409, {"error": f"project_workspace_busy: a run holds {key}"}
    return await check_workspace(capability, project_id, key, cfg=_git_config(capability))


def _claude_projects_ready(served: list[str]) -> bool:
    cfg = executor_profile_config()
    if cfg.claude_project == "*":
        required = {key for key, repo in cfg.repos.items() if repo.project_ids}
        return bool(required) and required.issubset(served)
    return cfg.claude_project in served


async def respond(method: str, path: str, body: bytes, *, for_workers: bool) -> bytes:
    """One request. The API's socket (`for_workers` False) gets health and the workspace check only."""
    name = path.removeprefix("/internal/v1/")
    value = json.loads(body) if body else {}
    if not isinstance(value, dict):
        raise ValueError("invalid body")
    if (method, name) == ("GET", "health"):
        served = served_projects()
        seen = time.monotonic() - _CLAUDE_SEEN["at"] < READY_FOR_S
        answer = {"projects": served, "claude_ready": seen and _claude_projects_ready(served)}
        if executor_profile_config().opencode_enabled:
            answer["opencode_ready"] = opencode_workspace_mounted(RUN_WORKSPACES / "opencode")
        return json_reply(200, answer)
    if (method, name) == ("POST", "workspace-check"):
        return json_reply(*await _check(value))
    if for_workers and (method, name) == ("POST", "ready"):
        key = value.get("project_key")
        if not key or key != executor_profile_config().claude_project or not _claude_projects_ready(served_projects()):
            return json_reply(503, {"error": "agent-git does not serve the Claude executor project"})
        if (problem := await database_role_problem()) is not None:
            return json_reply(503, {"error": f"agent-git: {problem}"})
        _CLAUDE_SEEN["at"] = time.monotonic()
        return json_reply(200, {"accepted": True})
    if (for_workers or executor_profile_config().opencode_enabled) and method == "POST" and name in _RUN_CALLS:
        run_id = value.get("run_id")
        if type(run_id) is not int or run_id <= 0:
            raise ValueError("invalid run_id")
        return json_reply(*await _answer_run_call(name, run_id, only_opencode=not for_workers))
    return json_reply(404, {"error": "not_found"})


async def serve_git(stop: asyncio.Event) -> None:
    """Both sockets until `stop`; then the calls in flight get STOP_WAIT_S to end."""
    servers = []
    try:
        for path, for_workers in ((GIT_WORKER_SOCKET, True), (GIT_API_SOCKET, False)):
            servers.append((path, await listen_private(path, partial(respond, for_workers=for_workers))))
        log.info("agent-git serves %s", served_projects())
        await stop.wait()
    finally:
        await stop_checks()
        for path, server in servers:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(close_private(server, path), STOP_WAIT_S)


async def main() -> None:  # pragma: no cover - process entry point
    configure_logging()
    if get_settings().AGENT_WORKER_ENABLED:
        raise RuntimeError("agent-git must not run in an agent worker container")
    await init_engine()
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    try:
        if (problem := await database_role_problem()) is not None:
            raise RuntimeError(f"agent-git refused to start: {problem}")
        await serve_git(stop)
    finally:
        await close_engine()


if __name__ == "__main__":  # pragma: no cover
    asyncio.run(main())
