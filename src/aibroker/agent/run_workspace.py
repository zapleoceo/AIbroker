"""Which workspace a run gets: ephemeral run-<id> (default, removed after) or, for the
agent-executor profile, the project's persistent directory with its repo synced (kept after)."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from typing import Any

from sqlalchemy import select

from aibroker.agent import events as ev
from aibroker.agent.executor_disk import free_space_problem
from aibroker.agent.executor_merge import (
    GUIDANCE,
    ExecutorMergeConflict,
    ExecutorMergeUnresolved,
    deliver_conflict,
    prepare_merge,
    read_merge,
)
from aibroker.agent.executor_profile import (
    ContinuedBranch,
    ExecutorProfileConfig,
    ExecutorRepo,
    continued_branch,
    executor_profile_config,
    parallel_runs,
    project_workspace_path,
    uses_agent_git,
)
from aibroker.agent.executor_prune import prune_project_store
from aibroker.agent.executor_publish import (
    CONFIRM_TIMEOUT_S,
    ExecutorPathRefused,
    ExecutorPublishUnconfirmed,
    PublishedBranch,
    publish_project_changes,
)
from aibroker.agent.executor_repo import (
    ExecutorBaseMoved,
    ExecutorRepoError,
    SyncedRepo,
    _discard,
    _in_thread,
    drop_run_note,
    drop_unsaved_mark,
    empty_project_trash,
    mark_unsaved,
    note_workspace_run,
    project_git_dir,
    remote_head,
    run_files_kept,
    set_unsaved_aside,
    sync_project_repo,
    workspace_kept,
)
from aibroker.agent.git_client import (
    WorkspaceInTheWay,
    base_kept,
    merge_conflicts,
    publish_run,
    sync_run,
)
from aibroker.agent.redact import redact
from aibroker.agent.workspace import cleanup_workspace, create_workspace
from aibroker.db import get_session
from aibroker.db.models import AgentRunRow

log = logging.getLogger(__name__)

# Directory name (<project_key> or <project_key>.<slot>) -> the run of this worker process that holds it.
_BUSY: dict[str, int] = {}
# Held while a git store is fetched or replaced: a workspace check and a run's sync take turns.
_STORE_LOCKS: dict[str, asyncio.Lock] = {}


def workspace_in_use(name: str) -> bool:
    """A run in this worker process holds the directory (from before its sync until after its publish)."""
    return name in _BUSY


def holds_workspace(run_id: int) -> bool:
    return run_id in _BUSY.values()


def runs_of(project_key: str) -> int:
    """How many runs of this worker process hold a directory of the project."""
    return sum(name.partition(".")[0] == project_key for name in _BUSY)


def store_lock(name: str) -> asyncio.Lock:
    return _STORE_LOCKS.setdefault(name, asyncio.Lock())


async def free_slot(capability: str, project_key: str, run_id: int | None = None,
                    cfg: ExecutorProfileConfig | None = None) -> int:
    """The number of the project directory for a run. A run that started before gets its own again: its files
    may be in it. Another one gets the lowest that no run holds here and no unfinished run left its files in
    (parked for quota). The caller must open it without awaiting anything in between."""
    if not parallel_runs(capability):
        return 1
    cfg = cfg or executor_profile_config()
    async with get_session() as s:
        used = {path: owner for owner, path in (await s.execute(
            select(AgentRunRow.run_id, AgentRunRow.workspace).where(
                AgentRunRow.executor_project_key == project_key, AgentRunRow.capability == capability,
                AgentRunRow.outcome.is_(None), AgentRunRow.workspace.is_not(None)))).all()}
    def path(slot: int) -> Path:
        return project_workspace_path(cfg.workspace_root, project_key, slot)

    own = next((p for p, owner in used.items() if owner == run_id), None)
    if own is not None:
        slot = int(own.rpartition(".")[2]) if Path(own).name != project_key else 1
        if str(path(slot)) == own:       # not so after a change of the workspace root
            return slot
    return next(n for n in count(1) if path(n).name not in _BUSY and str(path(n)) not in used)


@dataclass
class RunWorkspace:
    path: str
    project_key: str | None = None
    held: bool = False
    run_id: int = 0
    via_agent_git: bool = False

    @property
    def ephemeral(self) -> bool:
        return self.project_key is None

    @property
    def name(self) -> str:
        return Path(self.path).name


def open_run_workspace(root: str, run_id: int, project_key: str | None,
                       cfg: ExecutorProfileConfig | None = None, slot: int = 1) -> RunWorkspace:
    """Never raises for a busy project: `prepare_run_workspace` turns that into run.failed.
    `project_key` is agent_runs.executor_project_key (None = an ephemeral run). The stored request also
    names it, but the workers' database role may rewrite requests and cannot write that column."""
    if project_key is None:
        return RunWorkspace(path=create_workspace(root, run_id))
    cfg = cfg or executor_profile_config()
    key = project_key
    path = project_workspace_path(cfg.workspace_root, key, slot)
    held = path.name not in _BUSY
    if held:
        _BUSY[path.name] = run_id
    return RunWorkspace(path=str(path), project_key=key, held=held, run_id=run_id)


