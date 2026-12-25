"""Free disk held by the git stores of the agent-executor profile, without losing work.

A failed push leaves its run branch only in the store, and a store whose branches could not be read is
set aside whole. Both go only when the remote answers now that it has the same commits; what cannot be
proven published stays and is named in the log."""
from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path

from aibroker.agent.executor_profile import ExecutorRepo
from aibroker.agent.executor_repo import (
    ExecutorRepoError,
    _discard,
    _git,
    _git_env,
    _in_thread,
    project_git_dir,
    ssh_env,
)

log = logging.getLogger(__name__)

PRUNE_TIMEOUT_S = 30.0
_RUN_REFS = "refs/heads/office/"
_SHA = re.compile(r"[0-9a-f]{40,64}")
_PACKED = re.compile(r"([0-9a-f]{40,64}) (refs/\S+)")


def run_refs_in_files(store: Path) -> dict[str, str] | None:
    """The run branches of a store git may not be able to open, read from its files. None when the
    files do not say for certain, and also when they name none: the damage may have taken the refs."""
    heads, packed = store / "refs" / "heads", store / "packed-refs"
    if not heads.is_dir():
        return None
    found: dict[str, str] = {}
    try:
        if packed.exists():
            lines = packed.read_text("utf-8").splitlines()
            if not lines:
                return None              # emptied by the damage: it may have named branches
            for line in lines:
                if line.startswith(("#", "^")):
                    continue
                entry = _PACKED.fullmatch(line)
                if entry is None:
                    return None
                if entry[2].startswith(_RUN_REFS):
                    found[entry[2]] = entry[1]
        for path in heads.rglob("*"):
            ref = f"refs/heads/{path.relative_to(heads).as_posix()}"
            if path.is_dir() or not ref.startswith(_RUN_REFS):
                continue
            sha = path.read_text("utf-8").strip()
            if not _SHA.fullmatch(sha):
                return None
            found[ref] = sha
    except (OSError, UnicodeError):
        return None
    return found or None


def _pairs(text: str) -> dict[str, str]:
    """`<sha> <ref>` or `<sha>\\t<ref>` lines -> commit by ref."""
    split = (line.split(None, 1) for line in text.splitlines())
    return {parts[1]: parts[0] for parts in split if len(parts) == 2}


async def _prune(store: Path, repo: ExecutorRepo, credentials_dir: str, timeout_s: float) -> None:
    async def git(*args: str) -> str:
        return await _git(list(args), store, _git_env({}), timeout_s, store=store)

    aside = await asyncio.to_thread(lambda: sorted(store.parent.glob(f"{store.name}.damaged-*")))
    listing = "--format=%(objectname) %(refname)"
    local = _pairs(await git("for-each-ref", listing, _RUN_REFS))
    if not local and not aside:
        return
    remote = _pairs(await _git(["ls-remote", "--", repo.url, f"{_RUN_REFS}*"], store.parent,
                               _git_env(ssh_env(credentials_dir, repo)), timeout_s))
    merged = _pairs(await git("for-each-ref", listing, f"--merged=refs/remotes/origin/{repo.branch}",
                              _RUN_REFS))
    for ref, sha in local.items():
        # under any name: a run may have pushed its commit to the branch of an earlier run
        if sha in remote.values() or ref in merged:
            await git("update-ref", "-d", ref, sha)
        else:
            log.warning("%s is only in the git store: its push failed, it is kept", ref)
    for path in aside:
        refs = await asyncio.to_thread(run_refs_in_files, path)
        if refs is not None and all(sha in remote.values() for sha in refs.values()):
            await _in_thread(_discard, path, store)
            log.info("deleted damaged store %s: the remote has all its run branches", path.name)
        else:
            log.error("damaged store %s may hold unpublished work: it is kept, an operator must "
                      "look at it", path.name)


async def prune_project_store(workspace: Path, repo: ExecutorRepo, credentials_dir: str,
                              timeout_s: float) -> None:
    """Delete the run branches and the damaged stores the remote already has. A failure keeps
    everything and never fails the run. Call it with the project's store lock held."""
    store = project_git_dir(workspace)
    try:
        await _prune(store, repo, credentials_dir, min(timeout_s, PRUNE_TIMEOUT_S))
    except (ExecutorRepoError, OSError) as exc:
        log.warning("could not prune the git store of %s: %s", repo.project_key,
                    exc if isinstance(exc, ExecutorRepoError) else type(exc).__name__)
