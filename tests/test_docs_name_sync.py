"""The deploy's docs name-sync gate (scripts/docs_name_sync.py), run against throwaway git repos."""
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


def test_the_deploy_workflow_runs_this_script():
    workflow = (ROOT / ".github" / "workflows" / "deploy.yml").read_text(encoding="utf-8")
    assert 'python3 scripts/docs_name_sync.py "${{ steps.base.outputs.base }}"' in workflow
