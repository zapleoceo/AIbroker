"""What of a workspace may reach a quick check: an allowlist that fails closed (docs/quick-checks.md).

The files of the run's base commit, as agent-git names them, plus new source and test files of the agent.
Everything is inspected before the first byte is sent. A secret-looking name anywhere, secret-looking
content in a file that would be copied, or anything that cannot be judged refuses the whole check. A
reason gives counts and never a name or a value that was found."""
from __future__ import annotations

import hashlib
import os
import re
import stat
import tarfile
from collections.abc import Iterator, Mapping
from dataclasses import dataclass

from aibroker.agent.checks_runner import FRAME_BYTES, SNAPSHOT_BYTES, SNAPSHOT_ENTRIES
from aibroker.agent.executor_publish import MAX_DEPTH, link_leaves_project
from aibroker.agent.workspace_copy import _DIR, _READ

COPY_FILE_BYTES = 16 * 1024 * 1024       # one file is read whole, to inspect exactly what is sent
_CHUNK = FRAME_BYTES // 2
_WINDOW, _OVERLAP = 1024 * 1024, 8192    # content is searched in pieces, so other threads get their turn
_MTIME = 1_000_000_000                   # one fixed time, so the same files always give the same digest

_SOURCE = (".py", ".pyi")
_FIXTURE = (".csv", ".html", ".ini", ".json", ".jsonl", ".md", ".sql", ".toml", ".txt", ".xml", ".yaml", ".yml")
_FIXTURE_DIRS = frozenset({"fixtures", "test", "testdata", "tests"})

_SAMPLE_ENV = re.compile(r"\.env\.(dist|example|sample|template)")
_SECRET_DIRS = frozenset({".aws", ".azure", ".docker", ".gcloud", ".gnupg", ".kube", ".ssh"})
_SECRET_NAME = re.compile(
    r"\.env(\..*)?|.*\.env|\.envrc"
    r"|.*\.(gpg|jks|kdbx|key|keystore|ovpn|p12|p8|pem|pfx|ppk|secrets?|session|session-journal)"
    r"|id_(dsa|ecdsa|ed25519|rsa)(\..*)?"
    r"|[._]?(git-credentials|htpasswd|my\.cnf|netrc|npmrc|pgpass|pypirc)"
    r"|(.*[._-])?(auth|cookies?|credentials?|secrets?|tokens?)(\.(cfg|conf|ini|json|properties|toml|txt|xml|ya?ml))"
    r"|.*(client[_-]?secret|service[_-]?account).*\.json", re.DOTALL)

# Every pattern starts where a run of its characters starts, or is bounded: linear time on hostile text.
_START = rb"(?<![A-Za-z0-9_-])"
_SECRET_CONTENT = re.compile(rb"|".join((
    rb"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY",
    _START + rb"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}",
    _START + rb"(?:sk|sess)-(?=[A-Za-z0-9_-]*[0-9])[A-Za-z0-9_-]{16,}",
    _START + rb"(?:gh[opsru]_|github_pat_|glpat-|npm_|pypi-|hf_|[rs]k_live_|GOCSPX-)[A-Za-z0-9_-]{16,}",
    _START + rb"xox[a-z]-[A-Za-z0-9-]{10,}",
    _START + rb"(?:AKIA|ASIA)[0-9A-Z]{16}",
    _START + rb"AIza[A-Za-z0-9_-]{30,}",
    _START + rb"[0-9]{8,10}:AA[A-Za-z0-9_-]{30,}",               # Telegram bot
    _START + rb"1[A-Za-z0-9_-]{300,}",                           # Telethon session string
    rb"://[^\s:/@\"'<>{}$]{0,100}:(?=[^\s/@\"'<>{}$]{0,200}[0-9])(?=[^\s/@\"'<>{}$]{0,200}[A-Za-z])"
    rb"[^\s/@\"'<>{}$]{8,200}@",
)))
_ASSIGNED = re.compile(
    rb"(?:secret|token|passw(?:or)?d|api_?key|private_?key|access_?key|auth_?key|credential)"
    rb"[A-Za-z0-9_-]{0,40}[\"']?[ \t]{0,20}[:=][ \t]{0,20}([\"']?)([A-Za-z0-9+/=_~-]{16,200})", re.IGNORECASE)


