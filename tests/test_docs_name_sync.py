"""The optional docs symbol check, run against throwaway Git repositories."""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "docs_name_sync.py"
needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
pytestmark = needs_git


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args],
                          cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, files: dict[str, str | None], message: str = "change") -> str:
    for name, body in files.items():
        path = repo / name
        if body is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _run(repo: Path, before: dict[str, str | None], after: dict[str, str | None],
         message: str = "change") -> subprocess.CompletedProcess[str]:
    _git(repo, "init", "-q")
    base = _commit(repo, before)
    head = _commit(repo, after, message)
    return subprocess.run([sys.executable, str(SCRIPT), base, head], cwd=repo,
                          capture_output=True, text=True, encoding="utf-8", timeout=60,
                          check=False, env=None)


GONE = "def sync_request():\n    pass\n"


@pytest.mark.parametrize("doc", [
    "Call `sync_request` first.",
    "Call `sync_request()` first.",
    "Call `sync_request(request_id)`.",
    "See `services.compare.sync_request`.",
    "See `compare.py::sync_request`.",
    "```python\nawait sync_request(1)\n```",
])
def test_removed_name_left_in_docs_as_code_fails(tmp_path, doc):
    proc = _run(tmp_path, {"src/a.py": GONE, "docs/x.md": doc}, {"src/a.py": None})
    assert proc.returncode == 1, proc.stdout
    assert "Removed symbol 'sync_request'" in proc.stdout


@pytest.mark.parametrize("doc", [
    "The client can poll the job; see its history.",
    "```sh\n# poll until done\n```",
    "`GET /v1/jobs` — poll the result",
])
def test_removed_name_that_is_an_ordinary_word_passes(tmp_path, doc):
    code = "def poll():\n    pass\n\n\ndef history():\n    pass\n"
    proc = _run(tmp_path, {"src/a.py": code, "docs/x.md": doc}, {"src/a.py": None})
    assert proc.returncode == 0, proc.stdout


@pytest.mark.parametrize("still_there", [
    "def main():\n    pass\n",
    "class Box:\n    def main(self):\n        pass\n",
    "class Spec:\n    main: int = 0\n",
    "main = 1\n",
])
def test_removed_name_that_still_lives_in_src_passes(tmp_path, still_there):
    proc = _run(tmp_path, {"src/a.py": "def main():\n    pass\n", "src/b.py": still_there,
                           "docs/x.md": "Run `main()`."},
                {"src/a.py": None})
    assert proc.returncode == 0, proc.stdout


def test_removed_name_that_is_still_a_module_passes(tmp_path):
    proc = _run(tmp_path, {"src/a.py": "def models():\n    pass\n", "src/db/models.py": "X = 1\n",
                           "docs/x.md": "Tables are in `db.models`."},
                {"src/a.py": None})
    assert proc.returncode == 0, proc.stdout


def test_a_moved_name_is_neither_added_nor_removed(tmp_path):
    proc = _run(tmp_path, {"src/a.py": GONE, "docs/x.md": "nothing"},
                {"src/a.py": None, "src/b.py": GONE})
    assert proc.returncode == 0, proc.stdout


@pytest.mark.parametrize(("doc", "code"), [("nothing here", 1), ("fresh_thing is new", 0)])
def test_added_name_must_be_mentioned_anywhere(tmp_path, doc, code):
    proc = _run(tmp_path, {"docs/x.md": doc}, {"src/a.py": "def fresh_thing():\n    pass\n"})
    assert proc.returncode == code, proc.stdout


def test_marker_in_a_commit_message_skips(tmp_path):
    proc = _run(tmp_path, {"docs/x.md": "nothing"}, {"src/a.py": "def fresh_thing():\n    pass\n"},
                message="x\n\ndocs-not-needed")
    assert proc.returncode == 0, proc.stdout
    assert "skip" in proc.stdout


def test_deploy_and_preflight_require_docs_without_a_symbol_audit():
    for path in (".github/workflows/deploy.yml", "scripts/preflight.sh"):
        script = (ROOT / path).read_text(encoding="utf-8")
        assert "bash scripts/docs_gate.sh " in script
        assert "scripts/docs_name_sync.py" not in script


@pytest.mark.parametrize("doc", [
    "```python\nfrom pkg.a import sync_request\n```",
    "```python\nfrom pkg.a import (\n    other,\n    sync_request,\n)\n```",
    "Import it with `from pkg.a import sync_request`.",
])
def test_an_import_of_a_removed_name_is_a_reference(tmp_path, doc):
    proc = _run(tmp_path, {"src/pkg/a.py": GONE, "docs/x.md": doc}, {"src/pkg/a.py": "X = 1\n"})
    assert proc.returncode == 1, proc.stdout


@pytest.mark.parametrize("doc", [
    "See `services.compare.poll`.",
    "See `services.compare.poll()`.",
    "See `compare.py::poll`.",
    "```python\nfrom services.compare import poll\n```",
])
@pytest.mark.parametrize("module_stays", [True, False])
def test_a_qualified_reference_is_checked_against_its_own_module(tmp_path, doc, module_stays):
    """A method or field of the same name elsewhere must not hide that `services.compare.poll`
    is gone."""
    other = "class Box:\n    def poll(self):\n        pass\n"
    before = {"src/services/compare.py": "def poll():\n    pass\n", "src/services/box.py": other,
              "docs/x.md": doc}
    after = {"src/services/compare.py": "X = 1\n" if module_stays else None}
    proc = _run(tmp_path, before, after)
    assert proc.returncode == 1, proc.stdout


@pytest.mark.parametrize("doc", [
    "`box.poll()` is fine", "`Box.poll` is fine", "`row.poll` is fine", "`poll()` is fine",
    "```python\nfrom services.box import Box\nBox().poll()\n```",
    "the client can poll services.compare later",
])
def test_other_references_to_a_name_that_lives_elsewhere_pass(tmp_path, doc):
    other = "class Box:\n    def poll(self):\n        pass\n"
    before = {"src/services/compare.py": "def poll():\n    pass\n", "src/services/box.py": other,
              "docs/x.md": doc}
    proc = _run(tmp_path, before, {"src/services/compare.py": "X = 1\n"})
    assert proc.returncode == 0, proc.stdout


def test_a_qualified_reference_to_a_moved_function_fails(tmp_path):
    proc = _run(tmp_path, {"src/a.py": GONE, "docs/x.md": "Call `a.sync_request`."},
                {"src/a.py": "X = 1\n", "src/b.py": GONE})
    assert proc.returncode == 1, proc.stdout


def test_an_edited_signature_is_not_an_orphan(tmp_path):
    proc = _run(tmp_path, {"src/a.py": GONE, "docs/x.md": "Call `a.sync_request`."},
                {"src/a.py": "def sync_request(x):\n    pass\n"})
    assert proc.returncode == 0, proc.stdout
