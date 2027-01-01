"""The ruff fixes before the commit of a run: agent/executor_lint.py with real git. Ruff 0.7.4 itself is
not installed everywhere (the CI test job has none), so what this module decides is tested with a stand-in."""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from aibroker.agent import executor_lint
from aibroker.agent.executor_lint import RUFF_VERSION, fix_imports
from aibroker.agent.executor_profile import ExecutorRepo
from aibroker.agent.executor_publish import commit_run_changes, project_git_dir
from aibroker.agent.executor_repo import _git, _git_env

RUFF = shutil.which("ruff", path=os.pathsep.join([str(Path(sys.executable).parent), os.environ["PATH"]]))
if RUFF and subprocess.run([RUFF, "--version"], capture_output=True, text=True).stdout.strip() != f"ruff {RUFF_VERSION}":
    RUFF = None
# The isolated CI container has no git; the main pytest step of the same job runs these tests.
pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
needs_ruff = pytest.mark.skipif(RUFF is None, reason=f"needs ruff {RUFF_VERSION}")

MESSY = "import sys\nimport os\nimport json\n\nx = os.sep + sys.platform\ny = list([1])\n"
FIXED = "import json\nimport os\nimport sys\n\nx = os.sep + sys.platform\ny = list([1])\n"
BASE_SETTINGS = "[tool.ruff]\nsrc = ['src']\n"


