"""run_checks without a container: requests, capacity, the copy, the frames, the tool channel.

WHAT THIS PROVES: these tests run in every CI job, with the real runner code and real pytest/ruff
processes, but as ordinary processes. Isolation that needs the container (no network, process limit,
memory limit, kill of a process that left its session) is in test_quick_checks_container.py."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from pathlib import Path

import pytest
import yaml
from test_agent_claude_tool_turn import _INIT, _Adapter, _Process, _result

from aibroker.agent import checks_runner, claude_checks_turn, quick_checks
from aibroker.agent import events as ev
from aibroker.agent.adapter import AgentRunSpec
from aibroker.agent.quick_checks import CapacityReading, CheckRefused, QuickChecks
from aibroker.agent.real_cli import ClaudeCLI, SubprocessCLI, build_claude_argv
from aibroker.config import Settings, get_settings

pytestmark = pytest.mark.skipif(os.name != "posix", reason="descriptors and sockets of a POSIX system")
ROOT = Path(__file__).resolve().parent.parent
SHA = "a" * 40
MAIN = ("import runpy, sys; m = runpy.run_path(sys.argv[1]); "
        "sys.exit(m['main'](sys.argv[2], sys.argv[3], 0.0))")


def _room() -> CapacityReading:
    return CapacityReading(8000, 0, 0, time.monotonic())


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "ws"
    (root / "tests").mkdir(parents=True)
    (root / "src").mkdir()
    (root / "src" / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (root / "tests" / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n")
    return root


def _serve_in_thread(sock: Path, work: Path) -> None:
    """main() without what would change the test process itself (its dumpable flag and signals)."""
    conn, request = checks_runner._next_request(str(sock))
    with conn:
        try:
            result = checks_runner._serve(conn, request, str(work))
        except (OSError, ValueError) as exc:
            result = {"error": type(exc).__name__}
        with contextlib.suppress(OSError):
            conn.sendall(checks_runner.frame(json.dumps(result).encode()))


@pytest.fixture
async def service():
    """make(...) -> a started QuickChecks; `runner`: "thread", "process" (the shipped file alone) or None."""
    homes, services, processes = [], [], []

    async def make(capacity=_room, runner="thread", seconds=60.0) -> QuickChecks:
        home = Path(tempfile.mkdtemp(prefix="qc-"))         # short: a socket path has at most 107 bytes
        homes.append(home)
        (home / "work").mkdir()
        checks = QuickChecks(capacity, seconds=seconds, runner_wait_s=20.0 if runner else 0.2)
        await checks.start(home / "c.sock")
        services.append(checks)
        checks.home = home
        if runner == "thread":
            threading.Thread(target=_serve_in_thread, args=(home / "c.sock", home / "work"), daemon=True).start()
        elif runner == "process":
            checks.process = subprocess.Popen(
                [sys.executable, "-I", "-c", MAIN, checks_runner.__file__, str(home / "c.sock"),
                 str(home / "work")])
            processes.append(checks.process)
        return checks

    yield make
    for checks in services:
        await checks.stop()
    for process in processes:
        process.kill()
        process.wait()
    for home in homes:
        shutil.rmtree(home, ignore_errors=True)


def _run(checks: QuickChecks, project: Path, profile="unit", paths=("tests/test_calc.py",)):
    return checks.run(workspace=str(project), base_sha=SHA, profile=profile, changed_paths=list(paths))


def _tree(root: Path) -> dict[str, tuple[int, bytes]]:
    return {str(p.relative_to(root)): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else b"")
            for p in sorted(root.rglob("*"))}


# --- off by default ------------------------------------------------------------------------


async def test_off_by_default_nothing_listens_and_the_cli_starts_as_before(monkeypatch, tmp_path):
    assert Settings.model_fields["AGENT_QUICK_CHECKS_ENABLED"].default is False
    assert not quick_checks.checks_enabled()
    await quick_checks.start_quick_checks()
    assert quick_checks.CHECKS._server is None
    used = []

    async def plain(_self, run):
        used.append(run)
        yield ev.RunCompleted()

    monkeypatch.setattr(SubprocessCLI, "start", plain)
    run = _spec(tmp_path, checks_base_sha=None)
    assert [type(e) for e in [item async for item in ClaudeCLI().start(run)]] == [ev.RunCompleted]
    assert used == [run]
    assert "run_checks" not in " ".join(build_claude_argv(run)) and "mcp" not in " ".join(build_claude_argv(run)[7:])


async def test_only_the_claude_executor_worker_listens(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_QUICK_CHECKS_ENABLED", True)
    assert not quick_checks.checks_enabled()
    monkeypatch.setattr(quick_checks, "is_claude_executor_worker", lambda: True)
    assert quick_checks.checks_enabled()

    async def broken(*_a):
        raise RuntimeError("no volume")

    monkeypatch.setattr(quick_checks.CHECKS, "start", broken)
    await quick_checks.start_quick_checks()                 # the worker goes on without checks


# --- requests ------------------------------------------------------------------------------


@pytest.mark.parametrize("path", [
    "../x.py", "a/../../x.py", "/etc/x.py", "./a.py", "a//b.py", "", "a/", "~/x.py", "C:\\x.py", "a\\b.py",
    "-x.py", "--config=x.py", "a/-x.py", "@args.py", "a b.py", "a\n.py", "a\x00.py", "*.py", "a.py::test",
    "$(id).py", "a;id.py", "x" * 300 + ".py", "a.txt", 5, None])
def test_no_path_can_leave_the_project_or_become_an_option(path):
    with pytest.raises(ValueError):
        checks_runner.checked_paths("lint", [path])


@pytest.mark.parametrize("profile, paths", [
    ("shell", ["a.py"]), (None, ["a.py"]), (["unit"], ["a.py"]), ("lint", []), ("lint", "a.py"),
    ("lint", ["a.py"] * 21), ("unit", ["src/calc.py"]), ("unit", ["tests/conftest.py"])])
def test_only_the_fixed_profiles_with_their_files_are_taken(profile, paths):
    with pytest.raises(ValueError):
        checks_runner.check_command(profile, paths)


def test_a_command_line_is_fixed_and_only_file_names_are_added():
    python = sys.executable
    assert checks_runner.check_command("syntax", ["a.py", "a.py", "b/c.py"]) == [
        python, "-I", "-m", "py_compile", "./a.py", "./b/c.py"]
    assert checks_runner.check_command("lint", ["a.py"]) == [
        python, "-I", "-m", "ruff", "check", "--no-fix", "--no-cache", "./a.py"]
    assert checks_runner.check_command("unit", ["tests/test_a.py"]) == [
        python, "-m", "pytest", "-q", "--color=no", "-p", "no:cacheprovider", "./tests/test_a.py"]


def test_a_link_a_directory_and_a_missing_file_are_not_checked(project, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.py").write_text("SECRET = 1\n")
    (project / "file.py").symlink_to(outside / "x.py")
    (project / "dir").symlink_to(outside)
    (project / "inner.py").symlink_to("src/calc.py")
    (project / "real.py").mkdir()
    for path in ("file.py", "dir/x.py", "inner.py", "real.py", "missing.py", "src/calc.py/x.py"):
        with pytest.raises(CheckRefused):
            quick_checks.check_request(str(project), "lint", [path])
    assert quick_checks.check_request(str(project), "lint", ["src/calc.py"]) == ["src/calc.py"]


async def test_a_link_out_of_the_project_is_never_copied(project, service, tmp_path):
    (project / "leak").symlink_to(tmp_path)
    done = await _run(await service(), project)
    assert done.record.outcome == "refused" and "link" in done.record.reason


def test_the_copy_has_the_files_but_no_git_data_and_a_stable_digest(project):
    def digest():
        return hashlib.sha256(b"".join(quick_checks.pack_workspace(str(project)))).hexdigest()

    first = digest()
    (project / ".git").mkdir()
    (project / ".git" / "config").write_text("x")
    os.mkfifo(project / "pipe")
    (project / "src" / "calc.py").touch()
    assert digest() == first
    (project / "src" / "calc.py").write_text("changed = 1\n")
    assert digest() != first


async def test_a_project_over_the_size_limit_is_refused(project, service, monkeypatch):
    monkeypatch.setattr(quick_checks, "SNAPSHOT_BYTES", 4096)
    done = await _run(await service(), project)
    assert done.record.outcome == "refused" and "too large" in done.record.reason


# --- capacity ------------------------------------------------------------------------------


@pytest.mark.parametrize("reading, text", [
    (None, "missing"), (CapacityReading(8000, 0, 0, 94.9), "stale"), (CapacityReading(8000, 0, 0, 101.0), "stale"),
    (CapacityReading(2815, 0, 0, 100.0), "memory are free"), (CapacityReading(8000, 60, 0, 100.0), "swap"),
    (CapacityReading(8000, 0, 10, 100.0), "pressure"), (CapacityReading(2816, 59.9, 9.9, 100.0), None)])
def test_each_limit_refuses_and_just_inside_all_of_them_passes(reading, text):
    problem = quick_checks.capacity_problem(reading, 100.0)
    assert problem is None if text is None else text in problem


def test_the_readings_come_from_proc_and_any_missing_one_counts_as_none(tmp_path):
    mem, psi = tmp_path / "meminfo", tmp_path / "pressure" / "memory"
    psi.parent.mkdir()
    full = "MemTotal: 8388608 kB\nMemAvailable: 4194304 kB\nSwapTotal: 1000 kB\nSwapFree: 250 kB\n"
    some = "some avg10=1.50 avg60=0.00 avg300=0.00 total=1\nfull avg10=9.00 avg60=0.00 avg300=0.00 total=1\n"
    mem.write_text(full)
    assert quick_checks.read_capacity(tmp_path) is None               # no pressure file
    psi.write_text(some)
    reading = quick_checks.read_capacity(tmp_path)
    assert (reading.available_mb, reading.swap_used_percent, reading.pressure_percent) == (4096, 75, 1.5)
    mem.write_text(full.replace("SwapTotal: 1000", "SwapTotal: 0"))
    assert quick_checks.read_capacity(tmp_path).swap_used_percent == 0
    psi.write_text(some.replace("1.50", "nan"))
    assert quick_checks.read_capacity(tmp_path) is None
    psi.write_text(some)
    mem.write_text(full.replace("MemAvailable", "Other"))
    assert quick_checks.read_capacity(tmp_path) is None


@pytest.mark.parametrize("capacity, text", [
    (lambda: None, "missing"), (lambda: CapacityReading(8000, 0, 0, time.monotonic() - 60), "stale")])
async def test_without_capacity_nothing_starts_and_the_agent_is_sent_to_ci(project, service, capacity, text):
    checks = await service(capacity)
    done = await _run(checks, project)
    assert done.record.outcome == "refused" and text in done.record.reason
    assert done.record.exit_code is None and done.record.base_sha == SHA
    assert not any((checks.home / "work").iterdir())
    assert "GitHub CI" in claude_checks_turn.report_text(done)


async def test_without_a_runner_the_check_is_refused(project, service):
    done = await _run(await service(runner=None), project)
    assert done.record.outcome == "refused" and "no check runner" in done.record.reason


# --- runs ----------------------------------------------------------------------------------


async def test_a_unit_run_sees_the_edits_and_never_touches_the_workspace(project, service):
    (project / "src" / "calc.py").write_text("def add(a, b):\n    return a + b + 0\n")
    before = _tree(project)
    done = await _run(await service(), project)
    assert done.record.outcome == "finished" and done.record.exit_code == 0, done.output
    assert "1 passed" in done.output and _tree(project) == before
    record = done.record
    assert (record.base_sha, record.profile, record.paths) == (SHA, "unit", ["tests/test_calc.py"])
    assert len(record.snapshot_sha256) == 64 and record.started_at < record.finished_at


@pytest.mark.parametrize("profile, path, text, code, expected", [
    ("unit", "tests/test_calc.py", "def test_x():\n    assert 1 == 2\n", 1, "1 failed"),
    ("syntax", "src/calc.py", "def broken(:\n", 1, "SyntaxError"), ("syntax", "src/calc.py", "a = 1\n", 0, ""),
    ("lint", "src/calc.py", "import os\n", 1, "F401"), ("lint", "src/calc.py", "a = 1\n", 0, "passed")])
async def test_each_profile_reports_what_its_program_said(project, service, profile, path, text, code, expected):
    (project / path).write_text(text)
    done = await _run(await service(), project, profile, [path])
    assert (done.record.outcome, done.record.exit_code) == ("finished", code), done.output
    assert expected in done.output


async def test_a_check_sees_no_secret_and_cannot_open_the_runner(project, service, monkeypatch):
    """Runs in CI for real: the shipped file as a process of its own, started with a secret around."""
    monkeypatch.setenv("QC_SECRET", "synthetic")
    (project / "tests" / "test_calc.py").write_text(
        "import os\nimport pytest\n\n\n"
        "def test_env():\n"
        "    names = {n for n in os.environ if not n.startswith('PYTEST_')}\n"
        "    assert names == {'PATH', 'HOME', 'TMPDIR', 'LANG', 'PYTHONDONTWRITEBYTECODE', 'PYTHONPATH'}\n\n\n"
        "@pytest.mark.skipif(os.getuid() == 0, reason='root may open everything')\n"
        "@pytest.mark.parametrize('name', ['environ', 'mem', 'maps'])\n"
        "def test_parent(name):\n"
        "    with pytest.raises(PermissionError):\n"
        "        open(f'/proc/{os.getppid()}/{name}', 'rb').read(1)\n")
    done = await _run(await service(runner="process"), project)
    assert (done.record.outcome, done.record.exit_code) == ("finished", 0), done.output


async def _gone(pid: int) -> bool:
    for _ in range(100):
        with contextlib.suppress(OSError):
            if Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z":
                await asyncio.sleep(0.05)
                continue
        return True
    return False


SLOW = ("import os, subprocess, sys, time\n\n\ndef test_slow():\n"
        "    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'])\n"
        "    with open('pids.tmp', 'w') as f:\n        f.write(f'{os.getpid()} {child.pid}')\n"
        "    os.rename('pids.tmp', 'pids')\n    time.sleep(300)\n")


async def _pids(checks: QuickChecks) -> list[int]:
    for _ in range(400):
        with contextlib.suppress(OSError):
            return [int(p) for p in (checks.home / "work" / "pids").read_text().split()]
        await asyncio.sleep(0.05)
    raise AssertionError("the check did not start")


async def test_the_time_limit_ends_the_check_and_its_children(project, service):
    (project / "tests" / "test_calc.py").write_text(SLOW)
    checks = await service(runner="process", seconds=8.0)
    done = await _run(checks, project)
    assert done.record.outcome == "timed_out" and done.record.exit_code is None
    assert "time limit" in done.record.reason
    assert all([await _gone(pid) for pid in await _pids(checks)])


async def test_a_cancelled_run_stops_its_check(project, service):
    (project / "tests" / "test_calc.py").write_text(SLOW)
    checks = await service(runner="process")
    task = asyncio.create_task(_run(checks, project))
    pids = await _pids(checks)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert all([await _gone(pid) for pid in pids]) and not checks._busy


async def test_two_requests_at_once_start_one_check(project, service):
    checks = await service()
    first, second = await asyncio.gather(_run(checks, project), _run(checks, project))
    assert first.record.outcome == "finished"
    assert second.record.outcome == "refused" and "another check" in second.record.reason


async def test_long_output_is_cut_to_its_end(project, service):
    (project / "tests" / "test_calc.py").write_text(
        "def test_loud():\n    print('x' * 300000 + '\\x1b[31m')\n    assert False\n")
    done = await _run(await service(), project)
    assert done.record.exit_code == 1 and "1 failed" in done.output and "\x1b" not in done.output
    assert done.output.startswith("[only the end") and len(done.output) < checks_runner.OUTPUT_BYTES + 100


# --- an unfriendly runner ------------------------------------------------------------------


async def _caller(checks: QuickChecks, hello: dict | None = None):
    reader, writer = await asyncio.open_unix_connection(str(checks._path))
    writer.write(checks_runner.frame(json.dumps(hello or {"protocol": checks_runner.PROTOCOL}).encode()))
    return reader, writer


async def _hung_up(reader: asyncio.StreamReader) -> bool:
    with contextlib.suppress(ConnectionResetError):          # closed with our greeting still unread
        return await asyncio.wait_for(reader.read(), 5) == b""
    return True


@pytest.mark.parametrize("answer, outcome", [
    (b'{"exit_code": "0", "output": 5, "peak_memory_bytes": -1, "cpu_seconds": "NaN"}', "failed"),
    (b'{"exit_code": 0, "output": "a\\u0000b", "cpu_seconds": NaN}', "finished"),
    (b'{"error": "ValueError"}', "failed"), (b"[]", "failed"), (b"nonsense", "failed"), (None, "failed")])
async def test_the_answer_is_not_trusted(project, service, answer, outcome):
    checks = await service(runner=None)
    checks._runner_wait_s = 5.0
    reader, writer = await _caller(checks)

    async def play():
        while (size := int.from_bytes(await reader.readexactly(4), "big")) or not done_header:
            await reader.readexactly(size)
            done_header.append(1)
        if answer is not None:
            writer.write(checks_runner.frame(answer))
        writer.close()

    done_header: list[int] = []
    task = asyncio.create_task(play())
    done = await _run(checks, project)
    await task
    assert done.record.outcome == outcome and done.record.peak_memory_bytes is None
    assert done.record.cpu_seconds is None and "\x00" not in done.output


async def test_nobody_can_pose_as_the_runner_during_or_right_after_a_check(service):
    checks = await service(runner=None)
    for running, quiet in ((True, 0.0), (False, time.monotonic() + 60)):
        checks._running, checks._quiet_until = running, quiet
        reader, writer = await _caller(checks)
        assert await _hung_up(reader) and checks._idle is None
        writer.close()


async def test_a_runner_of_another_version_is_not_used(service):
    checks = await service(runner=None)
    reader, writer = await _caller(checks, {"protocol": 0})
    assert await _hung_up(reader) and checks._idle is None
    writer.close()


# --- the tool ------------------------------------------------------------------------------


def _spec(tmp_path, **more) -> AgentRunSpec:
    return AgentRunSpec(**{
        "run_id": 42, "capability": "agent:claude", "prompt": "Fix it", "workspace": str(tmp_path),
        "account_id": "claude-2", "model": "claude-sonnet-5-5", "checks_base_sha": SHA,
        "allowed_tools": ["Read(**)", "Edit(**)"], **more})


def test_the_command_line_gains_one_tool_and_loses_nothing(tmp_path):
    run = _spec(tmp_path)
    plain, argv = build_claude_argv(run, "claude", "/c"), claude_checks_turn.build_checks_argv(run, "claude", "/c")
    assert argv[:4] == ["claude", "-p", "--input-format", "stream-json"]
    assert "--allowedTools=Read(**),Edit(**),mcp__checks__run_checks" in argv and "--tools=Read,Edit" in argv
    assert {a for a in plain if not a.startswith("--allowedTools=")} < set(argv)
    config = json.loads(next(a for a in argv if a.startswith("--mcp-config="))[13:])
    assert config == {"mcpServers": {"checks": {"type": "sdk", "name": "checks"}}}
    without = claude_checks_turn.build_checks_argv(_spec(tmp_path, allowed_tools=[]), "claude")
    assert "--allowedTools=mcp__checks__run_checks" in without


async def _turn(monkeypatch, tmp_path, requests, **spec):
    """The CLI sends `requests` one after the other, then its result."""
    steps = [*requests, _result()]

    def react(message):
        if message["type"] == "control_request":
            return [{"type": "control_response", "response": {"subtype": "success",
                     "request_id": message["request_id"]}}, _INIT]
        return [steps.pop(0)] if steps else []

    process = _Process(react)

    async def spawn(*_argv, **_kwargs):
        return process

    monkeypatch.setattr("aibroker.agent.claude_checks_turn.asyncio.create_subprocess_exec", spawn)
    events = [e async for e in claude_checks_turn.run_checks_turn(_Adapter(), _spec(tmp_path, **spec))]
    replies = [m["response"]["response"]["mcp_response"] for m in process.stdin.sent
               if m["type"] == "control_response"]
    return events, replies


def _mcp(method, params=None, server="checks", mid=1):
    return {"type": "control_request", "request_id": f"r-{method}", "request": {
        "subtype": "mcp_message", "server_name": server,
        "message": {"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}}}}


async def test_the_tool_call_runs_a_check_and_leaves_a_record(monkeypatch, project, service):
    monkeypatch.setattr(claude_checks_turn, "CHECKS", await service())
    call = {"name": "run_checks", "arguments": {"profile": "unit", "changed_paths": ["tests/test_calc.py"]}}
    events, replies = await _turn(monkeypatch, project, [
        _mcp("initialize"), _mcp("notifications/initialized", mid=None), _mcp("tools/list"),
        _mcp("tools/call", call), _mcp("resources/list")])
    assert [t["name"] for t in replies[2]["result"]["tools"]] == ["run_checks"]
    answer = replies[3]["result"]
    assert not answer["isError"] and "1 passed" in answer["content"][0]["text"]
    assert SHA in answer["content"][0]["text"] and replies[4]["error"]["code"] == -32601
    records = [e for e in events if isinstance(e, ev.CheckFinished)]
    assert len(records) == 1 and records[0].exit_code == 0
    assert ev.parse_event(records[0].model_dump()) == records[0]
    assert isinstance(events[-1], ev.RunCompleted)


@pytest.mark.parametrize("params", [
    {"name": "Bash", "arguments": {"profile": "unit", "changed_paths": []}}, {"name": "run_checks"},
    {"name": "run_checks", "arguments": {"profile": "unit", "changed_paths": [], "args": "-x"}}])
async def test_another_tool_or_another_argument_is_not_run(monkeypatch, project, params):
    async def never(**_kwargs):
        raise AssertionError("must not run")

    monkeypatch.setattr(claude_checks_turn.CHECKS, "run", never)
    events, replies = await _turn(monkeypatch, project, [_mcp("tools/call", params)])
    assert replies[0]["result"]["isError"] and not any(isinstance(e, ev.CheckFinished) for e in events)


async def test_a_refused_check_is_an_error_with_the_way_to_ci(monkeypatch, project):
    call = {"name": "run_checks", "arguments": {"profile": "unit\x00", "changed_paths": ["../x.py"]}}
    events, replies = await _turn(monkeypatch, project, [_mcp("tools/call", call)])
    assert replies[0]["result"]["isError"] and "GitHub CI" in replies[0]["result"]["content"][0]["text"]
    record = next(e for e in events if isinstance(e, ev.CheckFinished))
    assert (record.outcome, record.profile, record.paths) == ("refused", "invalid", [])


async def test_any_other_request_of_the_cli_ends_the_run(monkeypatch, tmp_path):
    events, _ = await _turn(monkeypatch, tmp_path, [_mcp("tools/list", server="other")])
    assert events[-1].error_class == "client_tool_protocol"


# --- compose -------------------------------------------------------------------------------

COMPOSE = yaml.safe_load((ROOT / "docker-compose.executor-checks.yml").read_text(encoding="utf-8"))


def test_the_container_has_no_network_no_secret_and_the_agreed_limits():
    checks = COMPOSE["services"]["agent-checks"]
    assert checks["network_mode"] == "none" and checks["cap_drop"] == ["ALL"] and checks["read_only"] is True
    assert checks["security_opt"] == ["no-new-privileges:true"] and checks["init"] is False
    assert checks["volumes"] == ["agent_checks:/run/aibroker-agent-checks:ro"]
    assert not set(checks) & {"environment", "env_file", "networks", "ports", "privileged", "cap_add", "devices",
                              "secrets", "user", "group_add", "pid", "ipc", "depends_on"}
    memory = f"{quick_checks.RUN_MEMORY_MB}m"
    assert (checks["cpus"], checks["mem_limit"], checks["memswap_limit"]) == (1, memory, memory) == (1, "768m", "768m")
    assert checks["pids_limit"] == 128 and checks_runner.RUN_SECONDS == 90
    assert all("uid=10001" in mount and "size=" in mount for mount in checks["tmpfs"])


def test_the_worker_gets_one_setting_and_one_socket_volume_and_no_privilege():
    worker = COMPOSE["services"]["agent-worker-claude2"]
    assert worker == {"environment": {"AGENT_QUICK_CHECKS_ENABLED": "${AGENT_QUICK_CHECKS_ENABLED:-false}"},
                      "volumes": ["agent_checks:/run/aibroker-agent-checks"]}
    assert set(COMPOSE["services"]) == {"agent-worker-claude2", "agent-checks"}
    assert COMPOSE["services"]["agent-checks"]["profiles"] == ["agent-checks"]        # not the deploy's profile


def test_the_image_gets_one_file_and_the_tool_versions_of_the_lock_file():
    text = (ROOT / "infra" / "agent-checks" / "Dockerfile").read_text(encoding="utf-8")
    assert [line.split()[1] for line in text.splitlines() if line.startswith("COPY")] == [
        "src/aibroker/agent/checks_runner.py"]
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    versions = {p["name"]: p["version"] for p in lock["package"] if "version" in p}
    for name in ("pytest", "pytest-asyncio", "ruff"):
        assert f"{name}=={versions[name]}" in text
    assert "main" in runpy.run_path(checks_runner.__file__)               # it needs nothing of the package
