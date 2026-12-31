"""Test packages of an executor project, installed by the worker before the run (the sandbox writes only in the run workspace).

Ready wheels are only unpacked, nothing of them is started here (SOURCE_ONLY is the exception): their code first runs inside the sandbox
(docs/agent-runs.md, "Tests in a Codex run"). One directory per set of requirements, so a run installs only
what changed. A failed install never stops the run: the prompt then says that the tests go to CI."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import re
import shlex
import shutil
import sys
import tomllib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

ENV_ROOT = Path("/opt/aibroker-test-envs")
INSTALL_S = 600
MAX_DEPTH = 4
# What the worker image itself offers a run (infra/agent-worker/Dockerfile).
BASE = ("pytest", "pytest-asyncio", "aiosqlite")
# Published as source only (telethon needs it). Its setup.py is the one package code that runs in the worker.
SOURCE_ONLY = "pyaes"
# The Codex sandbox refuses send(), even inside one process. asyncio wakes its loop from another thread with it and
# ignores the error, so every test with aiosqlite or asyncio.to_thread waited for ever. write() is allowed.
LOOP_FIX = '''import os
from asyncio import selector_events


def _write_to_self(self):
    if self._csock is not None:
        try:
            os.write(self._csock.fileno(), b"\\0")
        except OSError:
            pass


selector_events.BaseSelectorEventLoop._write_to_self = _write_to_self
'''
SKIP_DIRS = {"node_modules", "tests", "docs"}
# A plain name with versions, extras and a marker: no option, path or URL gets through to pip.
_REQUIREMENT = re.compile(r"[A-Za-z0-9][\w.-]*\s*(\[[\w.,\s-]*\])?\s*([<>=!~][^@/\\]*)?(;[^@/\\]*)?\Z")


_INSTALLING: dict[str, asyncio.Lock] = {}      # two runs of one project may need the same new set


def _files(root: Path, depth: int = 0) -> Iterator[Path]:
    for path in sorted(root.iterdir()):
        if path.is_symlink() or path.name.startswith("."):
            continue
        if path.is_dir():
            if depth < MAX_DEPTH and path.name not in SKIP_DIRS:
                yield from _files(path, depth + 1)
        elif (path.name in ("pyproject.toml", "uv.lock")
              or path.suffix == ".txt" and ("constraints" in path.name or path.parent.name == "constraints")):
            yield path


def _name(requirement: str) -> str:
    return re.sub(r"[-_.]+", "-", re.split(r"[^\w.-]", requirement.strip(), maxsplit=1)[0]).lower()


def _declared(data: dict[str, Any]) -> Iterator[str]:
    project = data.get("project", {})
    groups = (project.get("dependencies", []), *project.get("optional-dependencies", {}).values(),
              *data.get("dependency-groups", {}).values())
    for group in groups:
        yield from (item.strip() for item in group if isinstance(item, str))


def read_requirements(workspace: Path) -> tuple[list[str], list[str]]:
    """(what the project's pyproject files ask for, the versions its locks and constraint files pin)."""
    wanted: set[str] = set()
    pins: dict[str, set[str]] = {}
    own: set[str] = set()
    for path in _files(workspace):
        text = path.read_text(encoding="utf-8")
        if path.name == "pyproject.toml":
            data = tomllib.loads(text)
            own.add(_name(data.get("project", {}).get("name", "")))
            wanted.update(_declared(data))
            continue
        lines = ([f"{p['name']}=={p['version']}" for p in tomllib.loads(text).get("package", []) if "version" in p]
                 if path.name == "uv.lock" else [line.split("#")[0].strip() for line in text.splitlines()])
        for line in lines:
            if _REQUIREMENT.match(line):
                pins.setdefault(_name(line), set()).add(line)
    if not wanted:
        return [], []
    wanted = {item for item in wanted if _REQUIREMENT.match(item) and _name(item) not in own} | set(BASE)
    # Two locks of one repository may disagree: then pip chooses.
    return sorted(wanted), sorted(line for lines in pins.values() if len(lines) == 1 for line in lines)


async def _run(*argv: str, cwd: Path) -> None:
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=cwd, env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(cwd), "TMPDIR": str(cwd)},
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), INSTALL_S)
    finally:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
    if proc.returncode:
        raise RuntimeError(out.decode(errors="replace")[-1500:])


