"""Publish an agent-executor run's workspace edits as a new branch on the project's remote.

The run starts from origin/<branch> (executor_repo.sync_project_repo). When the CLI finishes with
edits, the final state of the workspace becomes ONE commit on top of that base, pushed as
`office/<project_key>/run-<run_id>` with the same per-repo deploy key. A run that continues the branch
of an earlier one (`ContinuedBranch`) starts from its commit and pushes to that branch instead. Commits the agent made in a
repo of its own do not matter: their files are in the workspace, and the diff is taken against the
base in the trusted store. The default branch is never pushed and no branch is force-pushed: review
and merge stay with the caller (Office opens the pull request).

Changes of what CI of the branch executes (.github/workflows, actions, scripts) are not committed in
place: they go into the same commit as one inert text patch, `office-proposed/run-<run_id>.patch`, which
the reviewer reads and applies (`held_change`).

git never reads the live workspace, because a process of the run may have outlived the CLI and could
add a repository (whose filters git would run with the worker's rights) after any check. The worker
hard-links the files into a directory the agent cannot reach, refuses nested repositories while doing
so, and git works on that copy.
"""
from __future__ import annotations

import logging
import os
import re
import stat
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from pathlib import Path

from aibroker.agent.attachments import INPUT_DIR
from aibroker.agent.codex_cli import AGENT_HOME_DIR
from aibroker.agent.executor_lint import fix_imports
from aibroker.agent.executor_profile import ContinuedBranch, ExecutorRepo
from aibroker.agent.executor_repo import (
    ExecutorBaseMoved,
    ExecutorRepoError,
    _discard,
    _git,
    _git_env,
    _in_thread,
    _new_dir,
    project_git_dir,
    refuse_submodules,
    remote_head,
    ssh_env,
)
from aibroker.agent.images import OUT_DIR
from aibroker.agent.redact import redact
from aibroker.agent.secret_scan import secret_content

log = logging.getLogger(__name__)

AUTHOR_NAME = "Vera Office executor"
AUTHOR_EMAIL = "office-executor@users.noreply.github.com"
MESSAGE_CHARS = 200
# A workflow of a pushed branch runs with the repository's own secrets before any review, and these are
# what the workflows execute: proposed in a patch, never committed in place.
HELD_UNDER_GITHUB = frozenset({"workflows", "actions", "scripts", "dependabot.yml", "dependabot.yaml"})
PROPOSED_DIR = "office-proposed"  # only the broker writes here
MAX_HELD = 500                    # paths in one patch: they are git arguments
MAX_PATCH_BYTES = 5 * 1024 * 1024
# Read by an agent CLI, an editor, a shell or a git hook on the machine of whoever checks the branch out,
# before anybody reviewed it: refused in every directory.
REFUSED_DIRS = frozenset({
    ".agents", ".claude", ".clinerules", ".codex", ".continue", ".cursor", ".devcontainer", ".gemini",
    ".githooks", ".husky", ".idea", ".kiro", ".mise", ".opencode", ".roo", ".vscode", ".windsurf", ".yarn",
    ".zed"})
REFUSED_FILES = re.compile(
    r"\.devcontainer\.json|\.envrc|\.mcp\.json|\.npmrc|\.yarnrc(\.yml)?|\.tool-versions"
    r"|\.pre-commit-config\.ya?ml|\.?lefthook(-local)?\.(ya?ml|toml|jsonc?)|\.?mise(\..+)?\.toml"
    r"|.*\.code-workspace|\.cursorrules|\.windsurfrules|[._]exrc|[._]vimrc|\.nvimrc|\.nvim\.lua"
    r"|opencode\.jsonc?|\.aider\.conf\.ya?ml|\.pnpmfile\.[cm]?js|bunfig\.toml", re.DOTALL)
REFUSED_MISE = re.compile(r"(^|/)(\.config/mise(/|$)|mise/(config[^/]*\.toml$|conf\.d(/|$)))")
_SHORT_NAME = re.compile(r"~[0-9]")      # CLAUDE~1: how Windows also names .claude
PATH_CHARS = 160                         # of a path in a refusal
MAX_DEPTH = 100                  # directories inside each other; bounds the recursion and the open files
CONFIRM_TIMEOUT_S = 30.0         # asking the remote what became of a push


