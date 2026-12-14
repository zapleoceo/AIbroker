"""Puts a finished sign-in in place so that a kill at any instant leaves the live files whole.

A CLI signs in to a staging directory on the login's own volume, never to the live files. A
Claude login is two files (`.credentials.json` and the account part of `.claude.json`): both are
written and synced aside, ONE directory rename commits the pair, then they are moved in. A worker
killed before the commit keeps the old login; after it, `recover()` (worker start) finishes.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
from pathlib import Path
from typing import Any

CREDENTIALS = ".credentials.json"
STATE = ".claude.json"
ACCOUNT_KEY = "oauthAccount"        # the only part of STATE a sign-in replaces
READY = ".login-ready"              # a committed pair waiting to be moved in
STAGING_GLOB = ".login-*"


def sync(path: Path) -> None:
    """fsync a file, or a directory so that a rename in it survives a power loss."""
    if not path.is_dir():
        fd = os.open(path, os.O_RDWR)
    elif os.name != "nt":           # Windows cannot open a directory; the workers run on Linux
        fd = os.open(path, os.O_RDONLY)
    else:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())


def _object(path: Path) -> dict[str, Any] | None:
    """The JSON object in `path`, None without a file, ValueError for anything else."""
    try:
        data = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    return data


def _move_in(live: Path) -> None:
    ready = live / READY
    for name in (STATE, CREDENTIALS):
        with contextlib.suppress(FileNotFoundError):       # already moved before a kill
            os.replace(ready / name, live / name)
    sync(live)
    shutil.rmtree(ready, ignore_errors=True)


def install_claude(staging: Path, live: Path) -> str | None:
    """Commit the sign-in found in `staging`. -> None, or why the live files were left alone."""
    if (live / READY).is_dir():                            # an earlier install that failed midway
        _move_in(live)
    try:
        credentials = (staging / CREDENTIALS).read_bytes()
        json.loads(credentials)
        staged = _object(staging / STATE)
    except FileNotFoundError:
        return "the CLI finished but wrote no credentials"
    except ValueError:
        return "the CLI finished but wrote unreadable files"
    if staged is None or ACCOUNT_KEY not in staged:        # half a pair: keep the old pair whole
        return "the CLI finished but wrote no account details, the login was not replaced"
    try:
        current = _object(live / STATE)
    except ValueError:
        return f"the live {STATE} is not a JSON object, the login was not replaced"
    prepared = staging / "prepared"
    prepared.mkdir(mode=0o700)
    _write(prepared / CREDENTIALS, credentials)
    merged = {**(staged if current is None else current), ACCOUNT_KEY: staged[ACCOUNT_KEY]}
    _write(prepared / STATE, json.dumps(merged, indent=2).encode())
    sync(prepared)
    os.replace(prepared, live / READY)                     # the commit point
    sync(live)
    _move_in(live)
    return None


def recover(home: str) -> None:
    """At worker start, before any claim: finish a committed install, drop unfinished ones."""
    if not home:
        return
    live = Path(home)
    if (live / READY).is_dir():
        _move_in(live)
    for staging in live.glob(STAGING_GLOB):
        shutil.rmtree(staging, ignore_errors=True)