class Tree:
    """A base commit and the copy of a run's files, as agent-git has them."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._run("init", "-q")

    def _run(self, *args: str) -> str:
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false",
                               *args], cwd=self.root, check=True, capture_output=True, text=True).stdout.strip()

    def write(self, **files: str) -> None:
        for name, content in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8", newline="\n")

    def commit(self, **files: str) -> None:
        self.write(**files)
        self._run("add", "--all")
        self._run("commit", "-q", "--allow-empty", "-m", "base")
        self.base = self._run("rev-parse", "HEAD")

    def read(self, name: str) -> str:
        return (self.root / name).read_text(encoding="utf-8")

    async def fix(self, *paths: str) -> tuple[list[str], str | None]:
        async def git(*args: str) -> str:
            return await _git(list(args), self.root, _git_env({}), 30, store=self.root / ".git")
        return await fix_imports(self.root, self.base, list(paths), git)


@pytest.fixture
def tree(tmp_path, monkeypatch) -> Tree:
    monkeypatch.setattr(executor_lint.shutil, "which", lambda name: RUFF)
    (tmp_path / "copy").mkdir()
    made = Tree(tmp_path / "copy")
    made.commit(**{"pyproject.toml": BASE_SETTINGS, "src/app/base.py": "A = 1\n"})
    return made


@needs_ruff
async def test_the_order_is_fixed_and_nothing_else(tree) -> None:
    tree.write(**{"src/app/new.py": MESSY, "src/app/old.py": MESSY, "src/app/__init__.py": MESSY,
                  "notes.txt": MESSY, "-odd name.py": MESSY})
    fixed = await tree.fix("src/app/new.py", "src/app/__init__.py", "notes.txt", "gone.py", "-odd name.py")
    assert fixed == (["src/app/new.py", "-odd name.py"], None)
    assert tree.read("src/app/new.py") == tree.read("-odd name.py") == FIXED      # list([1]) is C410: it stays
    for name in ("src/app/old.py", "src/app/__init__.py", "notes.txt"):           # old.py is not this run's
        assert tree.read(name) == MESSY


@needs_ruff
async def test_the_whole_tree_decides_what_is_a_module_of_the_project(tree) -> None:
    tree.write(**{"tests/test_x.py": "import pytest\nfrom app import base\n\nprint(pytest, base)\n"})
    assert (await tree.fix("tests/test_x.py"))[0] == ["tests/test_x.py"]
    assert tree.read("tests/test_x.py") == "import pytest\n\nfrom app import base\n\nprint(pytest, base)\n"


@needs_ruff
@pytest.mark.parametrize("name", ["pyproject.toml", "ruff.toml", ".ruff.toml", "src/app/ruff.toml"])
async def test_settings_of_the_branch_do_not_count(tree, name) -> None:
    rules = "exclude = ['*.py']\nlint.unfixable = ['ALL']\nlint.extend-select = ['C4']\n"
    tree.write(**{name: f"[tool.ruff]\n{rules}" if name == "pyproject.toml" else rules, "src/app/new.py": MESSY})
    assert await tree.fix("src/app/new.py", name) == (["src/app/new.py"], None)
    assert tree.read("src/app/new.py") == FIXED


@needs_ruff
async def test_settings_of_the_base_count_also_when_the_run_deleted_them(tree) -> None:
    tree.commit(**{"src/ruff.toml": "exclude = ['vendored']\n[lint.per-file-ignores]\n'shim.py' = ['I001']\n"})
    (tree.root / "src/ruff.toml").unlink()
    tree.write(**{"src/vendored/a.py": MESSY, "src/shim.py": MESSY, "src/new.py": MESSY})
    assert await tree.fix("src/vendored/a.py", "src/shim.py", "src/new.py") == (["src/new.py"], None)
    assert tree.read("src/vendored/a.py") == tree.read("src/shim.py") == MESSY


@needs_ruff
@pytest.mark.parametrize("text", [
    "from new import helper\n", "import models_registry\n",
    "from kit import served\n\n\ndef test_x(served):\n    pass\n"])
async def test_an_import_that_looks_unused_stays(tree, text) -> None:
    """A re-export of a moved name, a side effect, a pytest fixture."""
    tree.write(**{"old.py": text})
    assert await tree.fix("old.py") == ([], None)
    assert tree.read("old.py") == text


@needs_ruff
async def test_a_name_with_an_at_sign_is_a_file_and_no_list_of_files(tree, tmp_path) -> None:
    (tmp_path / "outside.py").write_text(MESSY)
    tree.write(**{"@list.py": MESSY, "list.py": f"{tmp_path / 'outside.py'}\n"})
    assert await tree.fix("@list.py") == (["@list.py"], None)
    assert (tmp_path / "outside.py").read_text() == MESSY and tree.read("@list.py") == FIXED


@needs_ruff
@pytest.mark.parametrize(("settings", "reason"), [
    ("extend = 'other.toml'\n", "lead to another file"), ("= broken", "not valid"),
    ("no-such-setting = 1\n", "ruff failed with exit code 2")])
async def test_unusable_settings_of_the_base_leave_the_files(tree, settings, reason) -> None:
    tree.commit(**{"ruff.toml": settings})
    tree.write(**{"new.py": MESSY})
    fixed, why = await tree.fix("new.py")
    assert fixed == [] and reason in why and tree.read("new.py") == MESSY


@needs_ruff
async def test_a_file_that_does_not_parse_does_not_stop_the_others(tree) -> None:
    tree.write(**{"bad.py": "import os\ndef (\n", "new.py": MESSY})
    assert await tree.fix("bad.py", "new.py") == (["new.py"], None)
    assert tree.read("bad.py") == "import os\ndef (\n"


# --- the same rules with a stand-in for ruff ------------------------------------------

STAND_IN = """
import json, pathlib, sys
plan = json.loads(pathlib.Path(__file__).with_name("plan.json").read_text())
if sys.argv[1:] == ["--version"]:
    print(plan["version"])
    sys.exit()
seen = {}
for file in map(pathlib.Path, sys.argv[sys.argv.index("--") + 1:]):
    for folder in file.parents:
        for name in ("pyproject.toml", "ruff.toml", ".ruff.toml"):
            if (folder / name).exists():
                seen[(folder / name).as_posix()] = (folder / name).read_text()
    file.write_bytes(file.read_bytes().replace(b"import json\\n", b""))
pathlib.Path(__file__).with_name("seen.json").write_text(json.dumps({"args": sys.argv[1:], "settings": seen}))
sys.exit(plan["exit"])
"""


class StandIn:
    """A program in place of ruff: it drops `import json` and notes its arguments and the settings it finds."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        folder.mkdir()
        (folder / "ruff.py").write_text(STAND_IN)
        self.plan()

    def plan(self, version: str = f"ruff {RUFF_VERSION}", code: int = 0) -> None:
        (self.folder / "plan.json").write_text(json.dumps({"version": version, "exit": code}))

    @property
    def seen(self) -> dict | None:
        """What the fixing call saw; None when there was no such call."""
        note = self.folder / "seen.json"
        return json.loads(note.read_text()) if note.exists() else None


