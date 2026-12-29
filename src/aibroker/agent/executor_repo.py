"""Clone or update one project's repo inside its persistent workspace with a per-repo deploy key.

The private key is the file AGENT_EXECUTOR_CREDENTIALS_DIR/<credential name> (a write deploy key
of exactly that repository, owner decision 13.12) and reaches only the ONE git process through
GIT_SSH_COMMAND: never .git/config, a remote URL, the argv of the agent CLI, a log line or an
event. Host keys are pinned (AGENT_EXECUTOR_CREDENTIALS_DIR/known_hosts, StrictHostKeyChecking).

The git directory is NOT in the workspace: it is <workspace root>/.git-store/<project_key>.git, which
the agent's sandbox can neither read nor write (the workspace root is denied to it). Every worker git
call names it with --git-dir, so a `.git` the agent makes in its workspace is never opened. No git call
works in the live workspace either: a checkout is made beside the store and moved into place.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shlex
import signal
import stat
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aibroker.agent.executor_profile import RUN_WORKSPACE_DIR, ContinuedBranch, ExecutorRepo

log = logging.getLogger(__name__)

KNOWN_HOSTS = "known_hosts"
GIT_STORE_DIR = ".git-store"      # a project key cannot start with a dot, so no key collides with it
PROBE_TIMEOUT_S = 30.0
FSCK_EVERY_S = 600.0              # a store git found whole is not read through again for this long
_FOUND_WHOLE: dict[str, float] = {}
_CONFIG = (f"core.hooksPath={os.devnull}", "core.fsmonitor=false",
           # their defaults are under HOME, which the agent's sandbox may write
           f"core.excludesFile={os.devnull}", f"core.attributesFile={os.devnull}",
           # no background gc: every process must end with the git call that started it
           "gc.autoDetach=false", "maintenance.autoDetach=false")


class ExecutorRepoError(Exception):
    """The repo could not be synced; the message never carries a credential or git's output."""


class ExecutorBaseMoved(ExecutorRepoError):
    """The branch to continue is gone or not at the commit the caller named."""

    @classmethod
    def at(cls, branch: str, found: str | None, expected: str) -> ExecutorBaseMoved:
        where = f"is at {found}" if found else "is not on the remote"
        return cls(f"{branch} {where}, base_sha is {expected}")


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
    if workspace.parent.parent.name == RUN_WORKSPACE_DIR:
        return workspace.parent.parent.parent / GIT_STORE_DIR / f"{workspace.parent.name}.git"
    return workspace.parent / GIT_STORE_DIR / f"{workspace.name}.git"


def workspace_index_env(workspace: Path, store: Path) -> dict[str, str]:
    """Use a fresh private index in the trusted volume for a run workspace."""
    if workspace.parent.parent.name != RUN_WORKSPACE_DIR:
        return {}
    index = store.with_name(f"{workspace.name}.index")
    index.unlink(missing_ok=True)
    index.with_name(f"{index.name}.lock").unlink(missing_ok=True)
    return {"GIT_INDEX_FILE": str(index)}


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


def _empty_trash(trash: Path) -> None:
    """Delete what `_discard` set aside. Every directory is first moved up into `trash`, so neither a
    path longer than PATH_MAX nor a deep nesting can stop it. A failure costs disk space, never a run:
    the next call tries again."""
    try:
        todo = list(trash.iterdir())
        while todo:
            item = todo.pop()
            if item.is_symlink() or not item.is_dir():
                item.unlink()
                continue
            item.chmod(0o700)
            with os.scandir(item) as entries:
                children = [(e.name, e.is_dir(follow_symlinks=False)) for e in entries]
            for name, is_dir in children:
                child = item / name
                if not is_dir:
                    child.unlink()
                    continue
                child.chmod(0o700)       # moving a directory needs write access to it
                moved = trash / uuid.uuid4().hex
                child.rename(moved)
                todo.append(moved)
            item.rmdir()
    except OSError as exc:
        log.warning("cannot delete old workspace files in %s: %s", trash.name, exc.strerror)


def _trash_dir(store: Path) -> Path:
    return store.with_name(f"{store.name}.trash")


def empty_project_trash(workspace: Path) -> None:
    """Delete what an interrupted deletion left: files already replaced by a later sync or publish."""
    trash = _trash_dir(project_git_dir(workspace))
    if trash.is_dir():
        _empty_trash(trash)


def _discard(path: Path, store: Path) -> None:
    """Take a directory out of the way at once, whatever the agent left in it, then delete it."""
    if path.is_symlink():
        raise ExecutorRepoError("workspace path is a symlink")
    if not path.exists():
        return
    trash = _trash_dir(store)
    trash.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)
    path.rename(trash / uuid.uuid4().hex)
    _empty_trash(trash)