class ExecutorPathRefused(ExecutorRepoError):
    """The run changed something an executor may not publish; nothing was pushed."""


@dataclass(frozen=True)
class PublishedBranch:
    branch: str
    head_sha: str
    files: int
    lint: str | None = None      # why the imports were not fixed (executor_lint.py)


class ExecutorPublishUnconfirmed(ExecutorRepoError):
    """The push did not report success and the remote could not be asked: the branch may exist."""

    def __init__(self, made: PublishedBranch) -> None:
        super().__init__("the push result is unknown")
        self.made = made


def run_branch(project_key: str, run_id: int) -> str:
    return f"office/{project_key}/run-{run_id}"


def _plain(name: str) -> str:
    """One path component as Windows or macOS may open it: any letter case, without invisible characters,
    an NTFS stream name (`:...`) and trailing dots or spaces."""
    seen = "".join(c for c in name if unicodedata.category(c) != "Cf")
    return seen.partition(":")[0].rstrip(". ").casefold()


def _shown(path: str) -> str:
    """The path for a refusal: no secret, bounded, and repr makes invisible characters visible."""
    return repr(redact(path)[:PATH_CHARS])


def _parts(path: str) -> list[str]:
    return [_plain(part) for part in re.split(r"[/\\]", path)]


def held_change(path: str) -> bool:
    """Whether a change of this path is published only inside the patch."""
    parts = _parts(path)
    if parts[-1] == "codeowners" and parts[:-1] in ([], [".github"], ["docs"]):
        return True              # decides who must review, so it is reviewed before it is in the branch
    return parts[0] == ".github" and (len(parts) == 1 or parts[1] in HELD_UNDER_GITHUB)


def refused_change(path: str) -> str | None:
    """Why an executor may not publish a change of this repo path; None when it may."""
    parts = _parts(path)
    if any(_SHORT_NAME.search(part) for part in parts):
        return f"the run changed a path that Windows can take for another file (a short name): {_shown(path)}"
    if parts[0] == PROPOSED_DIR:
        return f"the run changed files under {PROPOSED_DIR}/, which only the broker writes: {_shown(path)}"
    if (REFUSED_DIRS.intersection(parts) or REFUSED_FILES.fullmatch(parts[-1])
            or REFUSED_MISE.search("/".join(parts))):
        return f"the run changed a file that runs on a developer's machine: {_shown(path)}"
    return None


def link_leaves_project(target: str, depth: int) -> bool:
    """Whether a link `depth` directories below the root may lead out of the project. `..` counts only at
    the start: after a name it could follow another link, so such a target is refused as well. Read as
    Windows would too: a backslash separates, `C:` is a drive."""
    target = target.replace("\\", "/")
    parts = [p for p in target.split("/") if p not in ("", ".")]
    up = next((i for i, part in enumerate(parts) if part != ".."), len(parts))
    return (target.startswith("/") or re.match(r"[A-Za-z]:", target) is not None
            or up > depth or ".." in parts[up:])


def commit_message(message: object, run_id: int) -> str:
    text = " ".join(str(message or "").split())[:MESSAGE_CHARS]
    return text or f"office: agent-executor run {run_id}"


def _link_files(source: int, target: Path, skipped: list[str], outside: list[str],
                above: tuple[str, ...] = ()) -> None:
    """Hard-link every file below the open directory `source` into `target`. Directories are opened by
    descriptor and links are never followed, so a swap during the walk cannot lead outside. Anything
    that cannot be listed is refused: git would still have looked inside it. `outside` collects the
    links that may lead out of the project, read from the copy, which is what git will commit."""
    depth = len(above)
    for name in os.listdir(source):
        if depth == 0 and (name == ".git" or name in skipped):
            continue             # git never looks at a top-level .git when --git-dir names another
        if _plain(name) in (".git", "git~1"):
            raise ExecutorPathRefused("the workspace holds a nested git repository")
        mode = os.stat(name, dir_fd=source, follow_symlinks=False).st_mode
        if stat.S_ISREG(mode) or stat.S_ISLNK(mode):
            os.link(name, target / name, src_dir_fd=source, follow_symlinks=False)
            linked = target / name
            if linked.is_symlink() and link_leaves_project(os.readlink(linked), depth):
                outside.append("/".join((*above, name)))
        elif stat.S_ISDIR(mode):       # sockets and pipes are left out, as git does
            if depth >= MAX_DEPTH:
                raise ExecutorPathRefused("the workspace directories are nested too deeply")
            (target / name).mkdir(mode=0o700)
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=source)
            try:
                _link_files(child, target / name, skipped, outside, (*above, name))
            finally:
                os.close(child)