async def _install(target: Path, wanted: list[str], pins: list[str]) -> None:
    await asyncio.to_thread(shutil.rmtree, target, ignore_errors=True)
    scratch = target / "tmp"
    scratch.mkdir(parents=True)
    (scratch / "wanted.txt").write_text("\n".join(wanted), encoding="utf-8")
    (scratch / "pins.txt").write_text("\n".join(pins), encoding="utf-8")
    await _run(sys.executable, "-I", "-m", "venv", "--without-pip", str(target / "venv"), cwd=scratch)
    [site] = (target / "venv").glob("lib/python*/site-packages")
    await _run(sys.executable, "-I", "-m", "pip", "install", "--disable-pip-version-check",
               "--only-binary=:all:", f"--no-binary={SOURCE_ONLY}", "--no-compile", "--no-cache-dir", f"--target={site}",
               "-r", "wanted.txt", "-c", "pins.txt", cwd=scratch)
    (site / "aibroker_loop_fix.py").write_text(LOOP_FIX, encoding="utf-8")
    (site / "aibroker_loop_fix.pth").write_text("import aibroker_loop_fix\n", encoding="utf-8")
    await asyncio.to_thread(shutil.rmtree, scratch)
    (target / "ready").touch()


async def prepare(workspace: Path, name: str, root: Path = ENV_ROOT, *,
                  alone: Callable[[], bool] = lambda: True) -> Path | None:
    """The interpreter that has the packages of project `name`. None: no Python project, or they could not be
    installed. Older sets go when `alone`: another run of the project may still use one."""
    try:
        wanted, pins = await asyncio.to_thread(read_requirements, workspace)
        if not wanted or not root.is_dir():
            return None
        digest = hashlib.sha256("\n".join([sys.version, LOOP_FIX, *wanted, "", *pins]).encode()).hexdigest()[:16]
        project = root / name
        target = project / digest
        async with _INSTALLING.setdefault(name, asyncio.Lock()):
            if not (target / "ready").is_file():
                await _install(target, wanted, pins)
            for old in project.iterdir():
                if old != target and alone():
                    await asyncio.to_thread(shutil.rmtree, old, ignore_errors=True)
        return target / "venv/bin/python"
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError) as exc:
        log.warning("test packages of %s were not installed: %s", name, exc)
        return None


def guidance(python: Path | None, *, no_shell: bool = False) -> str:
    if no_shell:
        return ("\n\nTests on this server. Claude has no shell: name the affected tests in the report, "
                "GitHub CI runs them. On AIbroker pull requests, the affected job also runs the first "
                "three selected test files offline in Docker with the locked project dependencies. "
                "Report a pass only after checking the CI result. "
                "PHP needs a supported PHP runtime, Composer and locked dependencies; Node needs a "
                "supported Node runtime, the lockfile's package manager and locked dependencies. "
                "Neither runtime is provisioned by this Python environment. No Postgres is available.")
    how = (f"The packages of this project are installed for {python}: run its tests with "
           f"`flock --close /tmp/aibroker-executor-tests.lock nice -n 10 ionice -c 3 "
           f"env PYTEST_ADDOPTS= {shlex.quote(str(python))} -m pytest -o addopts= "
           "-p no:cacheprovider -p no:xdist <one affected test file>`." if python else
           "The packages of this project are not installed here: name the tests that only CI can run.")
    return (f"\n\nTests on this server. {how} "
            "Select only affected tests using scripts/affected_tests.py and the changed-file diff; "
            "without git, use its selection(changed, tests) with the supplied changed paths. "
            "Run every selected file to completion, one at a time through the command above. "
            "Do not run pytest -n, background pytest, parallel test commands or full/broad suites on this server; "
            "full/broad suites belong to GitHub CI. If selection requires a broad suite, leave it to CI and report it. "
            "Keep the shared flock lock, nice and ionice for every test invocation; "
            "if a required tool is unavailable, report the blocker and leave tests to CI. "
            "There is no Postgres here: a skipped test is checked only by CI, say so. "
            "Put the command and the passed, failed and skipped counts in your report and the Office card. "
            "Keep raw test logs and other temporary files in $TMP, not in the repository (no docs/evidence/.../pytest.txt) "
            "and not in /tmp: it is 1 GB for all runs together.")
