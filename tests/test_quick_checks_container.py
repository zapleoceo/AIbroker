"""Isolation of the agent-checks container against hostile test code, in real Docker.

WHERE IT RUNS: only in the workflow quick-checks.yml, which sets QUICK_CHECKS_DOCKER=1. Every other CI job
and `pytest` on a laptop skip this file. The service is started with exactly the settings of
docker-compose.executor-checks.yml; three things differ from the server: the base image comes from a mirror,
the socket directory is a read-only bind mount instead of a named volume, and the worker's uid is the one
these tests run with (the runner takes it from the directory's owner, 10001 on the server).
NOT TESTED ANYWHERE: the server's own kernel, Docker version and AppArmor, and a kernel exploit."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest
import yaml

from aibroker.agent.checks_runner import CHECK_UID, PROTOCOL, SOCKET_PATH, frame
from aibroker.agent.checks_snapshot import TrackedFile
from aibroker.agent.quick_checks import CapacityReading, CheckReport, QuickChecks

pytestmark = pytest.mark.skipif(os.environ.get("QUICK_CHECKS_DOCKER") != "1",
                                reason="needs Docker; runs in quick-checks.yml")
ROOT = Path(__file__).resolve().parent.parent
NAME = "aibroker-agent-checks"
TEST = "tests/test_hostile.py"


def _docker(*args: str) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=600)
    assert done.returncode == 0, done.stdout[-2000:] + done.stderr[-4000:]
    return done.stdout


@pytest.fixture(scope="module")
def home():
    path = Path(tempfile.mkdtemp(prefix="qc-"))
    (path / "socket").mkdir(mode=0o700)
    service = yaml.safe_load((ROOT / "docker-compose.executor-checks.yml").read_text())["services"]["agent-checks"]
    service["build"]["context"] = str(ROOT)
    service["build"]["args"] = {"BASE_IMAGE": "mirror.gcr.io/library/python:3.12-slim"}
    target = service["volumes"][0].split(":", 1)[1]
    service["volumes"] = [f"{path}/socket:{target}"]
    file = path / "compose.yml"
    file.write_text(yaml.safe_dump({"services": {"agent-checks": service}}))
    compose = ("compose", "-p", "quick-checks-test", "-f", str(file), "--profile", "agent-checks")
    _docker(*compose, "up", "-d", "--build")
    yield path
    print(_docker("logs", "--tail", "50", NAME))
    _docker(*compose, "down", "--timeout", "2")
    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
async def check(home, tmp_path):
    """check(source) runs `source` as a unit check in the container."""
    async def tracked(_run_id):
        return "b" * 40, {TEST: TrackedFile("100644", "0" * 40)}

    checks = QuickChecks(lambda: CapacityReading(8000, 0, 0, time.monotonic()), tracked=tracked,
                         runner_wait_s=60.0)
    await checks.start(home / "socket" / "checks.sock")

    async def run(source: str, seconds: float = 60.0) -> CheckReport:
        checks._seconds = seconds
        workspace = tmp_path / "ws"
        (workspace / "tests").mkdir(parents=True, exist_ok=True)
        (workspace / TEST).write_text(source)
        return await checks.run(workspace=str(workspace), run_id=1, base_sha="b" * 40, profile="unit",
                                changed_paths=[TEST])

    run.worker = checks
    yield run
    await checks.stop()


async def _processes() -> list[str]:
    """What runs in the container, seen from the host. It may be restarting just now."""
    for _ in range(60):
        done = subprocess.run(["docker", "top", NAME, "-eo", "pid,args"], capture_output=True, text=True)
        if done.returncode == 0:
            return done.stdout.splitlines()[1:]
        await asyncio.sleep(0.5)
    raise AssertionError("the container did not come back")


def _passed(done: CheckReport) -> None:
    assert (done.record.outcome, done.record.exit_code) == ("finished", 0), (done.record, done.output)


async def test_a_check_runs_and_its_cost_is_measured(check):
    done = await check("def test_ok():\n    assert sum(range(3_000_000)) > 0\n")
    _passed(done)
    assert 0 < done.record.cpu_seconds < 60 and 1_000_000 < done.record.peak_memory_bytes <= 768 * 1024**2


async def test_there_is_no_network(check):
    _passed(await check('''
import os, socket
import pytest

def test_only_loopback():
    assert os.listdir("/sys/class/net") == ["lo"]

@pytest.mark.parametrize("address", [("1.1.1.1", 443), ("172.17.0.1", 22), ("169.254.169.254", 80)])
def test_connect(address):
    with pytest.raises(OSError):
        socket.create_connection(address, timeout=5)

def test_dns():
    with pytest.raises(OSError):
        socket.getaddrinfo("github.com", 443)
'''))


async def test_there_is_no_secret_no_privilege_and_nothing_to_write(check):
    _passed(await check('''
import ctypes, os, pathlib, socket
import pytest

def test_environment():
    names = {n for n in os.environ if not n.startswith("PYTEST_")}
    assert names == {"PATH", "HOME", "TMPDIR", "LANG", "PYTHONDONTWRITEBYTECODE", "PYTHONPATH"}

def test_status():
    status = dict(l.split(":", 1) for l in pathlib.Path("/proc/self/status").read_text().splitlines())
    assert {int(status[n], 16) for n in ("CapInh", "CapPrm", "CapEff", "CapAmb")} == {0}
    assert int(status["CapBnd"], 16) == 0b11000000                  # SETGID and SETUID, out of reach
    assert status["NoNewPrivs"].strip() == "1" and status["Seccomp"].strip() == "2"
    assert os.getresuid() == os.getresgid() == (10002, 10002, 10002) and os.getgroups() in ([], [10002])

@pytest.mark.parametrize("uid", [0, 1000, 1001, 10001])
def test_no_other_user(uid):
    for change in (os.setuid, os.seteuid, os.setgid, os.setegid):
        with pytest.raises(PermissionError):
            change(uid)
    with pytest.raises(PermissionError):
        os.setgroups([uid])

def test_mounts():
    assert not pathlib.Path("/var/run/docker.sock").exists() and not pathlib.Path("/run/secrets").exists()
    with pytest.raises(PermissionError):
        os.listdir("/run/aibroker-agent-checks")

@pytest.mark.parametrize("place", ["/", "/opt/agent-checks", "/etc", "/usr", "/run/aibroker-agent-checks"])
def test_read_only(place):
    with pytest.raises(OSError):
        open(place + "/x", "w")

def test_no_new_namespace():
    assert ctypes.CDLL(None, use_errno=True).unshare(0x10000000) == -1

def test_the_worker_cannot_be_reached():
    for _ in range(20):
        with pytest.raises(PermissionError):
            socket.socket(socket.AF_UNIX).connect("/run/aibroker-agent-checks/checks.sock")

def test_no_descriptor_was_inherited():
    kinds = {n: os.readlink("/proc/self/fd/" + n) for n in os.listdir("/proc/self/fd")
             if os.path.exists("/proc/self/fd/" + n)}
    assert not [n for n, target in kinds.items() if target.startswith("socket:")]
'''))
    assert not check.worker._intruded


# --- the control channel ---------------------------------------------------------------------

SLOW = "import time\n\ndef test_slow():\n    time.sleep(300)\n"
CALL = """
import socket, sys
s = socket.socket(socket.AF_UNIX)
s.settimeout(15)
try:
    s.connect(sys.argv[1])
    s.sendall(bytes.fromhex(sys.argv[2]))
    print("closed" if s.recv(1) == b"" else "served")
