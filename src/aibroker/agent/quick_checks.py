"""The worker's side of run_checks: validate, ask for capacity, send a copy of the workspace, record.

The check itself runs in the agent-checks container (checks_runner.py), never in this process: this
container has a CLI login and a database URL. The runner connects to a socket this worker listens on, and
that socket is all the two share. Off unless AGENT_QUICK_CHECKS_ENABLED. See docs/quick-checks.md."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import os
import re
import stat
import struct
import tarfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aibroker.agent.checks_runner import (
    FRAME_BYTES,
    OUTPUT_BYTES,
    PROFILES,
    PROTOCOL,
    RUN_SECONDS,
    SNAPSHOT_BYTES,
    SNAPSHOT_ENTRIES,
    SOCKET_PATH,
    checked_paths,
    frame,
)
from aibroker.agent.claude_executor import is_claude_executor_worker
from aibroker.agent.events import CheckFinished
from aibroker.agent.executor_publish import MAX_DEPTH, link_leaves_project
from aibroker.agent.redact import redact
from aibroker.agent.rpc import claim_private_path
from aibroker.agent.workspace_copy import _DIR, _READ
from aibroker.config import get_settings

log = logging.getLogger(__name__)

RUN_MEMORY_MB = 768              # mem_limit of the agent-checks service
MIN_FREE_MB = 2048               # must still be free with a check at its limit
MAX_SWAP_PERCENT = 60.0
MAX_PRESSURE_PERCENT = 10.0
READING_MAX_AGE_S = 5.0
RUNNER_WAIT_S = 20.0             # the runner restarts after every check
TRANSFER_S = 30.0                # sending the copy and reading the answer, on top of the run itself
SETTLE_S = 1.0                   # after a run, until the old container is surely gone
_CHUNK = 512 * 1024
_MTIME = 1_000_000_000           # one fixed time, so the same files always give the same digest
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


class CheckRefused(Exception):
    """The check does not start; the text tells the agent why."""


@dataclass(frozen=True)
class CapacityReading:
    available_mb: float
    swap_used_percent: float
    pressure_percent: float      # share of the last 10 s in which some task waited for memory
    taken_at: float              # time.monotonic()


@dataclass(frozen=True)
class CheckReport:
    record: CheckFinished
    output: str = ""


def checks_enabled() -> bool:
    return get_settings().AGENT_QUICK_CHECKS_ENABLED and is_claude_executor_worker()


def read_capacity(proc: Path = Path("/proc")) -> CapacityReading | None:
    """The host's memory now (a container sees the host's numbers in these files); None when any of it
    is missing."""
    taken_at = time.monotonic()
    try:
        lines = (line.split() for line in (proc / "meminfo").read_text("ascii").splitlines())
        kib = {parts[0].rstrip(":"): float(parts[1]) for parts in lines if len(parts) >= 2}
        some = next(line for line in (proc / "pressure/memory").read_text("ascii").splitlines()
                    if line.startswith("some "))
        pressure = float(dict(item.split("=") for item in some.split()[1:])["avg10"])
        swap = kib["SwapTotal"]
        used = 100 * (swap - kib["SwapFree"]) / swap if swap else 0.0
        reading = CapacityReading(kib["MemAvailable"] / 1024, used, pressure, taken_at)
    except (OSError, ValueError, KeyError, StopIteration):
        return None
    numbers = (reading.available_mb, reading.swap_used_percent, reading.pressure_percent)
    return reading if all(math.isfinite(n) and n >= 0 for n in numbers) else None


def capacity_problem(reading: CapacityReading | None, now: float) -> str | None:
    """Why the server may not take a check now; None when there is room."""
    if reading is None:
        return "the server's memory readings are missing"
    if not 0 <= now - reading.taken_at <= READING_MAX_AGE_S:
        return "the server's memory readings are stale"
    if reading.available_mb - RUN_MEMORY_MB < MIN_FREE_MB:
        return (f"only {reading.available_mb:.0f} MB of memory are free; a check may use {RUN_MEMORY_MB} MB "
                f"and {MIN_FREE_MB} MB must stay free")
    if reading.swap_used_percent >= MAX_SWAP_PERCENT:
        return f"{reading.swap_used_percent:.0f}% of the swap is in use (limit {MAX_SWAP_PERCENT:.0f}%)"
    if reading.pressure_percent >= MAX_PRESSURE_PERCENT:
        return f"memory pressure is {reading.pressure_percent:.0f}% (limit {MAX_PRESSURE_PERCENT:.0f}%)"
    return None


def check_request(workspace: str, profile: object, paths: object) -> list[str]:
    """The files to check: valid names of regular files, reached through no symbolic link."""
    try:
        files = checked_paths(profile, paths)
    except ValueError as exc:
        raise CheckRefused(str(exc)) from exc
    for path in files:
        *above, name = path.split("/")
        try:
            here = os.open(workspace, _DIR)
            try:
                for part in above:
                    below = os.open(part, _DIR, dir_fd=here)        # _DIR follows no link
                    os.close(here)
                    here = below
                regular = stat.S_ISREG(os.stat(name, dir_fd=here, follow_symlinks=False).st_mode)
            finally:
                os.close(here)
        except OSError:
            regular = False
        if not regular:
            raise CheckRefused(f"{path} is not a regular file of the project")
    return files


def pack_workspace(workspace: str) -> Iterator[bytes]:
    """The workspace as a tar stream. Directories are opened by descriptor and links are never followed;
    git data and the broker's own directory stay out."""
    left, entries = SNAPSHOT_BYTES - 1024, SNAPSHOT_ENTRIES      # 1024: the end mark below

    def header(name: str, kind: bytes, mode: int, size: int = 0, link: str = "") -> bytes:
        nonlocal left, entries
        info = tarfile.TarInfo(name)
        info.type, info.mode, info.size, info.linkname, info.mtime = kind, mode, size, link, _MTIME
        data = info.tobuf(errors="surrogateescape")
        entries -= 1
        left -= len(data) + size + 512
        if left < 0 or entries < 0:
            raise CheckRefused("the project is too large for a quick check")
        return data

    def tree(here: int, above: tuple[str, ...]) -> Iterator[bytes]:
        if len(above) > MAX_DEPTH:
            raise CheckRefused("the project's directories are nested too deeply")
        for name in sorted(os.listdir(here)):
            if not above and name in (".git", ".agent-home"):
                continue
            path = "/".join((*above, name))
            mode = os.stat(name, dir_fd=here, follow_symlinks=False).st_mode
            if stat.S_ISLNK(mode):
                target = os.readlink(name, dir_fd=here)
                if link_leaves_project(target, len(above)):
                    raise CheckRefused(f"the link {path[:160]!r} could lead out of the project")
                yield header(path, tarfile.SYMTYPE, 0o777, link=target)
            elif stat.S_ISDIR(mode):
                yield header(path, tarfile.DIRTYPE, 0o700)
                child = os.open(name, _DIR, dir_fd=here)
                try:
                    yield from tree(child, (*above, name))
                finally:
                    os.close(child)
            elif stat.S_ISREG(mode):              # sockets and pipes are left out, as git does
                with os.fdopen(os.open(name, _READ, dir_fd=here), "rb") as source:
                    info = os.fstat(source.fileno())
                    if not stat.S_ISREG(info.st_mode):
                        raise CheckRefused("a file changed while the project was copied")
                    yield header(path, tarfile.REGTYPE, 0o700 if info.st_mode & stat.S_IXUSR else 0o600,
                                 info.st_size)
                    todo = info.st_size
                    while todo:
                        data = source.read(min(_CHUNK, todo))
                        if not data:
                            raise CheckRefused("a file changed while the project was copied")
                        todo -= len(data)
                        yield data
                    if info.st_size % 512:
                        yield bytes(512 - info.st_size % 512)

    root = os.open(workspace, _DIR)
    try:
        yield from tree(root, ())
    finally:
        os.close(root)
    yield bytes(1024)