def _new_dir(path: Path, store: Path) -> None:
    _discard(path, store)
    path.mkdir(parents=True, mode=0o700)


def _replace_workspace(tree: Path, workspace: Path, store: Path) -> None:
    _discard(workspace, store)
    workspace.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tree.rename(workspace)


def _swap_store(fresh: Path, store: Path, refs_kept: bool) -> None:
    if store.exists() and not refs_kept:
        aside = store.with_name(f"{store.name}.damaged-{time.time_ns()}")
        store.rename(aside)
        log.error("unpublished branches could not be read from a damaged store, kept as %s", aside.name)
    _discard(store, store)
    fresh.replace(store)


def _drop_leftovers(store: Path) -> None:
    """Locks of a killed git, and the index. Nobody else uses the store (one worker process, one holder
    per project, every git reaped), so a lock found here is stale; the index is rebuilt by checkout."""
    for lock in list(store.rglob("*.lock")):
        lock.unlink(missing_ok=True)
    (store / "index").unlink(missing_ok=True)


async def _fetch(store: Path, repo: ExecutorRepo, env: dict[str, str], timeout_s: float) -> None:
    refspec = f"+refs/heads/{repo.branch}:refs/remotes/origin/{repo.branch}"
    await _git(["fetch", "--no-tags", "--", repo.url, refspec], store, env, timeout_s, store=store)


async def refuse_submodules(store: Path, commit: str, timeout_s: float) -> None:
    """A gitlink (mode 160000) makes git open whatever repository lies at that path, config and
    filters included, and the agent could have made that repository."""
    tree = await _git(["ls-tree", "-r", "-z", "--full-tree", commit], store, _git_env({}), timeout_s,
                      store=store)
    if any(entry.startswith("160000 ") for entry in tree.split("\0")):
        raise ExecutorRepoError("the branch contains a submodule, which agent-executor does not support")


async def _checkout(store: Path, workspace: Path, repo: ExecutorRepo, timeout_s: float,
                    commit: str | None = None) -> str:
    """Make the files of origin/<branch> (or of `commit`) beside the store and put them in the workspace's place
    -> the base commit id. A process of an earlier run keeps only the directory that was moved away."""
    env, ref = _git_env(workspace_index_env(workspace, store)), commit or f"refs/remotes/origin/{repo.branch}"
    await refuse_submodules(store, ref, timeout_s)
    tree = store.with_name(f"{workspace.name}.tree")
    await _in_thread(_new_dir, tree, store)
    await _git(["checkout", "--force", "--detach", ref], tree, env, timeout_s, store=store,
               work_tree=tree)
    head = await _git(["rev-parse", "HEAD"], store, env, timeout_s, store=store)
    await _in_thread(_replace_workspace, tree, workspace, store)
    return head


async def _stored_url(store: Path, timeout_s: float) -> str | None:
    """The remote the store was made for; None when it does not say."""
    try:
        return await _git(["config", "--get", "remote.origin.url"], store, _git_env({}), timeout_s,
                          store=store)
    except ExecutorRepoTimeout:
        raise
    except ExecutorRepoError:
        return None


async def _damaged(store: Path, repo: ExecutorRepo, timeout_s: float) -> bool:
    """Whether git itself finds the store broken. A network, key or disk problem leaves it intact."""
    try:
        await _git(["fsck", "--no-dangling", "--no-progress"], store, _git_env({}), timeout_s,
                   store=store)
    except ExecutorRepoTimeout:
        raise
    except ExecutorRepoError:
        log.warning("git store of %s is damaged: rebuilding it", repo.project_key)
        _FOUND_WHOLE.pop(str(store), None)
        return True
    _FOUND_WHOLE[str(store)] = time.monotonic()
    return False


async def _remote_answers(store: Path, repo: ExecutorRepo, env: dict[str, str],
                          timeout_s: float) -> bool:
    try:
        await _git(["ls-remote", "--", repo.url, f"refs/heads/{repo.branch}"], store.parent, env,
                   min(timeout_s, PROBE_TIMEOUT_S))
    except ExecutorRepoError:
        return False
    return True


async def _damaged_after_fetch(store: Path, repo: ExecutorRepo, env: dict[str, str],
                               timeout_s: float) -> bool:
    """Whether the store is the reason a fetch failed. fsck reads the whole store, so it runs only when
    the remote answers, and not again soon after it found the store whole."""
    if time.monotonic() - _FOUND_WHOLE.get(str(store), float("-inf")) < FSCK_EVERY_S:
        return False
    return await _remote_answers(store, repo, env, timeout_s) and await _damaged(store, repo, timeout_s)