@pytest.fixture
def stand_in(tree, tmp_path, monkeypatch) -> StandIn:
    made, real = StandIn(tmp_path / "bin"), asyncio.create_subprocess_exec

    async def start(program, *args, **kw):
        if program == "stand-in":
            return await real(sys.executable, str(made.folder / "ruff.py"), *args, **kw)
        return await real(program, *args, **kw)

    monkeypatch.setattr(executor_lint.shutil, "which", lambda name: "stand-in")
    monkeypatch.setattr(executor_lint.asyncio, "create_subprocess_exec", start)
    return made


async def test_only_the_settings_of_the_base_commit_are_there_when_ruff_starts(tree, stand_in) -> None:
    tree.commit(**{"src/ruff.toml": "line-length = 90", "src/app/.ruff.toml": "line-length = 80"})
    tree.write(**{"pyproject.toml": "[tool.ruff]\nexclude = ['*.py']\n", "src/app/ruff.toml": "exclude = ['*']",
                  "ruff.toml": "extend = 'x.toml'", "src/ruff.toml": "= broken", "src/app/new.py": MESSY,
                  "src/app/same.py": "x = 1\n"})
    (tree.root / "src/app/.ruff.toml").unlink()
    assert await tree.fix("src/app/new.py", "src/app/same.py") == (["src/app/new.py"], None)
    assert stand_in.seen["settings"] == {
        "pyproject.toml": BASE_SETTINGS.strip(), "src/ruff.toml": "line-length = 90",
        "src/app/.ruff.toml": "line-length = 80"}
    args = stand_in.seen["args"]
    assert args[:2] == ["check", "--fix-only"] and args[args.index("--select") + 1] == "I001"
    assert args[args.index("--") + 1:] == ["./src/app/new.py", "./src/app/same.py"]


@pytest.mark.parametrize(("name", "settings", "reason"), [
    ("ruff.toml", "extend = 'other.toml'", "lead to another file"),
    ("pyproject.toml", "[tool.ruff]\nextend = 'other.toml'", "lead to another file"),
    ("src/.ruff.toml", "= broken", "are not valid")])
async def test_base_settings_that_cannot_be_trusted_or_read_skip_the_fix(tree, stand_in, name, settings, reason) -> None:
    tree.commit(**{name: settings})
    tree.write(**{"src/new.py": MESSY})
    assert await tree.fix("src/new.py") == ([], f"the ruff settings of the base {reason}")
    assert stand_in.seen is None and tree.read("src/new.py") == MESSY


@pytest.mark.parametrize("settings", ["tool = 1\n", "[tool]\nruff = 5\n", "x = " + "[" * 5000 + "]" * 5000 + "\n"],
                         ids=["tool", "ruff", "deep"])
async def test_base_settings_of_an_odd_shape_never_raise(tree, stand_in, settings) -> None:
    tree.commit(**{"pyproject.toml": settings})
    tree.write(**{"new.py": MESSY})
    fixed, reason = await tree.fix("new.py")
    assert fixed == [] and reason and stand_in.seen is None and tree.read("new.py") == MESSY


async def test_an_extend_of_another_tool_does_not_matter(tree, stand_in) -> None:
    tree.commit(**{"pyproject.toml": "[tool.other]\nextend = 'x'\n"})
    tree.write(**{"new.py": MESSY})
    assert await tree.fix("new.py") == (["new.py"], None)


async def test_another_version_does_not_touch_a_file(tree, stand_in) -> None:
    stand_in.plan(version="ruff 0.15.20")
    tree.write(**{"new.py": MESSY})
    assert await tree.fix("new.py") == ([], "ruff 0.7.4 is needed")
    assert stand_in.seen is None and tree.read("new.py") == MESSY


async def test_a_failure_of_ruff_reports_no_file_even_when_it_wrote_one(tree, stand_in) -> None:
    stand_in.plan(code=2)
    tree.write(**{"new.py": MESSY})
    assert await tree.fix("new.py") == ([], "ruff failed with exit code 2")
    assert tree.read("new.py") != MESSY         # so the caller must not take it into the index