def _copy_workspace(workspace: Path, copy: Path, store: Path, skipped: list[str],
                    outside: list[str]) -> None:
    _new_dir(copy, store)
    try:
        source = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            _link_files(source, copy, skipped, outside)
        finally:
            os.close(source)
    except PermissionError as exc:
        raise ExecutorPathRefused("the workspace has a directory that cannot be read") from exc


def _refused_link(outside: list[str], paths: list[str]) -> str | None:
    """A link among the changed `paths` that may lead out of the project. One the base already has is not
    this run's doing. Both sides as `_git` decodes and strips its output."""
    changed = {path.strip() for path in paths}
    for link in outside:
        path = os.fsencode(link).decode("utf-8", "replace").strip()
        if path in changed:
            return f"the run made a link that leads out of the project: {_shown(path)}"
    return None


async def commit_run_changes(workspace: Path, repo: ExecutorRepo, timeout_s: float, *, run_id: int,
                             base_sha: str, message: object = None,
                             leave_out: tuple[str, ...] = (),
                             base: ContinuedBranch | None = None,
                             lint: bool = False) -> PublishedBranch | None:
    """The workspace as one commit on `base_sha`, on the run's branch in the store only. None when
    nothing changed. `leave_out`: exclude pathspecs whose paths stay as they are in the base. With
    `base` the result names that branch as the one to push to; the store still uses the run's own.
    `lint`: fix the imports of the changed Python files first; it writes to the files of `workspace`, so
    only for a private copy."""
    from aibroker.agent.executor_merge import ExecutorMergeUnresolved, read_merge

    state = read_merge(workspace, run_id)
    comparison = state.snapshot if state else base_sha
    parents = state.parents if state else (base_sha,)
    branch = run_branch(repo.project_key, run_id)
    if branch == repo.branch:
        raise ExecutorRepoError("run branch equals the default branch")
    store = project_git_dir(workspace)
    await refuse_submodules(store, base_sha, timeout_s)
    copy = store.with_name(f"{workspace.name}.publish")
    try:
        made = await _commit_changes(workspace, copy, store, timeout_s, branch, run_id, comparison, message,
                                     leave_out, lint, parents, bool(state))
        if made and state and state.conflicts:
            markers = await _git(
                ["grep", "--cached", "-l", "-e", "^<<<<<<< ", "-e", "^>>>>>>> ", "--",
                 *(f":(top,literal){path}" for path in state.conflicts)],
                copy, _git_env({}), timeout_s, store=store, work_tree=copy, allowed_codes=(0, 1))
            if markers:
                raise ExecutorMergeUnresolved("Resolve the remaining conflict markers: " + markers)
        return replace(made, branch=base.branch) if made and base else made
    finally:
        await _in_thread(_discard, copy, store)


async def push_run_branch(store: Path, repo: ExecutorRepo, credentials_dir: str, timeout_s: float,
                          made: PublishedBranch, run_id: int, *, expected: str | None = None) -> None:
    """Check a continued branch still matches `expected`, then push normally without force."""
    if expected is not None:
        found = await remote_head(repo, made.branch, credentials_dir, store.parent, timeout_s)
        if found != expected:
            raise ExecutorBaseMoved.at(made.branch, found, expected)
    try:
        await _git(["push", "--no-verify", "--", repo.url, f"{made.head_sha}:refs/heads/{made.branch}"],
                   store, _git_env(ssh_env(credentials_dir, repo)), timeout_s, store=store)
    except ExecutorRepoError:       # the remote may have taken it all the same (a timeout, a lost answer)
        try:
            found = await remote_head(repo, made.branch, credentials_dir, store.parent,
                                      min(timeout_s, CONFIRM_TIMEOUT_S))
        except ExecutorRepoError as exc:
            raise ExecutorPublishUnconfirmed(made) from exc
        if found != made.head_sha:
            if expected and found != expected:
                raise ExecutorBaseMoved.at(made.branch, found, expected) from None
            raise
    stored = run_branch(repo.project_key, run_id)
    try:                            # the remote has it now, so the store need not keep it
        await _git(["update-ref", "-d", f"refs/heads/{stored}", made.head_sha], store, _git_env({}),
                   timeout_s, store=store)
        await _git(["update-ref", "-d", f"refs/office-merges/{run_id}"], store, _git_env({}),
                   timeout_s, store=store)
        store.with_name(f"{store.stem}.merge-{run_id}.json").unlink(missing_ok=True)
    except (ExecutorRepoError, OSError) as exc:
        log.warning("could not drop the published %s from the store: %s", stored, exc)