async def _read_frame(reader: asyncio.StreamReader, limit: int) -> dict[str, Any]:
    size = struct.unpack("!I", await reader.readexactly(4))[0]
    if size > limit:
        raise ValueError("oversize frame")
    value = json.loads(await reader.readexactly(size))
    if not isinstance(value, dict):
        raise ValueError("not an object")
    return value


def _number(value: object) -> float | None:
    """The runner's answer is untrusted: a plain non-negative number, or nothing."""
    good = isinstance(value, int | float) and not isinstance(value, bool)
    return float(value) if good and 0 <= value < 2**53 else None      # type: ignore[arg-type, operator]


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


class QuickChecks:
    """One runner connection and one check at a time."""

    def __init__(self, capacity: Callable[[], CapacityReading | None] = read_capacity, *,
                 seconds: float = RUN_SECONDS, runner_wait_s: float = RUNNER_WAIT_S) -> None:
        self._capacity = capacity
        self._seconds = seconds
        self._runner_wait_s = runner_wait_s
        self._server: asyncio.AbstractServer | None = None
        self._path = Path(SOCKET_PATH)
        self._idle: tuple[asyncio.StreamReader, asyncio.StreamWriter] | None = None
        self._busy = False               # a request is being handled
        self._running = False            # a check runs: hostile code may be trying to connect
        self._quiet_until = 0.0

    async def start(self, path: Path = Path(SOCKET_PATH)) -> None:
        claim_private_path(path)
        self._path = path
        self._server = await asyncio.start_unix_server(self._connected, path=str(path))
        path.chmod(0o600)

    async def stop(self) -> None:
        if self._server is None:
            return
        self._server.close()
        self._drop_idle()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._server.wait_closed(), 6.0)
        self._server = None
        self._path.unlink(missing_ok=True)

    def _drop_idle(self) -> None:
        if self._idle is not None:
            self._idle[1].close()
            self._idle = None

    def _wants_runner(self) -> bool:
        """Never during a check: then only the code under test could be calling."""
        if self._running or time.monotonic() < self._quiet_until:
            return False
        return self._idle is None or self._idle[0].at_eof()

    async def _connected(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            if self._wants_runner():
                hello = await asyncio.wait_for(_read_frame(reader, 1024), 5.0)
                if hello.get("protocol") != PROTOCOL:
                    log.error("agent-checks has another version: rebuild its image")
                elif self._wants_runner():
                    self._drop_idle()
                    self._idle = (reader, writer)
                    return
        except (OSError, EOFError, ValueError):
            log.warning("a runner connection was dropped")
        writer.close()

    async def _wait_for_runner(self) -> None:
        give_up = time.monotonic() + self._runner_wait_s
        while self._idle is None or self._idle[0].at_eof():
            if time.monotonic() >= give_up:
                raise CheckRefused("no check runner is available on the server")
            await asyncio.sleep(0.1)

    async def _exchange(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, workspace: str,
                        profile: str, files: list[str]) -> tuple[str, dict[str, Any]]:
        writer.write(frame(json.dumps({"protocol": PROTOCOL, "profile": profile, "paths": files,
                                       "seconds": self._seconds}).encode()))
        digest = hashlib.sha256()
        tar = pack_workspace(workspace)
        while (chunk := await asyncio.to_thread(next, tar, None)) is not None:
            digest.update(chunk)
            writer.write(frame(chunk))
            await writer.drain()
        writer.write(frame(b""))
        await writer.drain()
        return digest.hexdigest(), await _read_frame(reader, FRAME_BYTES)

    async def run(self, *, workspace: str, base_sha: str, profile: object,
                  changed_paths: object) -> CheckReport:
        """One check of the workspace as it is now. Never raises for a check that cannot run."""
        started_at = _now()
        known = isinstance(profile, str) and profile in PROFILES
        record: dict[str, Any] = {"base_sha": base_sha, "profile": profile if known else "invalid"}

        def report(outcome: str, output: str = "", **more: Any) -> CheckReport:
            done = CheckFinished.model_validate(
                {**record, "outcome": outcome, "started_at": started_at, "finished_at": _now(), **more})
            log.info("quick check %s", done.model_dump_json(exclude={"type", "schema_version"}))
            return CheckReport(done, output)

        if self._busy:
            return report("refused", reason="another check is running")
        self._busy = True
        try:
            files = await asyncio.to_thread(check_request, workspace, profile, changed_paths)
            record["paths"] = files
            await self._wait_for_runner()                # the reading comes last, so that it is fresh
            reading = await asyncio.to_thread(self._capacity)
            if (problem := capacity_problem(reading, time.monotonic())) is not None:
                raise CheckRefused(problem)
            if self._idle is None or self._idle[0].at_eof():
                raise CheckRefused("no check runner is available on the server")
            reader, writer = self._idle
            self._idle, self._running = None, True
            try:
                snapshot, answer = await asyncio.wait_for(
                    self._exchange(reader, writer, workspace, record["profile"], files),
                    self._seconds + TRANSFER_S)
            finally:
                writer.close()                         # a runner still at work stops when it sees this
                self._running = False
                self._quiet_until = time.monotonic() + SETTLE_S
        except CheckRefused as exc:
            return report("refused", reason=str(exc)[:300])
        except (OSError, EOFError, ValueError, TimeoutError) as exc:
            log.warning("a quick check got no result: %s", type(exc).__name__)
            return report("failed", reason="the check runner stopped without a result")
        finally:
            self._busy = False
        return self._read_answer(report, snapshot, answer)

    @staticmethod
    def _read_answer(report: Callable[..., CheckReport], snapshot: str, answer: dict[str, Any]) -> CheckReport:
        more: dict[str, Any] = {"snapshot_sha256": snapshot, "cpu_seconds": _number(answer.get("cpu_seconds"))}
        peak = _number(answer.get("peak_memory_bytes"))
        more["peak_memory_bytes"] = None if peak is None else int(peak)
        code, text = answer.get("exit_code"), answer.get("output")
        output = redact(_CONTROL.sub("", text[-OUTPUT_BYTES:])) if isinstance(text, str) else ""
        if answer.get("truncated") is True:
            output = "[only the end of the output is shown]\n" + output
        if answer.get("oom_killed") is True:
            more["reason"] = f"a process was stopped at the memory limit of {RUN_MEMORY_MB} MB"
        if answer.get("timed_out") is True:
            return report("timed_out", output, **{"reason": "the time limit was reached", **more})
        if type(code) is not int or not -255 <= code <= 255:
            return report("failed", output, **{"reason": "the check could not be started", **more})
        return report("finished", output, exit_code=code, **more)


CHECKS = QuickChecks()                   # this worker's one instance; refuses everything until started


async def start_quick_checks() -> None:
    """With the setting on, listen for the runner. A failure leaves the worker as it is without checks."""
    if not checks_enabled():
        return
    try:
        await CHECKS.start()
    except (OSError, RuntimeError):
        log.exception("quick checks are unavailable")
