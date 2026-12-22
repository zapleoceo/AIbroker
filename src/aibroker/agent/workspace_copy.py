"""Copy a project tree between the git stores and the workspace of an agent (agent-git only).

agent-git has the deploy keys and the stores; the other side of the copy is a volume a prompted CLI can
write. So nothing there is opened by path: directories are opened by descriptor, links are recreated and
never followed, only regular files are read, and the amount is limited. POSIX only."""
from __future__ import annotations

import os
import stat
from collections.abc import Callable
from pathlib import Path

from aibroker.agent.executor_disk import ENTRY_BYTES, MIB
from aibroker.agent.executor_publish import MAX_DEPTH, ExecutorPathRefused
from aibroker.agent.executor_repo import ExecutorRepoError

LeaveOut = Callable[[tuple[str, ...]], bool]      # path parts below the root -> not copied

_DIR = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_READ = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
_NEW = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)


def is_claude_settings(parts: tuple[str, ...]) -> bool:
    """`.claude/settings*.json` at the top of the project: the CLI's permissions and hooks. An executor
    workspace does not get the repo's copy, and what a run writes there is not published."""
    if len(parts) != 2 or parts[0].casefold() != ".claude":
        return False
    name = parts[1].casefold()
    return name.startswith("settings") and name.endswith(".json")


def link_leaves_project(target: str, depth: int) -> bool:
    """Whether a link `depth` directories below the root may lead out of the project. `..` counts only at
    the start: after a name it could follow another link, so such a target is refused as well."""
    parts = [p for p in target.split("/") if p not in ("", ".")]
    up = next((i for i, part in enumerate(parts) if part != ".."), len(parts))
    return target.startswith("/") or up > depth or ".." in parts[up:]


class _Copy:
    def __init__(self, limit_bytes: int, leave_out: LeaveOut, links_inside: bool) -> None:
        self.left = limit_bytes
        self.leave_out = leave_out
        self.links_inside = links_inside

    def _spend(self, size: int) -> None:
        self.left -= size
        if self.left < 0:
            raise ExecutorRepoError("the project files are over the workspace size limit")

    def _file(self, name: str, source: int, target: int) -> None:
        fd = os.open(name, _READ, dir_fd=source)
        with os.fdopen(fd, "rb") as reading:
            mode = os.fstat(fd).st_mode
            if not stat.S_ISREG(mode):
                raise ExecutorPathRefused("a workspace file changed while it was read")
            out = os.open(name, _NEW, 0o700 if mode & stat.S_IXUSR else 0o600, dir_fd=target)
            with os.fdopen(out, "wb") as writing:
                while chunk := reading.read(MIB):
                    self._spend(len(chunk))
                    writing.write(chunk)

    def tree(self, source: int, target: int, above: tuple[str, ...] = ()) -> None:
        if len(above) > MAX_DEPTH:
            raise ExecutorPathRefused("the workspace directories are nested too deeply")
        for name in os.listdir(source):
            parts = (*above, name)
            if self.leave_out(parts):
                continue
            self._spend(ENTRY_BYTES)
            mode = os.stat(name, dir_fd=source, follow_symlinks=False).st_mode
            if stat.S_ISREG(mode):
                self._file(name, source, target)
            elif stat.S_ISLNK(mode):
                leads_to = os.readlink(name, dir_fd=source)
                if self.links_inside and link_leaves_project(leads_to, len(above)):
                    raise ExecutorRepoError(
                        f"the repo has a link that leads out of the project: {'/'.join(parts)[:160]!r}")
                os.symlink(leads_to, name, dir_fd=target)
            elif stat.S_ISDIR(mode):               # sockets and pipes are left out, as git does
                os.mkdir(name, 0o700, dir_fd=target)
                child = os.open(name, _DIR, dir_fd=source)
                try:
                    into = os.open(name, _DIR, dir_fd=target)
                    try:
                        self.tree(child, into, parts)
                    finally:
                        os.close(into)
                finally:
                    os.close(child)


def copy_project_tree(source: Path, target: Path, limit_bytes: int, leave_out: LeaveOut,
                      links_inside: bool = False) -> None:
    """Make `target` as a copy of `source`. FileExistsError when something is already there.
    `links_inside`: refuse a link that could lead out of the tree, for a reader that follows links."""
    parent = os.open(target.parent, _DIR)
    try:
        os.mkdir(target.name, 0o700, dir_fd=parent)
        into = os.open(target.name, _DIR, dir_fd=parent)
    finally:
        os.close(parent)
    try:
        start = os.open(source, _DIR)
        try:
            _Copy(limit_bytes, leave_out, links_inside).tree(start, into)
        finally:
            os.close(start)
    except PermissionError as exc:
        raise ExecutorPathRefused("the workspace has a file or directory that cannot be read") from exc
    finally:
        os.close(into)