async def merge_for_publication(workspace: Path, repo: ExecutorRepo, credentials_dir: str,
                                timeout_s: float, run_id: int, made: PublishedBranch) -> PublishedBranch:
    from aibroker.agent.executor_merge import finish_merge

    head = await finish_merge(workspace, repo, credentials_dir, timeout_s, run_id, made.head_sha)
    if head != made.head_sha:
        store = project_git_dir(workspace)
        await _git(["update-ref", f"refs/heads/{run_branch(repo.project_key, run_id)}", head],
                   store, _git_env({}), timeout_s, store=store)
    return replace(made, head_sha=head)


async def publish_project_changes(workspace: Path, repo: ExecutorRepo, credentials_dir: str,
                                  timeout_s: float, *, run_id: int, base_sha: str,
                                  message: object = None,
                                  before_push: Callable[[PublishedBranch], Awaitable[None]] | None = None,
                                  base: ContinuedBranch | None = None) -> PublishedBranch | None:
    """None when the run left the tree as it was at `base_sha`; raises ExecutorRepoError (exit code
    only), ExecutorPathRefused or ExecutorPublishUnconfirmed. `before_push` is awaited with the exact
    branch and commit right before the push; what it raises stops the push."""
    made = await commit_run_changes(workspace, repo, timeout_s, run_id=run_id, base_sha=base_sha,
                                    message=message, base=base)
    if made is None:
        return None
    made = await merge_for_publication(workspace, repo, credentials_dir, timeout_s, run_id, made)
    if before_push is not None:
        await before_push(made)
    await push_run_branch(project_git_dir(workspace), repo, credentials_dir, timeout_s, made, run_id,
                          expected=base_sha if base else None)
    return made


async def _commit_changes(workspace: Path, copy: Path, store: Path, timeout_s: float, branch: str,
                          run_id: int, base_sha: str, message: object,
                          leave_out: tuple[str, ...], lint: bool, parents: tuple[str, ...],
                          merging: bool) -> PublishedBranch | None:
    env = _git_env({"GIT_AUTHOR_NAME": AUTHOR_NAME, "GIT_AUTHOR_EMAIL": AUTHOR_EMAIL,
                    "GIT_COMMITTER_NAME": AUTHOR_NAME, "GIT_COMMITTER_EMAIL": AUTHOR_EMAIL})

    # The broker's own files. out/ and inputs/ may be real project directories: then they count.
    tracked = (await _git(["ls-tree", "--name-only", "-z", base_sha, "--", OUT_DIR, INPUT_DIR], store,
                          env, timeout_s, store=store)).split("\0")
    skipped = [AGENT_HOME_DIR, *(d for d in (OUT_DIR, INPUT_DIR) if d not in tracked)]
    outside: list[str] = []
    await _in_thread(_copy_workspace, workspace, copy, store, skipped, outside)

    async def git(*args: str) -> str:
        return await _git(list(args), copy, env, timeout_s, store=store, work_tree=copy)

    # The index of the checkout may be gone (a workspace check drops it while a run is parked). Without
    # it, a tracked file that .gitignore matches would look deleted.
    await git("read-tree", base_sha)
    await git("add", "--all", "--", ".", *(f":(top,exclude){d}" for d in skipped), *leave_out)

    async def changed() -> list[str]:
        # --no-renames: a file moved out of .github must show its old path too
        diff = await git("diff", "--cached", "--name-only", "--no-renames", "--no-ext-diff", "-z", base_sha)
        return [p for p in diff.split("\0") if p]

    paths = await changed()
    if not paths and not merging:
        return None
    refused = _refused_link(outside, paths)
    if refused is not None:
        raise ExecutorPathRefused(refused)
    omitted = [path for path in paths if refused_change(path)]
    if omitted:
        await git("reset", "-q", base_sha, "--", *(f":(top,literal){path}" for path in omitted))
        log.warning("executor skipped restricted paths: %s", ", ".join(_shown(path) for path in omitted))
        paths = await changed()
        if not paths and not merging:        # nothing else to save: the run must say why there is no branch
            raise ExecutorPathRefused(str(refused_change(omitted[0])))
    held = [path for path in paths if held_change(path)]
    if held:
        await _propose(git, store, f"{workspace.name}.held", base_sha, run_id, held)
        paths = await changed()
    fixed, reason = await fix_imports(copy, base_sha, paths, git) if lint else ([], None)
    if fixed:
        await git("add", "--", *(f":(top,literal){path}" for path in fixed))
        paths = await changed()
        if not paths and not merging:
            return None
    tree = await git("write-tree")
    head = await git("commit-tree", tree, *(arg for parent in parents for arg in ("-p", parent)),
                     "-m", commit_message(message, run_id))
    await git("update-ref", f"refs/heads/{branch}", head)       # kept if the push fails
    if omitted:
        skipped = "skipped restricted paths: " + ", ".join(_shown(path) for path in omitted)
        reason = (skipped + (("; " + reason) if reason else ""))[:100]
    return PublishedBranch(branch=branch, head_sha=head, files=len(paths), lint=reason)