async def _sync_for_run(ws: RunWorkspace, repo: ExecutorRepo,
                        cfg: ExecutorProfileConfig,
                        base: ContinuedBranch | None) -> SyncedRepo | ev.RunFailed:
    """The project's store lock is held. Room is checked after the trash is gone and before anything
    is fetched; published leftovers go after the sync, when the remote is known to answer."""
    path = Path(ws.path)
    await asyncio.to_thread(empty_project_trash, path)
    problem = free_space_problem(Path(cfg.workspace_root), cfg.min_free_mb)
    if problem is not None:
        return ev.RunFailed(error_class="workspace_disk_full", message=problem)
    drop_run_note(path)
    synced = await sync_project_repo(path, repo, cfg.credentials_dir, cfg.git_timeout_s, base)
    if base is not None:
        await prepare_merge(path, repo, cfg.git_timeout_s, ws.run_id, synced.head_sha)
    note_workspace_run(path, ws.run_id, synced.head_sha)
    await prune_project_store(path, repo, cfg.credentials_dir, cfg.git_timeout_s)
    return synced


async def _sync_through_agent_git(ws: RunWorkspace, cfg: ExecutorProfileConfig,
                                  base: ContinuedBranch | None) -> SyncedRepo | ev.RunFailed:
    """This container has no store and no key. It clears its own workspace (agent-git deletes nothing on
    a volume an agent can write), and agent-git puts the new checkout there."""
    path = Path(ws.path)
    beside = project_git_dir(path)           # no store here: the run note, the trash and unsaved edits
    await asyncio.to_thread(empty_project_trash, path)
    problem = free_space_problem(Path(cfg.workspace_root), cfg.min_free_mb)
    if problem is not None:
        return ev.RunFailed(error_class="workspace_disk_full", message=problem)
    beside.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    drop_run_note(path)
    await _in_thread(set_unsaved_aside, path)
    await _in_thread(_discard, path, beside)
    try:
        synced = await sync_run(ws.run_id)
    except WorkspaceInTheWay:          # the sync of a run that was stopped ended just now
        await _in_thread(_discard, path, beside)
        synced = await sync_run(ws.run_id)
    if base is not None and (synced.branch, synced.head_sha) != (base.branch, base.sha):
        raise ExecutorRepoError("agent-git did not start from base_branch")     # an older one, during a deploy
    note_workspace_run(path, ws.run_id, synced.head_sha)
    return synced


async def _still_there(ws: RunWorkspace, base_sha: str, cfg: ExecutorProfileConfig) -> bool:
    if ws.via_agent_git:
        return run_files_kept(Path(ws.path), ws.run_id, base_sha) and await base_kept(ws.run_id)
    return await workspace_kept(Path(ws.path), ws.run_id, base_sha, cfg.git_timeout_s)


