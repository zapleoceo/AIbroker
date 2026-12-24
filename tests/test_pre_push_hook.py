"""scripts/hooks/pre-push: что останавливает отправку, а что проходит без проверки."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="нужен bash")

# Вместо настоящих гейтов: файл `bad` в отправляемом коммите означает ошибку, `broken` — сломанную проверку.
PREFLIGHT = """echo "GIT_DIR=${GIT_DIR:-}"
[ -e bad ] && { echo "::error::плохо"; exit 1; }
[ -e broken ] && exit 7
echo "НЕ ПРОВЕРЕНО (нужна база или браузер): 1"
"""


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    done = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false", *args],
                          cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert done.returncode == 0 or not check, done.stderr
    return done


def _commit(work: Path, name: str) -> None:
    (work / name).write_text("x\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", name)


@pytest.fixture
def work(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "--bare", "-b", "master", "origin.git")
    _git(tmp_path, "clone", "-q", "origin.git", "work")
    work = tmp_path / "work"
    _git(work, "checkout", "-q", "-b", "master")
    hooks = work / "scripts" / "hooks"
    hooks.mkdir(parents=True)
    shutil.copy(SCRIPTS / "hooks" / "pre-push", hooks / "pre-push")
    (hooks.parent / "preflight.sh").write_text(PREFLIGHT, encoding="utf-8", newline="\n")
    _commit(work, "base")
    _git(work, "push", "-q", "origin", "master")
    _git(work, "config", "core.hooksPath", "scripts/hooks")
    _git(work, "checkout", "-q", "-b", "feat")
    return work


def test_a_failure_stops_the_push(work: Path) -> None:
    _commit(work, "bad")
    done = _git(work, "push", "origin", "feat", check=False)
    assert done.returncode != 0
    assert "плохо" in done.stderr
    assert not _git(work, "ls-remote", "origin", "feat").stdout


def test_a_clean_push_goes_and_names_what_was_not_checked(work: Path) -> None:
    _commit(work, "good")
    done = _git(work, "push", "origin", "feat")
    assert "НЕ ПРОВЕРЕНО (нужна база" in done.stderr
    assert "ошибок нет" in done.stderr


def test_the_commit_is_checked_and_not_the_files_on_disk(work: Path) -> None:
    _commit(work, "good")
    (work / "bad").write_text("x\n")
    _git(work, "push", "origin", "feat")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "bad")
    (work / "bad").unlink()
    assert _git(work, "push", "origin", "feat", check=False).returncode != 0
    assert len(_git(work, "worktree", "list").stdout.splitlines()) == 1


def test_a_worktree_uses_its_own_hook(work: Path) -> None:
    _git(work, "worktree", "add", "-q", "-b", "other", "../other")
    _commit(work.parent / "other", "bad")
    assert _git(work.parent / "other", "push", "origin", "other", check=False).returncode != 0


def test_a_broken_check_says_so_and_lets_the_push_go(work: Path) -> None:
    _commit(work, "broken")
    assert "НЕ ПРОВЕРЕНО, проверка сама сломалась (код 7)" in _git(work, "push", "origin", "feat").stderr


def test_batches_tags_deletions_and_known_commits_start_nothing(work: Path) -> None:
    _git(work, "push", "origin", "feat:refs/heads/copy")
    _commit(work, "bad")
    _git(work, "tag", "v1")
    for refs in (["feat:refs/heads/release/20261225"], ["v1"], [":copy"]):
        assert "pre-push" not in _git(work, "push", "origin", *refs).stderr
