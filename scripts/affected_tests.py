"""Тесты под изменённые файлы: самые связанные первыми, по одному файлу, в пределах времени.

    python affected_tests.py BASE HEAD [--limit СЕКУНД]      # из корня репозитория
    python affected_tests.py --list BASE HEAD                # только выбор для CI: файлы и номера частей

Код возврата: 0 — всё связанное прошло, 1 — есть новое падение, 3 — падений нет, но часть
не проверена (список напечатан). Тест, который так же падает на BASE, отправку не держит.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

SOURCE = re.compile(r"^(?:src|tests)/(.+)\.py$")
TEST = re.compile(r"^tests/(?:.*/)?test_[^/]+\.py$")
# От этих файлов зависит любой тест.
EVERY_TEST = {"pyproject.toml", "uv.lock", "tests/conftest.py", "tests/_isolation.py"}
ONE_JOB_FILES = 30   # на Postgres файл идёт в среднем 7 секунд
BASE_LIMIT_S = 25.0
_FROM = re.compile(r"^[ \t]*from ([\w.]+) import (\([^)]*\)|[^\n#]*)", re.M)
_IMPORT = re.compile(r"^[ \t]*import (\w+)", re.M)
_DOTTED = re.compile(r"\w+(?:\.\w+)+")


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True, encoding="utf-8").stdout


def references(text: str) -> set[str]:
    """Модули, которые файл называет: импорты и пути вида `пакет.модуль.имя`."""
    found = set(_IMPORT.findall(text))
    for source, names in _FROM.findall(text):
        found |= {source.lstrip("."), *(f"{source}.{name}".lstrip(".") for name in re.findall(r"\w+", names))}
    for dotted in set(_DOTTED.findall(text)):
        parts = dotted.split(".")
        found |= {".".join(parts[:n]) for n in range(2, len(parts) + 1)}
    return found


def ranked(changed: list[str], tests: dict[str, str]) -> list[str]:
    """Изменённые тесты, затем `test_<имя модуля>.py`, затем самые связанные."""
    modules, files = set(), set()
    for path in changed:
        if TEST.match(path) or path.endswith(".md"):
            continue
        if match := SOURCE.match(path):
            name = match[1].removesuffix("/__init__").replace("/", ".")
            modules |= {name, f"tests.{name}"} if path.startswith("tests/") else {name}
        else:
            files.add(path.rsplit("/", 1)[-1])
    own = {f"test_{name.rsplit('.', 1)[-1]}.py" for name in modules}
    score: Counter[str] = Counter()
    for path, text in tests.items():
        score[path] = len(references(text) & modules) + sum(name in text for name in files)
        if path.rsplit("/", 1)[-1] in own:
            score[path] += 100
        if path in changed:
            score[path] += 1000
    return sorted((p for p in tests if score[p]),
                  key=lambda p: (-score[p], p))


def selection(changed: list[str], tests: dict[str, str]) -> dict[str, list]:
    """Что запускает CI на готовом PR: файлы и части, на которые они делятся."""
    files = sorted(tests) if EVERY_TEST & set(changed) else ranked(changed, tests)
    return {"files": files, "groups": [1] if len(files) <= ONE_JOB_FILES else [1, 2, 3]}


class Watch:
    """Плагин pytest: останавливает по времени и отделяет падения от нехватки библиотек."""

    def __init__(self, deadline: float) -> None:
        self.deadline = deadline
        self.failed: list[str] = []
        self.missing = ""
        self.cut = False

    def pytest_runtest_logstart(self) -> None:
        self.cut = self.cut or time.monotonic() > self.deadline

    def pytest_runtest_protocol(self, item) -> bool | None:
        if self.cut:
            item.session.shouldstop = "время вышло"
            return True
        return None

    def pytest_collectreport(self, report) -> None:
        if report.failed:
            name = re.search(r"No module named '(\w+)", str(report.longrepr))
            if name and not _ours(name[1]):
                self.missing = name[1]
            else:
                self.failed.append(report.nodeid)

    def pytest_runtest_logreport(self, report) -> None:
        if report.failed and report.nodeid not in self.failed:
            self.failed.append(report.nodeid)


def _ours(module: str) -> bool:
    return Path("src", module).exists() or module == "tests" or any(Path("tests").rglob(f"{module}.py"))


def run(paths: list[str], limit: float) -> tuple[list[str], dict[str, str]]:
    """Гоняет файлы по очереди до первого с падением. Возвращает падения и причины «не проверено»."""
    import pytest

    deadline = time.monotonic() + limit
    failed: list[str] = []
    unchecked: dict[str, str] = {}
    for path in paths:
        if failed:
            unchecked[path] = "сначала исправьте упавшее"
            continue
        if time.monotonic() > deadline:
            unchecked[path] = "не хватило времени"
            continue
        watch = Watch(deadline)
        pytest.main(["-q", "--no-header", "--tb=short", "-p", "no:cacheprovider", "-W", "ignore",
                     path], plugins=[watch])
        failed += watch.failed
        if watch.missing:
            unchecked[path] = f"нет библиотеки {watch.missing}"
        elif watch.cut:
            unchecked[path] = "не хватило времени"
    return failed, unchecked


def failing_on_base(base: str, failed: list[str]) -> set[str]:
    """Какие из упавших тестов падают и без этого изменения, например из-за Windows."""
    folder = Path(tempfile.mkdtemp(prefix="push-base-"))
    try:
        _git("worktree", "add", "-q", "--detach", str(folder / "w"), base)
        project = folder / "w"
        files = [f for f in dict.fromkeys(n.split("::")[0] for n in failed) if (project / f).exists()]
        if not files:
            return set()
        report = folder / "failed.json"
        subprocess.run([sys.executable, str(Path(__file__).resolve()), "--files", *files, "--report", str(report),
                        "--limit", str(BASE_LIMIT_S)], cwd=project, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=BASE_LIMIT_S * 2, check=False)
        return set(json.loads(report.read_text(encoding="utf-8"))) if report.exists() else set()
    except subprocess.TimeoutExpired:
        return set()
    finally:
        subprocess.run(["git", "worktree", "remove", "--force", str(folder / "w")], capture_output=True, check=False)
        shutil.rmtree(folder, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("commits", nargs="*", metavar="BASE HEAD")
    parser.add_argument("--limit", type=float, default=50.0)
    parser.add_argument("--files", nargs="+", default=[])
    parser.add_argument("--report", type=Path)
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args()
    if args.files:
        args.report.write_text(json.dumps(run(args.files, args.limit)[0]), encoding="utf-8")
        return 0

    base, head = args.commits
    changed = _git("diff", "--name-only", "--no-renames", base, head).splitlines()
    tests = {p: Path(p).read_text(encoding="utf-8", errors="replace")
             for p in _git("ls-files", "--", "tests").splitlines() if TEST.match(p) and Path(p).exists()}
    if args.list:
        print(json.dumps(selection(changed, tests)))
        return 0
    order = ranked(changed, tests)
    if not order:
        print("связанных тестов нет")
        return 0
    if any(importlib.util.find_spec(name) is None for name in ("pytest", "pytest_asyncio")):
        print(f"НЕ ПРОВЕРЕНО: связанных файлов с тестами {len(order)}, но не установлен pytest или pytest-asyncio")
        return 3

    failed, unchecked = run(order, args.limit)
    known = failing_on_base(base, failed) if failed else set()
    print(f"\nтесты: связанных файлов {len(order)}, проверено {len(order) - len(unchecked)}")
    for reason in dict.fromkeys(unchecked.values()):
        names = [p.rsplit("/", 1)[-1] for p, why in unchecked.items() if why == reason]
        print(f"НЕ ПРОВЕРЕНО ({reason}): {len(names)} — {', '.join(names[:8])}{' …' if len(names) > 8 else ''}")
    for name in failed:
        print(f"{'падало и до изменения' if name in known else 'УПАЛ'}: {name}")
    if set(failed) - known:
        return 1
    return 3 if unchecked else 0


if __name__ == "__main__":
    sys.exit(main())