async def prepare_run_workspace(ws: RunWorkspace, cfg: ExecutorProfileConfig | None = None, *,
                                project_id: int | None = None, capability: str,
                                kept: ev.WorkspaceReady | None = None,
                                request: Mapping[str, Any] | None = None,
                                ) -> ev.WorkspaceReady | ev.RunFailed | None:
    """None for an ephemeral run; else the repo sync outcome as an event to record. `kept` is the
    workspace.ready of an earlier attempt of this run (it was parked for quota): then its files are
    used as they are, or the run fails. A new sync would drop its edits and publish only later ones."""
    if ws.ephemeral:
        return None
    if not ws.held:
        return ev.RunFailed(error_class="workspace_busy",
                            message="another run holds this project's workspace")
    cfg = cfg or executor_profile_config()
    if not cfg.allows(capability):     # a row written around the submit check, or the setting is off again
        return ev.RunFailed(error_class="workspace_not_allowed",
                            message=f"agent-executor is not enabled for {capability}")
    if ws.project_key not in cfg.repos:
        return ev.RunFailed(error_class="workspace_unconfigured",
                            message="project_key is no longer a configured executor project")
    # the project↔repo binding is read again at worker start: removing it revokes queued runs
    repo = cfg.repo_for(project_id, ws.project_key) if project_id is not None else None
    if repo is None:
        return ev.RunFailed(error_class="workspace_not_allowed",
                            message="this project is not bound to the project_key")
    if not cfg.serves(capability, repo.project_key):
        return ev.RunFailed(error_class="workspace_not_allowed",
                            message=f"project_key {repo.project_key} is not served by {capability}")
    try:
        base = continued_branch(request or {}, repo)
    except ValueError as exc:
        return ev.RunFailed(error_class="workspace_not_allowed", message=str(exc))
    ws.via_agent_git = uses_agent_git(capability)
    try:
        async with store_lock(ws.name):       # a running workspace check ends first
            if kept is not None:
                if await _still_there(ws, kept.head_sha, cfg):
                    return kept
                return ev.RunFailed(error_class="workspace_lost", message=(
                    "the files this run made before the usage limit are gone; submit it again"))
            synced = await (_sync_through_agent_git(ws, cfg, base) if ws.via_agent_git
                            else _sync_for_run(ws, repo, cfg, base))
            if isinstance(synced, ev.RunFailed):
                return synced
    except ExecutorBaseMoved as exc:
        return ev.RunFailed(error_class="workspace_base_moved", message=str(exc)[:300])
    except ExecutorRepoError as exc:
        log.warning("executor workspace sync failed for %s: %s", ws.project_key, exc)
        return ev.RunFailed(error_class="workspace_sync_failed", message=str(exc)[:300])
    except (OSError, RecursionError) as exc:   # e.g. a volume the worker user cannot write; no path in the event
        log.exception("executor workspace of %s is not usable", ws.project_key)
        reason = getattr(exc, "strerror", None) or type(exc).__name__
        return ev.RunFailed(error_class="workspace_sync_failed",
                            message=f"workspace filesystem error: {reason}")
    return ev.WorkspaceReady(project_key=repo.project_key, repo=repo.slug, head_sha=synced.head_sha,
                             branch=synced.branch, fresh_clone=synced.fresh_clone)


async def workspace_merge_guidance(ws: RunWorkspace) -> str:
    if ws.ephemeral:
        return ""
    if ws.via_agent_git:
        conflicts = await merge_conflicts(ws.run_id)
    else:
        state = read_merge(Path(ws.path), ws.run_id)
        conflicts = list(state.conflicts) if state else []
    return GUIDANCE + (f"Merge conflict paths (including non-text conflicts): {conflicts!r}\n"
                       if conflicts else "")


def note_finished_run(ws: RunWorkspace) -> None:
    """The CLI stopped with edits: until agent-git has the commit, the next run must not delete these files."""
    if not (ws.held and ws.via_agent_git):
        return
    try:
        mark_unsaved(Path(ws.path), ws.run_id)
    except OSError:                # the commit may still work, so the run goes on
        log.exception("cannot mark the finished edits of run %d", ws.run_id)