@pytest.mark.skipif(os.open not in os.supports_dir_fd, reason="publishing walks the workspace by descriptor")
async def test_the_commit_has_the_fixed_files_and_a_change_the_fix_undoes_is_none(tree, stand_in) -> None:
    store = project_git_dir(tree.root)
    store.parent.mkdir()
    shutil.move(tree.root / ".git", store)

    async def commit(run_id: int):
        return await commit_run_changes(tree.root, ExecutorRepo("copy", "file:///none"), 30, run_id=run_id,
                                        base_sha=tree.base, lint=True)

    def committed(head: str, name: str) -> str:
        return subprocess.run(["git", f"--git-dir={store}", "show", f"{head}:{name}"], check=True,
                              capture_output=True, text=True).stdout

    tree.write(**{"src/app/base.py": "import json\nA = 1\n"})
    assert await commit(1) is None
    tree.write(**{"src/app/base.py": "import json\nA = 1\n", "new.py": "import json\nB = 2\n"})
    made = await commit(2)
    assert (made.files, made.lint, committed(made.head_sha, "new.py")) == (1, None, "B = 2\n")
    stand_in.plan(code=2)
    tree.write(**{"new.py": "import json\nC = 3\n"})
    made = await commit(3)
    assert made.lint == "ruff failed with exit code 2"
    assert committed(made.head_sha, "new.py") == "import json\nC = 3\n"


# --- ruff that is missing, wrong or hangs ---------------------------------------------


async def test_a_link_is_not_followed(tree, tmp_path) -> None:
    (tmp_path / "secret.py").write_text(MESSY)
    try:
        (tree.root / "link.py").symlink_to(tmp_path / "secret.py")
    except OSError:
        pytest.skip("this user may not make links")
    assert await tree.fix("link.py") == ([], None)
    assert (tmp_path / "secret.py").read_text() == MESSY


async def test_without_ruff_the_reason_is_returned(tree, monkeypatch) -> None:
    monkeypatch.setattr(executor_lint.shutil, "which", lambda name: None)
    tree.write(**{"new.py": MESSY})
    assert await tree.fix("new.py") == ([], "ruff is not installed")
    assert await tree.fix("notes.txt") == ([], None)            # no Python file: nothing to say
    monkeypatch.setattr(executor_lint.shutil, "which", lambda name: str(tree.root / "nothing"))
    assert await tree.fix("new.py") == ([], "ruff could not work: FileNotFoundError")


async def test_the_time_limit_ends_the_process(tree, monkeypatch) -> None:
    """A real process that hangs: python in place of ruff."""
    real, started = asyncio.create_subprocess_exec, []

    async def hang(program, *args, **kw):
        if program != "fake-ruff":
            return await real(program, *args, **kw)
        assert set(kw["env"]) <= {"PATH", "SYSTEMROOT", "HOME", "RAYON_NUM_THREADS"}     # no secret of agent-git
        started.append(await real(sys.executable, "-c", "import time; time.sleep(60)", **kw))
        return started[-1]

    monkeypatch.setattr(executor_lint.shutil, "which", lambda name: "fake-ruff")
    monkeypatch.setattr(executor_lint.asyncio, "create_subprocess_exec", hang)
    monkeypatch.setattr(executor_lint, "LINT_TIMEOUT_S", 1.0)
    tree.write(**{"new.py": MESSY})
    began = time.monotonic()
    assert await tree.fix("new.py") == ([], "ruff did not finish within 1 s")
    assert time.monotonic() - began < 30 and started[0].returncode is not None
    assert tree.read("new.py") == MESSY


def test_the_limit_and_the_rules() -> None:
    assert (executor_lint.LINT_TIMEOUT_S, executor_lint.RULES, RUFF_VERSION) == (30.0, "I001", "0.7.4")


def test_the_image_of_agent_git_has_the_same_version() -> None:
    lines = (Path(__file__).parents[1] / "infra/agent-worker/Dockerfile").read_text(encoding="utf-8").splitlines()
    installs = [line for line in lines if line.startswith("RUN pip install") and "ruff" in line]
    assert [re.findall(r"ruff==(\S+)", line) for line in installs] == [[RUFF_VERSION]]
    assert lines.index(installs[0]) < lines.index("USER app")
