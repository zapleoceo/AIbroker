#!/usr/bin/env python3
"""Docs name-sync, the deploy quality gate: `docs_name_sync.py BASE HEAD`, run in a checkout of HEAD.

- every public function / class added under src/ must be mentioned somewhere in docs/;
- every removed one must not be left in docs/ written as code (`name`, `name()`, `module.name`, or
  `name(` inside a code block), unless src/ still has a function, class, module or field of that name.
  A plain word in prose is not a reference: names like `poll` or `history` are also English.

A commit message containing `docs-not-needed` between BASE and HEAD skips the check.
Rules and examples: docs/deploy-ops.md; tests: tests/test_docs_name_sync.py."""
from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

# top-level definitions only, as before: a diff line that starts with `def` / `class`
_DEF = re.compile(r"^([+-])(?:(?:async )?def ([a-z][a-z0-9_]*)\(|class ([A-Z][A-Za-z0-9_]*)[(:])")
_FENCE = re.compile(r"^\s*```.*$", re.M)
_SPAN = re.compile(r"`([^`\n]+)`")


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True,
                          encoding="utf-8", errors="replace").stdout


def changed_names(diff: str) -> tuple[set[str], set[str]]:
    """(net added, net removed) public names; a name that only moved is neither."""
    seen: dict[str, set[str]] = {"+": set(), "-": set()}
    for line in diff.splitlines():
        if match := _DEF.match(line):
            name = match.group(2) or match.group(3)
            if not name.startswith(("test_", "_")):
                seen[match.group(1)].add(name)
    return seen["+"] - seen["-"], seen["-"] - seen["+"]


def names_in_source(src: Path) -> set[str]:
    """Every module, package, function, class and module- or class-level variable / field."""
    names: set[str] = set()
    for path in src.rglob("*.py"):
        names.add(path.parent.name if path.stem == "__init__" else path.stem)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        bodies = [tree.body]
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                names.add(node.name)
            if isinstance(node, ast.ClassDef):
                bodies.append(node.body)
        for body in bodies:
            for node in body:
                targets = node.targets if isinstance(node, ast.Assign) else (
                    [node.target] if isinstance(node, ast.AnnAssign) else [])
                names.update(t.id for t in targets if isinstance(t, ast.Name))
    return names


def _word(name: str) -> str:
    return rf"(?<![A-Za-z0-9_]){name}(?![A-Za-z0-9_])"


def mentioned(name: str, text: str) -> bool:
    return re.search(_word(name), text) is not None


def mentioned_as_code(name: str, text: str) -> bool:
    call = re.compile(rf"(?<![A-Za-z0-9_]){name}\(")
    whole = re.compile(rf"(?:[\w./:]*(?:\.|::))?{name}(?:\(.*\))?")
    # odd chunks between fence lines are code blocks
    for index, chunk in enumerate(_FENCE.split(text)):
        if index % 2:
            if call.search(chunk):
                return True
        elif any(whole.fullmatch(span.strip()) or call.search(span)
                 for span in _SPAN.findall(chunk)):
            return True
    return False


def main(base: str, head: str, root: Path = Path(".")) -> int:
    if "docs-not-needed" in _git("log", "--format=%B", f"{base}..{head}").lower():
        print("::notice::'docs-not-needed' marker - skip docs name-sync")
        return 0
    added, removed = changed_names(_git("diff", base, head, "--", ":(glob)src/**/*.py"))
    docs = [p.read_text(encoding="utf-8", errors="replace")
            for p in sorted((root / "docs").rglob("*")) if p.is_file()]
    failures: list[str] = []
    if added:
        print("Added public names:", " ".join(sorted(added)))
        failures += [f"Added public symbol '{name}' not mentioned anywhere in docs/"
                     for name in sorted(added) if not any(mentioned(name, d) for d in docs)]
    if removed:
        print("Removed public names:", " ".join(sorted(removed)))
        gone = removed - names_in_source(root / "src")
        failures += [f"Removed symbol '{name}' still referenced as code in docs/ (orphan)"
                     for name in sorted(gone) if any(mentioned_as_code(name, d) for d in docs)]
    for failure in failures:
        print(f"::error::{failure}")
    if not failures:
        print("docs name-sync passed")
    return 1 if failures else 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: docs_name_sync.py BASE HEAD")
    sys.exit(main(sys.argv[1], sys.argv[2]))