async def publish_run_workspace(ws: RunWorkspace, ready: ev.WorkspaceReady, run_id: int,
                                request: Mapping[str, Any], cfg: ExecutorProfileConfig | None = None, *,
                                project_id: int | None = None,
                                before_push: Callable[[PublishedBranch], Awaitable[None]] | None = None,
                                ) -> ev.WorkspacePublished | None:
    """After a completed or wall-timed-out executor run: push its edits as a new branch, or to the branch it continues
    (`base_branch` of the stored `request`). None for ephemeral runs.
    What `before_push` raises is not a publish failure and reaches the caller."""
    if ws.ephemeral or not ws.held:
        return None
    cfg = cfg or executor_profile_config()
    repo = cfg.repo_for(project_id, ws.project_key) if project_id is not None else None
    if repo is None:
        return ev.WorkspacePublished(project_key=ready.project_key, base_sha=ready.head_sha,
                                     error_class="workspace_not_allowed")
    try:
        base = continued_branch(request, repo)
    except ValueError:
        return ev.WorkspacePublished(project_key=ready.project_key, base_sha=ready.head_sha,
                                     error_class="workspace_not_allowed")
    try:
        if ws.via_agent_git:
            if before_push is None:        # agent-git pushes only what an event announced
                raise ExecutorRepoError("a push through agent-git must be announced")

            async def committed(made: PublishedBranch) -> None:
                drop_unsaved_mark(Path(ws.path))
                await before_push(made)

            pushed = await publish_run(run_id, committed)
            if pushed is None:
                drop_unsaved_mark(Path(ws.path))
        else:
            pushed = await publish_project_changes(Path(ws.path), repo, cfg.credentials_dir,
                                                   cfg.git_timeout_s, run_id=run_id,
                                                   base_sha=ready.head_sha,
                                                   message=request.get("publish_message"),
                                                   before_push=before_push, base=base)
    except ExecutorMergeConflict as exc:
        if not ws.via_agent_git and not isinstance(exc, ExecutorMergeUnresolved):
            await deliver_conflict(Path(ws.path), repo, cfg.git_timeout_s, run_id,
                                   limit_bytes=cfg.max_workspace_mb * 1024**2)
        return ev.WorkspacePublished(project_key=ready.project_key, base_sha=ready.head_sha,
                                     error_class="workspace_merge_conflict", message=str(exc)[:300])
    except ExecutorPublishUnconfirmed as exc:
        log.warning("executor publish of %s has an unknown result", ws.project_key)
        return ev.WorkspacePublished(project_key=ready.project_key, base_sha=ready.head_sha,
                                     branch=exc.made.branch, head_sha=exc.made.head_sha,
                                     files=exc.made.files, error_class="workspace_publish_unconfirmed")
    except ExecutorPathRefused as exc:
        log.warning("executor publish refused for %s: %s", ws.project_key, exc)
        return ev.WorkspacePublished(project_key=ready.project_key, base_sha=ready.head_sha,
                                     error_class="workspace_path_refused",
                                     message=redact(str(exc))[:300])
    except ExecutorBaseMoved as exc:       # the commit stays in the store
        log.warning("executor publish refused for %s: %s", ws.project_key, exc)
        return ev.WorkspacePublished(project_key=ready.project_key, base_sha=ready.head_sha,
                                     error_class="workspace_base_moved", message=str(exc)[:300])
    except (ExecutorRepoError, OSError, RecursionError) as exc:
        log.warning("executor publish failed for %s: %s", ws.project_key, exc)
        return ev.WorkspacePublished(project_key=ready.project_key, base_sha=ready.head_sha,
                                     error_class="workspace_publish_failed")
    if pushed is None:
        return ev.WorkspacePublished(project_key=ready.project_key, base_sha=ready.head_sha)
    return ev.WorkspacePublished(project_key=ready.project_key, base_sha=ready.head_sha,
                                 branch=pushed.branch, head_sha=pushed.head_sha, files=pushed.files,
                                 lint=pushed.lint)


async def confirm_lost_publish(publishing: Mapping[str, Any], project_id: int) -> ev.WorkspacePublished:
    """The result of a push whose worker stopped before it wrote one (`publishing` is the payload of its
    workspace.publishing event), read from the remote."""
    cfg = executor_profile_config()
    key, branch, head = (str(publishing[k]) for k in ("project_key", "branch", "head_sha"))
    base = str(publishing["base_sha"])
    repo = cfg.repo_for(project_id, key)
    try:
        if repo is None:
            raise ExecutorRepoError("the project is no longer bound")
        store = project_git_dir(project_workspace_path(cfg.workspace_root, key))
        found = await remote_head(repo, branch, cfg.credentials_dir, store.parent,
                                  min(cfg.git_timeout_s, CONFIRM_TIMEOUT_S))
    except (ExecutorRepoError, OSError) as exc:
        log.warning("cannot confirm %s: %s", branch, exc if isinstance(exc, ExecutorRepoError)
                    else type(exc).__name__)
        return ev.WorkspacePublished(project_key=key, base_sha=base, branch=branch, head_sha=head,
                                     files=int(publishing["files"]),
                                     error_class="workspace_publish_unconfirmed")
    if found != head:
        return ev.WorkspacePublished(project_key=key, base_sha=base,
                                     error_class="workspace_publish_failed")
    return ev.WorkspacePublished(project_key=key, base_sha=base, branch=branch, head_sha=head,
                                 files=int(publishing["files"]))


def close_run_workspace(ws: RunWorkspace) -> None:
    """Ephemeral: removed. Executor: kept for the next run of the project, lock released."""
    if ws.ephemeral:
        cleanup_workspace(ws.path)
    elif ws.held:
        _BUSY.pop(ws.name, None)
        ws.held = False