class CheckRefused(Exception):
    """The check does not start; the text tells the agent why."""


@dataclass(frozen=True)
class TrackedFile:
    """A file of the base commit: git's mode (100644, 100755, 120000) and object id."""
    mode: str
    oid: str


@dataclass(frozen=True)
class _Entry:
    path: str
    executable: bool = False
    size: int = 0
    digest: str = ""
    link: str | None = None


@dataclass(frozen=True)
class Snapshot:
    """What will be sent. `left_out`: untracked files that are neither source nor test files."""
    entries: tuple[_Entry, ...]
    left_out: int

    def has_file(self, path: str) -> bool:
        return any(entry.path == path and entry.link is None for entry in self.entries)


def secret_name(name: str, tracked: bool = False) -> bool:
    """Whether a file or directory of this name usually holds a secret. A sample like .env.example passes
    only when it is part of the commit."""
    plain = name.casefold().rstrip(". ")
    if tracked and _SAMPLE_ENV.fullmatch(plain):
        return False
    return plain in _SECRET_DIRS or _SECRET_NAME.fullmatch(plain) is not None


def secret_content(data: bytes) -> bool:
    """Whether the bytes hold something that looks like a key, a token or a password. Best effort: the
    allowlist and the names are the first two nets."""
    data = data.replace(b"\0", b"")                              # UTF-16 text is found too
    for start in range(0, max(len(data), 1), _WINDOW):
        piece = data[start:start + _WINDOW + _OVERLAP]
        if _SECRET_CONTENT.search(piece):
            return True
        for found in _ASSIGNED.finditer(piece):
            digits = sum(48 <= char <= 57 for char in found[2])
            if digits >= (1 if found[1] else 2):                 # unquoted it is more often a name in code
                return True
    return False


def _new_file_allowed(parts: tuple[str, ...], tops: frozenset[str]) -> bool:
    """A file that is not in the commit: Python source in a known place, or a text fixture of the tests."""
    if any(part.startswith(".") for part in parts) or (len(parts) > 1 and parts[0] not in tops):
        return False
    suffix = os.path.splitext(parts[-1])[1]
    return suffix in _SOURCE or (suffix in _FIXTURE and not _FIXTURE_DIRS.isdisjoint(parts[:-1]))