except ConnectionResetError:
    print("closed")
except PermissionError:
    print("denied")
"""


async def _call_as(uid: int) -> str:
    """Another process of the container, as user `uid`, says hello to the worker as the runner does."""
    hello = frame(json.dumps({"protocol": PROTOCOL}).encode()).hex()
    return (await asyncio.to_thread(_docker, "exec", "-u", f"{uid}:{uid}", NAME, "python", "-I", "-c", CALL,
                                    SOCKET_PATH, hello)).strip()


async def _until(condition) -> None:
    for _ in range(900):
        if condition():
            return
        await asyncio.sleep(0.1)
    raise AssertionError("it did not happen")


async def test_the_user_of_the_check_never_reaches_the_worker(check):
    """A process of the check's user that somehow outlived its check: while the runner waits, and during
    the next check. The kernel stops it at the directory, so the worker does not even see it."""
    await _until(check.worker._has_runner)
    assert await _call_as(CHECK_UID) == "denied"
    task = asyncio.create_task(check(SLOW, seconds=8.0))
    await _until(lambda: check.worker._running)
    assert await _call_as(CHECK_UID) == "denied"
    done = await task
    assert done.record.outcome == "timed_out" and not check.worker._intruded
    _passed(await check("def test_next():\n    assert True\n"))


async def test_a_child_that_keeps_calling_is_denied_and_gone_after_the_time_limit(check):
    done = await check('''
import os, socket, time

def test_call():
    if os.fork() == 0:
        os.setsid()
        while True:
            try:
                socket.socket(socket.AF_UNIX).connect("/run/aibroker-agent-checks/checks.sock")
                open("/tmp/reached", "w").close()
            except PermissionError:
                time.sleep(0.01)
    time.sleep(2)
    assert not os.path.exists("/tmp/reached")
    time.sleep(300)
''', seconds=10.0)
    assert done.record.outcome == "timed_out" and not check.worker._intruded
    assert len(await _processes()) == 1
    _passed(await check("def test_next():\n    assert True\n"))


async def test_a_second_connection_with_the_right_user_ends_the_check_without_a_result(check):
    """The worst case: something in the container does have the worker's uid."""
    task = asyncio.create_task(check(SLOW))
    await _until(lambda: check.worker._running)
    assert await _call_as(os.getuid()) == "closed"
    done = await asyncio.wait_for(task, 30)
    assert done.record.outcome == "failed" and done.record.exit_code is None and done.output == ""
    assert "another connection" in done.record.reason
    _passed(await check("def test_next():\n    assert True\n"))