async def _propose(git: Callable[..., Awaitable[str]], store: Path, scratch: str, base_sha: str,
                   run_id: int, held: list[str]) -> None:
    """Take the `held` changes out of the index and put them back as one patch file. Nothing is written
    into the copy: its files are hard links into the workspace, and a link there could lead outside.
    Only small plain text without anything that looks like a secret may travel this way."""
    if len(held) > MAX_HELD:
        raise ExecutorPathRefused(f"the run changed too many files for a patch: {len(held)}")
    specs = [f":(top,literal){path}" for path in held]
    target = f"{PROPOSED_DIR}/run-{run_id}.patch"
    taken = (await git("ls-tree", "-r", "-z", "--name-only", base_sha, "--", PROPOSED_DIR)).split("\0")
    if PROPOSED_DIR in taken or target in taken:
        raise ExecutorPathRefused(f"the path of the patch is taken in the project: {target}")
    diff = ("diff", "--cached", "--no-renames", "--no-ext-diff", "--no-textconv")
    raw = await git(*diff, "--raw", "-z", base_sha, "--", *specs)
    modes = {mode for entry in raw.split("\0") if entry.startswith(":") for mode in entry[1:].split(" ")[:2]}
    counts = await git(*diff, "--numstat", "-z", base_sha, "--", *specs)
    if not modes <= {"000000", "100644", "100755"} or any(e.startswith("-\t") for e in counts.split("\0")):
        raise ExecutorPathRefused(f"only plain text files may be proposed: {_shown(held[0])}")
    patch = store.with_name(scratch)
    patch.unlink(missing_ok=True)
    try:
        await git(*diff, "--full-index", f"--output={patch}", base_sha, "--", *specs)
        if patch.stat().st_size > MAX_PATCH_BYTES:
            raise ExecutorPathRefused(f"the proposed changes are too large for a patch: {_shown(held[0])}")
        data = patch.read_bytes()      # all of it: context and removed lines are published too
        try:
            data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ExecutorPathRefused(f"only plain text files may be proposed: {_shown(held[0])}") from exc
        if secret_content(data):
            raise ExecutorPathRefused(f"the proposed changes look like they hold a secret: {_shown(held[0])}")
        blob = await git("hash-object", "-w", "--no-filters", str(patch))
    finally:
        patch.unlink(missing_ok=True)

    async def names() -> set[str]:
        listed = await git(*diff, "--name-only", "-z", base_sha)
        return set(filter(None, listed.split("\0")))

    rest = await names() - set(held)
    await git("reset", "-q", base_sha, "--", *specs)
    if await names() != rest:        # a file became a directory across the two halves: one would be lost
        raise ExecutorPathRefused(f"the run changed files in a way a patch cannot hold: {_shown(held[0])}")
    await git("update-index", "--add", "--cacheinfo", f"100644,{blob},{target}")
