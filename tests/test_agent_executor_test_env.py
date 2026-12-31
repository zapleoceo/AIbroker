"""Test packages of an executor project: what is asked for, one install per set, and a run that goes on without them."""
from __future__ import annotations

import asyncio
from asyncio import selector_events

import pytest

from aibroker.agent import executor_test_env as envs


@pytest.fixture
def db():
    """Nothing here needs the database."""
    yield


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "work" / "muai"
    (root / "app/shared/constraints").mkdir(parents=True)
    (root / "app/web").mkdir()
    (root / "app/shared/pyproject.toml").write_text(
        '[project]\nname = "vera-shared"\ndependencies = ["httpx>=0.27"]\n'
        '[project.optional-dependencies]\ndev = ["respx>=0.21"]\n')
    (root / "app/web/pyproject.toml").write_text(
        '[project]\nname = "vera-web"\ndependencies = ["vera_shared", "croniter==8.0.1", "uvicorn[standard]>=0.27",'
        ' "x @ https://example.org/x.whl"]\n[dependency-groups]\ndev = ["ruff>=0.3"]\n')
    (root / "app/shared/constraints/base.txt").write_text(
        "# pins\nhttpx==0.29.0  # why\n-r /etc/passwd\n--index-url https://example.org\n")
    return root


@pytest.fixture
def pip(monkeypatch):
    calls = []

    async def run(*argv, cwd):
        calls.append((argv, {f.name: f.read_text() for f in cwd.iterdir()}))
        if "venv" in argv:
            (cwd.parent / "venv/lib/python3.12/site-packages").mkdir(parents=True)

    monkeypatch.setattr(envs, "_run", run)
    return calls


def test_reads_every_pyproject_and_the_pins(workspace):
    wanted, pins = envs.read_requirements(workspace)
    assert wanted == ["aiosqlite", "croniter==8.0.1", "httpx>=0.27", "pytest", "pytest-asyncio", "respx>=0.21",
                      "ruff>=0.3", "uvicorn[standard]>=0.27"]
    assert pins == ["httpx==0.29.0"]


def test_uv_lock_pins_and_two_locks_that_disagree(workspace):
    (workspace / "uv.lock").write_text(
        '[[package]]\nname = "httpx"\nversion = "0.28.0"\n[[package]]\nname = "croniter"\nversion = "8.0.1"\n')
    assert envs.read_requirements(workspace)[1] == ["croniter==8.0.1"]


async def test_installs_once_and_again_only_for_other_requirements(workspace, tmp_path, pip):
    root = tmp_path / "envs"
    root.mkdir()
    first = await envs.prepare(workspace, "muai", root)
    assert await envs.prepare(workspace, "muai", root) == first and len(pip) == 2
    argv, files = pip[1]
    assert "--only-binary=:all:" in argv and "croniter==8.0.1" in files["wanted.txt"].splitlines()
    (workspace / "app/web/pyproject.toml").write_text('[project]\nname = "vera-web"\ndependencies = ["croniter>=9"]\n')
    kept = await envs.prepare(workspace, "muai", root, alone=lambda: False)
    assert len(list((root / "muai").iterdir())) == 2 and kept != first     # another run may use the first
    second, again = await asyncio.gather(*(envs.prepare(workspace, "muai", root) for _ in range(2)))
    assert second == again == kept
    assert second != first and len(pip) == 4
    assert list((second.parents[1]).glob("lib/python*/site-packages/aibroker_loop_fix.pth"))
    assert [p.name for p in (root / "muai").iterdir()] == [second.parents[2].name]


def test_the_loop_wakes_up_where_send_is_refused(monkeypatch):
    """The Codex sandbox: send() on the loop's own socket pair fails, write() works."""
    monkeypatch.setattr(selector_events.BaseSelectorEventLoop, "_write_to_self", lambda self: None)

    async def from_a_thread():
        await asyncio.wait_for(asyncio.to_thread(int), 2)

    loop = asyncio.SelectorEventLoop()
    try:
        exec(envs.LOOP_FIX, {})     # noqa: S102 - our own constant; monkeypatch puts the method back
        if hasattr(selector_events.socket, "AF_UNIX"):      # os.write takes no socket on Windows
            loop.run_until_complete(from_a_thread())
    finally:
        loop.close()