async def test_two_waiting_connections_are_both_dropped(check):
    await _until(check.worker._has_runner)
    first = check.worker._idle
    assert await _call_as(os.getuid()) == "closed"
    assert check.worker._idle is not first and first[0].at_eof()
    _passed(await check("def test_next():\n    assert True\n"))


async def test_a_restart_ends_the_check_and_the_old_connection(check):
    await _until(check.worker._has_runner)
    old = check.worker._idle
    await asyncio.to_thread(_docker, "restart", "-t", "0", NAME)
    await _until(lambda: old[0].at_eof())
    task = asyncio.create_task(check(SLOW))
    await _until(lambda: check.worker._running)
    await asyncio.to_thread(_docker, "restart", "-t", "0", NAME)
    done = await asyncio.wait_for(task, 30)
    assert done.record.outcome == "failed" and done.record.exit_code is None
    _passed(await check("def test_next():\n    assert True\n"))


async def test_the_runner_cannot_be_killed_stopped_or_read(check):
    _passed(await check('''
import ctypes, os, signal, time
import pytest

def test_signals():
    for number in (signal.SIGKILL, signal.SIGSTOP, signal.SIGTERM):
        with pytest.raises(PermissionError):
            os.kill(1, number)
    time.sleep(1)
    state = open("/proc/1/stat").read().rsplit(")", 1)[1].split()[0]
    assert state in "SR"

@pytest.mark.parametrize("name", ["mem", "environ", "maps"])
def test_proc(name):
    with pytest.raises(PermissionError):
        open("/proc/1/" + name, "rb").read(1)

def test_its_descriptors_are_hidden():
    with pytest.raises(PermissionError):
        os.listdir("/proc/1/fd")

def test_ptrace():
    assert ctypes.CDLL(None, use_errno=True).ptrace(16, 1, 0, 0) == -1
'''))


async def test_a_fork_bomb_stops_at_the_process_limit(check):
    done = await check('''
import os, time

def test_bomb():
    count = 0
    try:
        while count < 5000:
            if os.fork() == 0:
                time.sleep(300)
                os._exit(0)
            count += 1
    except OSError:
        pass
    assert 50 < count < 128
''')
    _passed(done)
    _passed(await check("def test_next():\n    assert True\n"))


async def test_the_time_limit_kills_a_process_that_left_its_session_and_the_next_check_is_clean(check):
    done = await check('''
import os, signal, time

def test_escape():
    if os.fork() == 0:
        os.setsid()
        if os.fork() == 0:
            for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
                signal.signal(number, signal.SIG_IGN)
            open("/tmp/survivor", "w").write("x")
            time.sleep(300)
        os._exit(0)
    time.sleep(300)
''', seconds=10.0)
    assert done.record.outcome == "timed_out" and done.record.exit_code is None
    processes = await _processes()
    assert len(processes) == 1 and "checks_runner.py" in processes[0], processes
    _passed(await check('''
import os

def test_clean():
    assert not os.path.exists("/tmp/survivor")
    others = {int(p) for p in os.listdir("/proc") if p.isdigit()} - {1, os.getpid()}
    assert not others
'''))


async def test_a_memory_hog_dies_and_the_runner_answers(check):
    done = await check("def test_hog():\n    data = [bytearray(1 << 20) for _ in range(4096)]\n    assert data\n")
    assert done.record.outcome == "finished" and done.record.exit_code != 0
    assert "memory limit" in done.record.reason and done.record.peak_memory_bytes <= 768 * 1024**2
