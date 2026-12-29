"""scripts/affected_tests.py: какие тесты выбираются под изменение и что считается непроверенным."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "affected_tests.py"
sys.path.insert(0, str(SCRIPT.parent))

from affected_tests import EVERY_TEST, ONE_JOB_FILES, ranked, selection  # noqa: E402

UNIT = "tests/"


def test_own_tests_go_first_then_the_most_related() -> None:
    tests = {
        f"{UNIT}test_new.py": "",
        f"{UNIT}test_both.py": "from app.office import (\n    queue,\n    waits,\n)\n",
        f"{UNIT}test_slow.py": "import app.office.waits\n",
        f"{UNIT}test_waits.py": "import app.office.waits\n",
        f"{UNIT}test_fast.py": 'monkeypatch.setattr("app.office.waits.now", 1)\n',
        f"{UNIT}test_same_word.py": "waits = 1\nfrom gateway import waits\n",
        f"{UNIT}test_script.py": 'SCRIPTS / "train.sh"\n',
    }
    changed = [f"{UNIT}test_new.py", "src/app/office/waits.py",
               "src/app/office/queue.py", "scripts/train.sh", "docs/office.md"]
    names = [p.removeprefix(UNIT) for p in ranked(changed, tests)]
    assert names == ["test_new.py", "test_waits.py", "test_both.py", "test_fast.py", "test_script.py",
                     "test_slow.py"]


def test_a_test_helper_leads_to_its_tests() -> None:
    tests = {f"{UNIT}test_a.py": "from room_kit import world\n", f"{UNIT}test_b.py": "import json\n"}
    assert ranked([f"{UNIT}room_kit.py"], tests) == [f"{UNIT}test_a.py"]


def test_ci_gets_the_related_files_in_one_job() -> None:
    tests = {f"{UNIT}test_a.py": "import app.a\n", f"{UNIT}test_b.py": "import app.b\n"}
    assert selection(["src/app/a.py"], tests) == {"files": [f"{UNIT}test_a.py"], "groups": [1]}
    assert selection(["docs/a.md"], tests) == {"files": [], "groups": [1]}


@pytest.mark.parametrize("path", sorted(EVERY_TEST))
def test_a_file_every_test_depends_on_selects_the_whole_suite(path: str) -> None:
    assert (SCRIPT.parents[1] / path).is_file()
    tests = {f"{UNIT}test_{n:02}.py": "" for n in range(ONE_JOB_FILES + 1)}
    assert selection([path], tests) == {"files": sorted(tests), "groups": [1, 2, 3]}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.mark.parametrize(("body", "limit", "code", "said"), [
    ("from pkg.mod import value\ndef test_v():\n    assert value == 2\n", 60, 0, "проверено 1"),
    ("from pkg.mod import value\ndef test_v():\n    assert value == 1\n", 60, 1, "УПАЛ: tests/test_mod.py::test_v"),
    ("from pkg.mod import value\ndef test_v():\n    assert value == 3\n", 60, 0, "падало и до изменения"),
    ("import no_such_library\nfrom pkg.mod import value\n", 60, 3, "нет библиотеки no_such_library"),
    ("from pkg.mod import value\ndef test_v():\n    assert value == 1\n", -1, 3, "не хватило времени"),
], ids=["passes", "new_failure", "old_failure", "no_library", "no_time"])
def test_verdict(tmp_path: Path, body: str, limit: int, code: int, said: str) -> None:
    module = tmp_path / "src/pkg/mod.py"
    test = tmp_path / "tests/test_mod.py"
    for path in (module, test):
        path.parent.mkdir(parents=True)
    module.write_text("value = 1\n")
    test.write_text(body)
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    base = _git(tmp_path, "rev-parse", "HEAD")
    module.write_text("value = 2\n")
    _git(tmp_path, "commit", "-qam", "change")
    done = subprocess.run([sys.executable, str(SCRIPT), base, "HEAD", "--limit", str(limit)], cwd=tmp_path,
                          env={**os.environ, "PYTHONPATH": "src", "PYTHONIOENCODING": "utf-8"},
                          capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert done.returncode == code, done.stdout + done.stderr
    assert said in done.stdout
