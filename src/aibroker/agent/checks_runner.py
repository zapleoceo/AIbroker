"""PID 1 of the agent-checks container: runs ONE quick check in a copy of the project, then exits.

The code under test is written by an agent and is treated as hostile. The container is the outer boundary
(docker-compose.executor-checks.yml): no network, no secrets, read-only root. Inside it the kernel keeps
the check away from the control channel: this process (uid 0 with SETUID and SETGID only) holds the one
connection to the worker, and the check runs as CHECK_UID, without any capability, which can neither enter
the directory of the socket nor signal, trace or read this process. As PID 1 it kills every other process
before it answers, and its exit ends the container with all its files.

Standard library only: the image gets this one file and nothing else of the broker. The worker's side
(agent/quick_checks.py) imports the limits, the path rules and the frame format from here."""
from __future__ import annotations

import contextlib
import ctypes
import json
import os
import re
import select
import signal
import socket
import struct
import subprocess
import sys
import tarfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

PROTOCOL = 2                          # raised with every change of the channel: old and new never mix
SOCKET_PATH = "/run/aibroker-agent-checks/checks.sock"
WORK_DIR = "/work"
CHECK_UID = 10002                     # the code under test; no other container or file of ours uses it
RUN_SECONDS = 90.0
OUTPUT_BYTES = 16 * 1024              # the end of the output: that is where the summary is
SNAPSHOT_BYTES = 128 * 1024 * 1024    # the copy lives in memory and counts against the container's limit
SNAPSHOT_ENTRIES = 20_000
FRAME_BYTES = 1024 * 1024
CALL_LIMIT_S = 180.0                  # the longest a whole call takes, waiting for the runner included
MAX_PATHS = 20
MAX_PATH_CHARS = 200
FILE_BYTES = 64 * 1024 * 1024         # the largest file a check may write
MIN_LIFE_S = 10.5                     # Docker doubles its restart pause for a container that lived under 10 s
PR_SET_DUMPABLE = 4
PROFILES = ("syntax", "lint", "unit")
CGROUP = Path("/sys/fs/cgroup")

# No blank, no glob, no `@file`, no `::`; a part never starts with "-", so it cannot become an option.
_PART = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_.+-]*")


def checked_paths(profile: object, paths: object) -> list[str]:
    """The paths of a request, or ValueError with a reason the agent can act on. Text only: whether a path
    is a regular file inside the workspace is checked where the workspace is (quick_checks.py)."""
    if profile not in PROFILES:
        raise ValueError(f"unknown profile; use one of: {', '.join(PROFILES)}")
    if not isinstance(paths, list) or not 1 <= len(paths) <= MAX_PATHS:
        raise ValueError(f"changed_paths must list 1 to {MAX_PATHS} files")
    for path in paths:
        parts = path.split("/") if isinstance(path, str) else []
        if (not parts or len(path) > MAX_PATH_CHARS
                or not all(_PART.fullmatch(p) and p not in (".", "..") for p in parts)):
            raise ValueError("every path must be relative to the project, without '..', blanks, "
                             "wildcards or a leading '-'")
        if not path.endswith(".py"):
            raise ValueError("quick checks take .py files only")
        if profile == "unit" and not (parts[-1].startswith("test_") or parts[-1].endswith("_test.py")):
            raise ValueError("the unit profile takes test files only (test_*.py or *_test.py)")
    return list(dict.fromkeys(paths))


def check_command(profile: str, paths: list[str]) -> list[str]:
    """The whole command line of a profile. The request adds file names and nothing else."""
    files = ["./" + path for path in checked_paths(profile, paths)]
    if profile == "syntax":
        return [sys.executable, "-I", "-m", "py_compile", *files]
    if profile == "lint":
        return [sys.executable, "-I", "-m", "ruff", "check", "--no-fix", "--no-cache", *files]
    return [sys.executable, "-m", "pytest", "-q", "--color=no", "-p", "no:cacheprovider", *files]


def check_env(work: str) -> dict[str, str]:
    """All variables a check sees. Nothing is taken over from this process."""
    return {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/tmp", "TMPDIR": "/tmp", "LANG": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": f"{work}/src:{work}"}


# --- frames: 4 bytes of length, then the bytes; an empty frame ends the copy of the project ------------


