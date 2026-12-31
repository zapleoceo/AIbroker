"""Fixed OpenCode developer tools, executed by the Broker, never by the CLI.

All paths refer to the trusted per-run checkout from agent-git. The model cannot
choose a root, repository, command or git credential. The CLI's own scratch is
not part of this checkout or of the published branch.
"""
from __future__ import annotations

import itertools
import json
import os
import stat
from pathlib import Path
from typing import Any

from aibroker.agent.executor_publish import refused_change

_MAX_BYTES = 128 * 1024
_MAX_ENTRIES = 500
_INTERNAL = {".git", ".git-store", ".agent-home", ".credentials.json", ".claude.json"}
TOOLS = [
    {"name": "repo_list", "description": "List one repository directory; use . for root.",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}},
                     "required": ["path"], "additionalProperties": False}},
    {"name": "repo_read", "description": "Read a UTF-8 repository file, optionally by line range.",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"},
                     "start": {"type": "integer"}, "end": {"type": "integer"}},
                     "required": ["path"], "additionalProperties": False}},
    {"name": "repo_write", "description": "Create or replace a UTF-8 repository file with full content.",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                     "required": ["path", "content"], "additionalProperties": False}},
    {"name": "repo_edit", "description": "Replace one exact unique text span in a UTF-8 repository file.",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"},
                     "old": {"type": "string"}, "new": {"type": "string"}},
                     "required": ["path", "old", "new"], "additionalProperties": False}},
    {"name": "repo_delete", "description": "Delete a regular repository file.",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}},
                     "required": ["path"], "additionalProperties": False}},
]
GUIDANCE = ("\n\nYou are working on the synced repository via broker_repo_list/read/write/delete. "
            "Use only these tools (including broker_repo_edit) for project edits, not the CLI scratch tools. No shell is available. "
            "The Broker will publish edits to the assigned branch. Do not claim tests ran: standard "
            "project CI will run after publication. Explain the changes and required tests.")


def _path(root: Path, raw: object, *, directory: bool = False, create: bool = False) -> Path:
    if raw == "." and directory:
        if root.is_symlink() or not root.is_dir():
            raise ValueError("workspace not available")
        return root
    if not isinstance(raw, str) or not raw or len(raw) > 1024 or "\\" in raw or ":" in raw:
        raise ValueError("invalid relative path")
    parts = raw.split("/")
    if len(parts) > 100 or any(p in {"", ".", ".."} or p.casefold() in _INTERNAL
                               or any(ord(c) < 32 for c in p) for p in parts):
        raise ValueError("invalid relative path")
    if root.is_symlink() or not root.is_dir():
        raise ValueError("workspace not available")
    path = root
    for n, part in enumerate(parts):
        path /= part
        if path.is_symlink():
            raise ValueError("symbolic links are not accessible")
        if n < len(parts) - 1:
            if create:
                path.mkdir(exist_ok=True, mode=0o700)
            if not path.is_dir():
                raise ValueError("not a directory")
    return path


def call(root: Path, name: str, arguments: Any) -> tuple[str, bool]:
    """One synchronous limited tool call. No commands, no directory deletion, no links."""
    try:
        if not isinstance(arguments, dict):
            raise ValueError("expected an object")
        if name not in {tool["name"] for tool in TOOLS}:
            raise ValueError("unknown repository tool")
        raw = arguments.get("path")
        writing = name in {"repo_write", "repo_edit", "repo_delete"}
        if writing and (not isinstance(raw, str) or refused_change(raw)):
            raise ValueError("protected repository path")
        path = _path(root, raw, directory=name == "repo_list", create=name == "repo_write")
        if name == "repo_list":
            if not path.is_dir():
                raise ValueError("not a directory")
            with os.scandir(path) as entries:
                view = []
                for entry in entries:
                    if entry.name.casefold() in _INTERNAL or entry.is_symlink():
                        continue
                    view.append(entry.name + ("/" if entry.is_dir(follow_symlinks=False) else ""))
                    if len(view) == _MAX_ENTRIES:
                        break
            return json.dumps(sorted(view)), True
        if name == "repo_read":
            if not path.is_file():
                raise ValueError("not a regular file")
            with path.open("r", encoding="utf-8") as source:
                start, end = arguments.get("start", 1), arguments.get("end", 10**9)
                if type(start) is not int or type(end) is not int or not 1 <= start <= end:
                    raise ValueError("invalid line range")
                if path.stat().st_size > 8 * 1024 * 1024:
                    raise ValueError("file too large")
                chunks, size = [], 0
                for line in itertools.islice(source, start - 1, end):
                    size += len(line.encode())
                    if size > _MAX_BYTES:
                        raise ValueError("file range too large; use a narrower line range")
                    chunks.append(line)
            return "".join(chunks), True
        if name == "repo_edit":
            old, new = arguments.get("old"), arguments.get("new")
            if (not isinstance(old, str) or not old or not isinstance(new, str)
                    or len(old.encode()) + len(new.encode()) > _MAX_BYTES
                    or not path.is_file() or path.stat().st_size > 8 * 1024 * 1024):
                raise ValueError("invalid edit")
            raw = path.read_bytes().decode()
            if raw.count(old) != 1:
                raise ValueError("old text is not unique")
            path.write_bytes(raw.replace(old, new, 1).encode())
            return "edited", True
        if name == "repo_write":
            content = arguments.get("content")
            if not isinstance(content, str) or len(data := content.encode()) > _MAX_BYTES:
                raise ValueError("content exceeds text limit")
            if path.exists() and not stat.S_ISREG(path.stat().st_mode):
                raise ValueError("not a regular file")
            path.write_bytes(data)
            return "written", True
        if not path.is_file():
            raise ValueError("not a regular file")
        path.unlink()
        return "deleted", True
    except (ValueError, OSError, UnicodeError):
        return "Repository tool refused: invalid, protected, unavailable or oversized path/content.", False