async def _refresh_store(store: Path, repo: ExecutorRepo, env: dict[str, str],
                         timeout_s: float) -> bool:
    """Fetch into the existing store; False when there is none or it is proven damaged."""
    store.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not store.is_dir():
        return False
    await _in_thread(_drop_leftovers, store)
    url = await _stored_url(store, timeout_s)
    if url is None:
        return False
    if url != repo.url:
        raise ExecutorRepoError("workspace repo points at a different remote")
    try:
        await _fetch(store, repo, env, timeout_s)
    except ExecutorRepoTimeout:
        raise
    except ExecutorRepoError:
        if await _damaged_after_fetch(store, repo, env, timeout_s):
            return False
        raise
    return True


def _run_branches(store: Path) -> set[str]:
    """Names of the run branches as the files say: git itself leaves out a branch whose commit is gone."""
    heads = store / "refs" / "heads"
    names = {p.relative_to(heads).as_posix() for p in (heads / "office").rglob("*") if p.is_file()}
    packed = store / "packed-refs"
    if packed.is_file():
        for line in packed.read_text("utf-8", "replace").splitlines():
            ref = line.partition(" ")[2]
            if ref.startswith("refs/heads/office/"):
                names.add(ref.removeprefix("refs/heads/"))
    return names


async def _rebuild_store(store: Path, repo: ExecutorRepo, env: dict[str, str],
                         timeout_s: float) -> None:
    """Make the store beside the old one; it replaces it only when the fetch is complete. The run
    branches of the old one (a failed push leaves them only there) are copied over; when they cannot
    be read, the old store is kept under another name."""
    fresh = store.with_name(f"{store.name}.new")
    await _in_thread(_discard, fresh, store)
    await _git(["init", "--quiet", "--bare", "--template=", "--", str(fresh)], store.parent,
               _git_env({}), timeout_s)
    await _git(["config", "remote.origin.url", repo.url], fresh, _git_env({}), timeout_s,
               store=fresh)
    await _fetch(fresh, repo, env, timeout_s)
    refs_kept = True
    if store.is_dir():
        try:
            await _git(["fetch", "--no-tags", "--", str(store),
                        "+refs/heads/office/*:refs/heads/office/*"], fresh, _git_env({}), timeout_s,
                       store=fresh)
            refs_kept = _run_branches(store) <= _run_branches(fresh)
        except ExecutorRepoTimeout:
            raise
        except ExecutorRepoError:
            refs_kept = False
    await _in_thread(_swap_store, fresh, store, refs_kept)


def _run_note(workspace: Path) -> Path:
    """Names the run whose files are in the workspace; beside the store, out of the agent's reach."""
    store = project_git_dir(workspace)
    return store.with_name(f"{workspace.name}.run")


def note_workspace_run(workspace: Path, run_id: int, base_sha: str) -> None:
    note = _run_note(workspace)
    part = note.with_name(f"{note.name}.part")
    part.write_text(f"{run_id} {base_sha}", "utf-8")
    part.replace(note)


def drop_run_note(workspace: Path) -> None:
    _run_note(workspace).unlink(missing_ok=True)


def noted_base(workspace: Path, run_id: int) -> str | None:
    """The base commit in the note, when the note is about this run."""
    try:
        noted, _, base_sha = _run_note(workspace).read_text("utf-8").partition(" ")
    except OSError:
        return None
    return base_sha if noted == str(run_id) else None


def _unsaved_mark(workspace: Path) -> Path:
    """Exists while the workspace holds the edits of a finished run that are in no commit yet."""
    store = project_git_dir(workspace)
    return store.with_name(f"{workspace.name}.unsaved")


def mark_unsaved(workspace: Path, run_id: int) -> None:
    _unsaved_mark(workspace).write_text(str(run_id), "utf-8")


def drop_unsaved_mark(workspace: Path) -> None:
    _unsaved_mark(workspace).unlink(missing_ok=True)


def set_unsaved_aside(workspace: Path) -> None:
    """Move a marked workspace to `<key>.unsaved-<run id>` beside the mark, where nothing deletes it."""
    mark = _unsaved_mark(workspace)
    if not mark.exists():
        return
    if workspace.is_symlink():
        raise ExecutorRepoError("workspace path is a symlink")
    if workspace.exists():
        run_id = mark.read_text("utf-8") or time.time_ns()       # empty: the disk was full
        aside = mark.with_name(f"{mark.name}-{run_id}")
        workspace.chmod(0o700)
        workspace.rename(aside)
        log.error("the edits of a finished run were never committed, kept as %s", aside.name)
    mark.unlink()