def _exactly(conn: socket.socket, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = conn.recv(min(65536, size - len(data)))
        if not chunk:
            raise ConnectionError("the worker closed the connection")
        data += chunk
    return bytes(data)


def read_frame(conn: socket.socket) -> bytes:
    size: int = struct.unpack("!I", _exactly(conn, 4))[0]
    if size > FRAME_BYTES:
        raise ValueError("oversize frame")
    return _exactly(conn, size)


def frame(payload: bytes) -> bytes:
    return struct.pack("!I", len(payload)) + payload


class _TarFrames:
    """The frames of the project copy as the file object tarfile reads."""

    def __init__(self, conn: socket.socket) -> None:
        self.conn = conn
        self.buffer = bytearray()
        self.left = SNAPSHOT_BYTES
        self.done = False

    def _more(self) -> None:
        data = read_frame(self.conn)
        self.done = not data
        self.left -= len(data)
        if self.left < 0:
            raise ValueError("the project copy is too large")
        self.buffer += data

    def read(self, size: int) -> bytes:
        while not self.done and len(self.buffer) < size:
            self._more()
        out = bytes(self.buffer[:size])
        del self.buffer[:size]
        return out

    def finish(self) -> None:
        while not self.done:
            self._more()
            self.buffer.clear()


def _unpack(conn: socket.socket, work: str) -> None:
    source = _TarFrames(conn)
    with tarfile.open(fileobj=source, mode="r|") as tar:            # type: ignore[call-overload]
        for count, member in enumerate(tar):
            if count >= SNAPSHOT_ENTRIES or not (member.isreg() or member.isdir() or member.issym()):
                raise ValueError("the project copy has too many or unexpected entries")
            tar.extract(member, work, filter="data")                # refuses anything outside `work`
    source.finish()


# --- the two users of the container ---------------------------------------------------------------------


@contextlib.contextmanager
def _as_user(uid: int) -> Iterator[None]:
    """PID 1 acts as `uid` for file access and signals, then as itself again. Used only while no code under
    test runs, or to kill it. Without the container (unit tests) there is one user and nothing changes."""
    if os.getpid() != 1:
        yield
        return
    os.setegid(uid)
    os.seteuid(uid)
    try:
        yield
    finally:
        os.seteuid(0)
        os.setegid(0)


def _worker_uid(path: str) -> int:
    """The owner of the socket's directory. Refuses a directory that the check could enter."""
    info = os.stat(os.path.dirname(path))
    if info.st_mode & 0o077 or info.st_uid in (0, CHECK_UID) or info.st_gid == CHECK_UID:
        raise PermissionError("the socket's directory is not private to the worker")
    return info.st_uid


# --- the run ------------------------------------------------------------------------------------------


def _child_setup(work: str, hidden: str) -> Callable[[], None]:
    """What the child does before it becomes the check. An error here means that no check starts. No
    RLIMIT_NPROC: it counts the uid on the whole host, so pids_limit of the container does that job."""
    # not on Windows, where the worker modules are only imported
    import resource

    def apply() -> None:
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        resource.setrlimit(resource.RLIMIT_FSIZE, (FILE_BYTES, FILE_BYTES))
        with contextlib.suppress(OSError), open("/proc/self/oom_score_adj", "w", encoding="ascii") as score:
            score.write("1000")                # out of memory: the check dies, not PID 1
        if hidden:
            os.setgroups([])
            os.setresgid(CHECK_UID, CHECK_UID, CHECK_UID)
            os.setresuid(CHECK_UID, CHECK_UID, CHECK_UID)       # for good: every capability is gone too
            if os.getresuid() != (CHECK_UID,) * 3 or os.getresgid() != (CHECK_UID,) * 3:
                raise PermissionError("the user did not change")
            try:
                os.stat(hidden)
            except PermissionError:
                pass
            else:
                raise PermissionError("the check could reach the worker's socket")
        os.chdir(work)

    return apply


def _kill_all(child: subprocess.Popen[bytes]) -> None:
    """As PID 1: every process of the check, whatever session or group it moved to; it cannot leave its
    user. Elsewhere (unit tests) only the check's own process group."""
    if os.getpid() != 1:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(child.pid, signal.SIGKILL)
        child.wait()
        return
    for _ in range(100):
        with contextlib.suppress(ProcessLookupError, PermissionError), _as_user(CHECK_UID):
            os.kill(-1, signal.SIGKILL)
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            return                             # no process is left
        time.sleep(0.02)
    raise OSError("a process of the check is still there")      # no result; the exit of PID 1 ends it


def run_command(argv: list[str], work: str, seconds: float,
                caller: socket.socket | None = None, hidden: str = "") -> dict[str, Any]:
    """Run it until it ends, the time is up or the caller hangs up; then nothing of it is alive. `hidden`
    is the socket path the check must not reach. Descriptors other than 0, 1 and 2 are closed for it."""
    read_end, write_end = os.pipe()
    child = subprocess.Popen(argv, env=check_env(work), stdin=subprocess.DEVNULL,
                             stdout=write_end, stderr=write_end, start_new_session=True, close_fds=True,
                             preexec_fn=_child_setup(work, hidden))
    os.close(write_end)
    os.set_blocking(read_end, False)
    output, total = bytearray(), 0
    watched: list[Any] = [read_end] + ([caller] if caller is not None else [])
    deadline = time.monotonic() + seconds
    code: int | None = None
    timed_out = False

    def take() -> bool:
        """One portion of output; False when there is none now."""
        nonlocal total
        try:
            data = os.read(read_end, 65536)
        except BlockingIOError:
            return False
        if not data:
            if read_end in watched:
                watched.remove(read_end)
            return False
        total += len(data)
        output.extend(data)
        del output[:-OUTPUT_BYTES]
        return True

    try:
        while (code := child.poll()) is None:
            left = deadline - time.monotonic()
            if left <= 0:
                timed_out = True
                break
            ready = select.select(watched, [], [], min(left, 0.1))[0]
            if caller is not None and caller in ready:      # nothing more is due: it hung up
                raise ConnectionError("the worker closed the connection")
            if read_end in ready:
                take()
    finally:
        _kill_all(child)
        for _ in range(32):                    # what is still in the pipe; it holds 64 KiB
            if not take():
                break
        os.close(read_end)
    return {"exit_code": code, "timed_out": timed_out, "truncated": total > len(output),
            "output": output.decode("utf-8", "replace")}


def _cgroup_number(name: str, key: str = "") -> int | None:
    """One number of this container's own cgroup (v2); None where it cannot be read."""
    try:
        text = (CGROUP / name).read_text("ascii")
        return int(text if not key else dict(line.split() for line in text.splitlines())[key])
    except (OSError, ValueError, KeyError):
        return None


def _serve(conn: socket.socket, request: dict[str, Any], work: str, hidden: str = "") -> dict[str, Any]:
    if request.get("protocol") != PROTOCOL:
        raise ValueError("the worker speaks another protocol version")
    argv = check_command(request["profile"], request["paths"])
    seconds = min(max(float(request["seconds"]), 0.1), RUN_SECONDS)
    with _as_user(CHECK_UID):                  # the files belong to the check; nothing of it runs yet
        _unpack(conn, work)
    cpu = _cgroup_number("cpu.stat", "usage_usec")
    result = run_command(argv, work, seconds, conn, hidden)
    cpu_after = _cgroup_number("cpu.stat", "usage_usec")
    result["cpu_seconds"] = None if cpu is None or cpu_after is None else (cpu_after - cpu) / 1e6
    result["peak_memory_bytes"] = _cgroup_number("memory.peak")
    result["oom_killed"] = bool(_cgroup_number("memory.events", "oom_kill"))
    return result


def _next_request(path: str) -> tuple[socket.socket, dict[str, Any]]:
    """Wait for the worker, then for its request. A worker that restarts or is busy closes the
    connection: then this starts over. Only trusted code runs in the container up to here."""
    uid = _worker_uid(path) if os.getpid() == 1 else -1
    while True:
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            with _as_user(uid):                # the worker checks the user of its peer (SO_PEERCRED)
                conn.connect(path)
            conn.sendall(frame(json.dumps({"protocol": PROTOCOL}).encode()))
            request = json.loads(read_frame(conn))
            conn.settimeout(30.0)
            return conn, request
        except OSError:
            conn.close()
            time.sleep(1.0)


def main(path: str = SOCKET_PATH, work: str = WORK_DIR, min_life_s: float = MIN_LIFE_S) -> int:
    started = time.monotonic()
    # PR_SET_DUMPABLE 0: processes of the same uid can neither trace this one nor open its /proc files
    if ctypes.CDLL(None, use_errno=True).prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        return 1
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))       # PID 1 has no default action
    with _as_user(CHECK_UID):                                   # without the two capabilities: stop here
        pass
    conn, request = _next_request(path)
    try:
        result = _serve(conn, request, work, path if os.getpid() == 1 else "")
    except (OSError, ValueError, KeyError, TypeError, tarfile.TarError, subprocess.SubprocessError) as exc:
        result = {"error": type(exc).__name__}
    with contextlib.suppress(OSError):
        conn.sendall(frame(json.dumps(result).encode()))
    conn.close()
    time.sleep(max(0.0, min_life_s - (time.monotonic() - started)))
    return 0


if __name__ == "__main__":  # pragma: no cover - the container's entry point
    sys.exit(main())