async def test_a_failed_install_leaves_the_run_without_packages_and_is_tried_again(
        workspace, tmp_path, monkeypatch, caplog):
    tried = []

    async def fail(*argv, cwd):
        tried.append(argv)
        raise RuntimeError("no such version")

    monkeypatch.setattr(envs, "_run", fail)
    (tmp_path / "envs").mkdir()
    assert await envs.prepare(workspace, "muai", tmp_path / "envs") is None
    assert await envs.prepare(workspace, "muai", tmp_path / "envs") is None
    assert len(tried) == 2 and "no such version" in caplog.text


async def test_a_real_child_reports_its_error(tmp_path):
    import sys
    with pytest.raises(RuntimeError, match="broken"):
        await envs._run(sys.executable, "-c", "import sys; sys.exit('broken')", cwd=tmp_path)


async def test_no_python_project_or_no_volume(workspace, tmp_path, pip):
    (tmp_path / "envs").mkdir()
    (tmp_path / "php").mkdir()
    assert await envs.prepare(tmp_path / "php", "php", tmp_path / "envs") is None
    assert await envs.prepare(workspace, "muai", tmp_path / "missing") is None
    assert pip == []


def test_the_prompt_names_the_interpreter_or_says_ci(tmp_path):
    import shlex
    assert f"{shlex.quote(str(tmp_path))} -m pytest" in envs.guidance(tmp_path)
    assert "only CI can run" in envs.guidance(None)


def test_test_guidance_serializes_and_deprioritizes_affected_tests(tmp_path):
    guidance = envs.guidance(tmp_path / "python")
    assert "flock --close /tmp/aibroker-executor-tests.lock nice -n 10 ionice -c 3" in guidance
    assert "env PYTEST_ADDOPTS=" in guidance
    assert "-o addopts= -p no:cacheprovider -p no:xdist" in guidance
    assert "scripts/affected_tests.py" in guidance
    assert "selection(changed, tests)" in guidance
    assert "one at a time" in guidance and "to completion" in guidance
    assert "full/broad suites belong to GitHub CI" in guidance
    assert "required tool is unavailable" in guidance


def test_test_interpreter_is_shell_quoted(tmp_path):
    python = tmp_path / "python with spaces"
    assert f"'{python}' -m pytest" in envs.guidance(python)


def test_guided_command_runs_with_low_priority_and_ignores_parallel_defaults(tmp_path):
    import os
    import shlex
    import shutil
    import subprocess
    import sys

    if os.name != "posix" or any(shutil.which(tool) is None for tool in ("flock", "nice", "ionice")):
        pytest.skip("Linux test scheduling tools unavailable")
    test = tmp_path / "test_priority.py"
    test.write_text("import os\ndef test_priority():\n    assert os.getpriority(os.PRIO_PROCESS, 0) >= 10\n")
    command = envs.guidance(sys.executable).split("`", 2)[1]
    command = command.replace("<one affected test file>", shlex.quote(str(test)))
    command = command.replace("/tmp/aibroker-executor-tests.lock", shlex.quote(str(tmp_path / "tests.lock")))
    result = subprocess.run(shlex.split(command), cwd=tmp_path, capture_output=True, text=True,
                            env={**os.environ, "PYTEST_ADDOPTS": "-n 8 --invalid-option"}, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout


def test_claude_guidance_leaves_tests_to_ci_without_a_shell(tmp_path):
    guidance = envs.guidance(tmp_path / "python", no_shell=True)
    assert "Claude has no shell" in guidance and "GitHub CI runs them" in guidance
    assert "offline in Docker with the locked project dependencies" in guidance
    assert "after checking the CI result" in guidance
    assert "No Postgres" in guidance
    assert "Composer" in guidance and "Node" in guidance
    assert "flock" not in guidance
