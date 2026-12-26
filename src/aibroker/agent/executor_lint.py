"""One safe ruff fix in the Python files a run changed, before agent-git commits them: the order of
imports (I001), which stops the branch in a CI of the project. Unused imports (F401) stay for the CI to
name: one that looks unused may be a re-export, a pytest fixture or be there for its side effect.

ruff only reads and writes text: no code of the project runs. It works in the private copy git commits
from, with the ruff settings of the base commit, not with those the run has just written. The caller takes the
result into the index, so whatever goes wrong here leaves the commit as the run made it."""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import stat
import tomllib
from collections.abc import Awaitable, Callable
from pathlib import Path, PurePosixPath

from aibroker.agent.executor_repo import _kill_group

log = logging.getLogger(__name__)

RUFF_VERSION = "0.7.4"           # the version of the CI gates; another one may sort differently
RULES = "I001"
LINT_TIMEOUT_S = 30.0
SETTINGS = ("pyproject.toml", "ruff.toml", ".ruff.toml")
Git = Callable[..., Awaitable[str]]


class _Skipped(Exception):
    """Why the files stay as the run left them."""


def _candidates(tree: Path, paths: list[str]) -> list[str]:
    """Regular .py files among the changed paths. The order may matter in `__init__.py`, a link is no file."""
    found = []
    for path in paths:
        name = PurePosixPath(path).name
        try:
            regular = stat.S_ISREG(os.lstat(tree / path).st_mode)
        except OSError:                  # deleted, or a name that is not UTF-8
            continue
        if regular and name.endswith(".py") and name != "__init__.py":
            found.append(path)
    return found


async def _settings_of_base(tree: Path, base_sha: str, files: list[str], git: Git) -> None:
    """Put the settings ruff would find for these files back to those of the base commit."""
    listed = await git("ls-tree", "-r", "-z", "--full-tree", base_sha)
    base = {path: about.split(" ") for about, _, path in (e.partition("\t") for e in listed.split("\0") if e)}
    for folder in {parent for file in files for parent in PurePosixPath(file).parents}:
        for name in SETTINGS:
            path = str(folder / name)
            (tree / path).unlink(missing_ok=True)
            if path not in base:
                continue
            mode, _kind, oid = base[path]
            text = await git("cat-file", "blob", oid)
            if mode not in ("100644", "100755") or _extends(name, text):
                raise _Skipped("the ruff settings of the base lead to another file")
            (tree / path).write_text(text, encoding="utf-8")


def _extends(name: str, text: str) -> bool:
    """`extend` names a file the run may have changed."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise _Skipped("the ruff settings of the base are not valid") from exc
    return "extend" in (data.get("tool", {}).get("ruff", {}) if name == "pyproject.toml" else data)


async def _ruff(tree: Path, *args: str) -> str:
    program = shutil.which("ruff")
    if program is None:
        raise _Skipped("ruff is not installed")
    # no variable of this process reaches it, and it finds no settings of a user
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT") if k in os.environ}
    env |= {"HOME": os.devnull, "RAYON_NUM_THREADS": "2"}
    proc = await asyncio.create_subprocess_exec(
        program, *args, cwd=tree, env=env, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, start_new_session=True)
    try:
        out, _ = await proc.communicate()
    except BaseException:
        await _kill_group(proc)
        raise
    if proc.returncode != 0:
        raise _Skipped(f"ruff failed with exit code {proc.returncode}")
    return out.decode("utf-8", "replace").strip()


async def _fix(tree: Path, base_sha: str, files: list[str], git: Git) -> list[str]:
    version = await _ruff(tree, "--version")
    if version != f"ruff {RUFF_VERSION}":
        raise _Skipped(f"ruff {RUFF_VERSION} is needed")
    await _settings_of_base(tree, base_sha, files, git)
    before = {file: (tree / file).read_bytes() for file in files}
    await _ruff(tree, "check", "--fix-only", "--no-unsafe-fixes", "--select", RULES, "--no-cache",
                "--force-exclude", "--quiet", "--", *(f"./{file}" for file in files))     # "@x" names a list of files
    return [file for file, content in before.items() if (tree / file).read_bytes() != content]


async def fix_imports(tree: Path, base_sha: str, paths: list[str], git: Git) -> tuple[list[str], str | None]:
    """The files that ruff changed in `tree`, and the reason when it could not work. No failure here
    stops the commit. `git` is only asked to read, so a stop at the time limit leaves no lock behind."""
    files = _candidates(tree, paths)
    if not files:
        return [], None
    try:
        async with asyncio.timeout(LINT_TIMEOUT_S):
            return await _fix(tree, base_sha, files, git), None
    except _Skipped as exc:
        reason = str(exc)
    except TimeoutError:
        reason = f"ruff did not finish within {LINT_TIMEOUT_S:.0f} s"
    except Exception as exc:       # settings of an odd shape too; no path or text of it leaves
        reason = f"ruff could not work: {type(exc).__name__}"
    log.warning("imports of the run stay as they are: %s", reason)
    return [], reason