def run_files_kept(workspace: Path, run_id: int, base_sha: str) -> bool:
    """Whether the workspace still holds the files this run left when it was parked."""
    return (noted_base(workspace, run_id) == base_sha
            and not workspace.is_symlink() and workspace.is_dir())


async def has_commit(store: Path, base_sha: str, timeout_s: float) -> bool:
    try:
        await _git(["cat-file", "-e", f"{base_sha}^{{commit}}"], store, _git_env({}), timeout_s, store=store)
    except ExecutorRepoError:
        return False
    return True


async def workspace_kept(workspace: Path, run_id: int, base_sha: str, timeout_s: float) -> bool:
    """`run_files_kept`, and the store still has the commit the run started from."""
    return run_files_kept(workspace, run_id, base_sha) and await has_commit(
        project_git_dir(workspace), base_sha, timeout_s)


async def _fetch_continued(store: Path, repo: ExecutorRepo, credentials_dir: str, timeout_s: float,
                           base: ContinuedBranch) -> None:
    """Bring the named commit into the store, only while the remote branch is exactly there."""
    found = await remote_head(repo, base.branch, credentials_dir, store.parent, timeout_s)
    if found != base.sha:
        raise ExecutorBaseMoved.at(base.branch, found, base.sha)
    await _git(["fetch", "--no-tags", "--", repo.url, f"refs/heads/{base.branch}"], store,
               _git_env(ssh_env(credentials_dir, repo)), timeout_s, store=store)


async def sync_project_repo(workspace: Path, repo: ExecutorRepo, credentials_dir: str,
                            timeout_s: float, base: ContinuedBranch | None = None) -> SyncedRepo:
    """Fetch into the project's store, then replace the workspace with the files of origin/<branch>:
    the run starts from the remote branch, never from leftovers. With `base` it starts from that commit
    of an earlier run's branch instead (ExecutorBaseMoved when the branch is elsewhere).

    Only a store that git finds damaged is rebuilt, once. A timeout or a network error is not
    retried and changes nothing."""
    env = _git_env(ssh_env(credentials_dir, repo))
    store = project_git_dir(workspace)
    fresh = not await _refresh_store(store, repo, env, timeout_s)
    if fresh:
        await _rebuild_store(store, repo, env, timeout_s)

    async def place() -> str:
        if base is not None:
            await _fetch_continued(store, repo, credentials_dir, timeout_s, base)
        return await _checkout(store, workspace, repo, timeout_s, base.sha if base else None)

    try:
        head = await place()
    except (ExecutorRepoTimeout, ExecutorBaseMoved):
        raise
    except ExecutorRepoError:
        if fresh or not await _damaged(store, repo, timeout_s):
            raise
        await _rebuild_store(store, repo, env, timeout_s)
        fresh = True
        head = await place()
    return SyncedRepo(head_sha=head, branch=base.branch if base else repo.branch, fresh_clone=fresh)


async def remote_head(repo: ExecutorRepo, branch: str, credentials_dir: str, cwd: Path,
                      timeout_s: float) -> str | None:
    """The commit the remote has for exactly this branch now; None when it has no such branch."""
    ref = f"refs/heads/{branch}"
    listed = await _git(["ls-remote", "--", repo.url, ref], cwd,
                        _git_env(ssh_env(credentials_dir, repo)), timeout_s)
    # ls-remote matches by suffix, so take the line that names exactly this ref
    return next((sha for sha, _, name in (line.partition("\t") for line in listed.splitlines())
                 if name == ref), None)


async def read_project_heads(workspace: Path, repo: ExecutorRepo, credentials_dir: str,
                             timeout_s: float) -> tuple[str, str]:
    """(local, remote) head of the repo's branch: what a run would start from after a fresh fetch, and
    what the remote itself answers. Works in the store only; the workspace is not opened."""
    env = _git_env(ssh_env(credentials_dir, repo))
    store = project_git_dir(workspace)
    if not await _refresh_store(store, repo, env, timeout_s):
        await _rebuild_store(store, repo, env, timeout_s)
    ref = f"refs/remotes/origin/{repo.branch}"
    await refuse_submodules(store, ref, timeout_s)       # a run would be refused as well
    local = await _git(["rev-parse", "--verify", ref], store, _git_env({}), timeout_s, store=store)
    remote = await remote_head(repo, repo.branch, credentials_dir, store.parent, timeout_s)
    if remote is None:
        raise ExecutorRepoError("the remote does not list the configured branch")
    return local, remote