def _read(name: str, here: int) -> tuple[bytes, bool]:
    """The whole regular file and whether it is executable. No link is followed."""
    with os.fdopen(os.open(name, _READ, dir_fd=here), "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise CheckRefused("the project has a file with a second name, or one that changed during the copy")
        if info.st_size > COPY_FILE_BYTES:
            raise CheckRefused("the project has a file that is too large for a quick check")
        data = source.read(COPY_FILE_BYTES + 1)
    if len(data) > COPY_FILE_BYTES:
        raise CheckRefused("the project has a file that is too large for a quick check")
    return data, bool(info.st_mode & stat.S_IXUSR)


def _is_blob(data: bytes, oid: str) -> bool:
    digest = hashlib.sha256 if len(oid) == 64 else hashlib.sha1
    return digest(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest() == oid


def _utf8(data: bytes) -> bool:
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


class _Inspection:
    def __init__(self, tracked: Mapping[str, TrackedFile]) -> None:
        self.tracked = tracked
        self.tops = frozenset(path.split("/", 1)[0] for path in tracked if "/" in path)
        self.entries: list[_Entry] = []
        self.left_out = self.seen = self.names = self.contents = self.links = self.unclear = 0

    def _link(self, path: str, target: str, above: int) -> None:
        if link_leaves_project(target, above):
            self.links += 1
        elif path not in self.tracked:
            self.left_out += 1
        elif self.tracked[path].mode != "120000":
            self.unclear += 1
        elif secret_content(os.fsencode(target)) or any(secret_name(part) for part in target.split("/")):
            self.names += 1
        else:
            self.entries.append(_Entry(path, link=target))

    def _file(self, name: str, here: int, parts: tuple[str, ...]) -> None:
        path = "/".join(parts)
        known = self.tracked.get(path)
        if known is None and not _new_file_allowed(parts, self.tops):
            self.left_out += 1
            return
        data, executable = _read(name, here)
        if secret_content(data):
            self.contents += 1
        elif (known is not None and known.mode == "120000") or (
                (known is None or not _is_blob(data, known.oid)) and not _utf8(data)):
            self.unclear += 1                                    # was a link, or changed and not text
        else:
            self.entries.append(_Entry(path, executable, len(data), hashlib.sha256(data).hexdigest()))

    def tree(self, here: int, above: tuple[str, ...] = ()) -> None:
        if len(above) > MAX_DEPTH:
            raise CheckRefused("the project's directories are nested too deeply")
        for name in sorted(os.listdir(here)):
            if not above and name in (".git", ".agent-home"):
                continue
            self.seen += 1
            if self.seen > SNAPSHOT_ENTRIES:
                raise CheckRefused("the project is too large for a quick check")
            parts = (*above, name)
            path = "/".join(parts)
            mode = os.stat(name, dir_fd=here, follow_symlinks=False).st_mode
            if secret_name(name, path in self.tracked) or secret_content(os.fsencode(name)):
                self.names += 1                                  # a directory is not even opened
            elif stat.S_ISLNK(mode):
                self._link(path, os.readlink(name, dir_fd=here), len(above))
            elif stat.S_ISDIR(mode):
                if name == ".git":
                    self.unclear += 1                            # a repository inside the project
                    continue
                child = os.open(name, _DIR, dir_fd=here)
                try:
                    self.tree(child, parts)
                finally:
                    os.close(child)
            elif stat.S_ISREG(mode):
                self._file(name, here, parts)
            else:
                self.left_out += 1                               # a socket, a pipe or a device

    def problem(self) -> str | None:
        found = [f"{count} {text}" for count, text in (
            (self.names, "with a secret-looking name"), (self.contents, "with secret-looking content"),
            (self.links, "that link out of the project"), (self.unclear, "that cannot be judged")) if count]
        return f"nothing was copied, the project has files: {', '.join(found)}" if found else None


def inspect_workspace(workspace: str, tracked: Mapping[str, TrackedFile]) -> Snapshot:
    """Decide what a check gets, or raise CheckRefused. Nothing has left the workspace by then."""
    if not tracked:
        raise CheckRefused("the project's commit has no files")
    look = _Inspection(tracked)
    root = os.open(workspace, _DIR)
    try:
        look.tree(root)
    finally:
        os.close(root)
    if (problem := look.problem()) is not None:
        raise CheckRefused(problem)
    if sum(entry.size + 2048 for entry in look.entries) > SNAPSHOT_BYTES - 1024:
        raise CheckRefused("the project is too large for a quick check")
    return Snapshot(tuple(look.entries), look.left_out)


def _open_parent(root: int, path: str) -> tuple[int, str]:
    *above, name = path.split("/")
    here = os.dup(root)
    try:
        for part in above:
            below = os.open(part, _DIR, dir_fd=here)             # _DIR follows no link
            os.close(here)
            here = below
    except OSError:
        os.close(here)
        raise
    return here, name


def pack_snapshot(workspace: str, snapshot: Snapshot) -> Iterator[bytes]:
    """The inspected files as a tar stream. A file is sent only when it still is what was inspected."""
    root = os.open(workspace, _DIR)
    try:
        for entry in snapshot.entries:
            info, data = tarfile.TarInfo(entry.path), b""
            info.mtime = _MTIME
            if entry.link is not None:
                info.type, info.linkname, info.mode = tarfile.SYMTYPE, entry.link, 0o777
            else:
                here, name = _open_parent(root, entry.path)
                try:
                    data, _ = _read(name, here)
                finally:
                    os.close(here)
                if hashlib.sha256(data).hexdigest() != entry.digest:
                    raise CheckRefused("a file changed while the project was copied")
                info.size, info.mode = len(data), 0o700 if entry.executable else 0o600
            head = info.tobuf()
            for start in range(0, len(head), _CHUNK):
                yield head[start:start + _CHUNK]
            for start in range(0, len(data), _CHUNK):
                yield data[start:start + _CHUNK]
            if len(data) % 512:
                yield bytes(512 - len(data) % 512)
    finally:
        os.close(root)
    yield bytes(1024)
