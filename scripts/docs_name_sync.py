#!/usr/bin/env python3
"""Docs name-sync, the deploy quality gate: `docs_name_sync.py BASE HEAD`, run in a checkout of HEAD.

- every public function / class added under src/ must be mentioned somewhere in docs/;
- every removed one must not be left in docs/ written as code: `name`, `name()`, `module.name`,
  `name(` in a code block, or an import of it. A reference qualified with a module of src/
  (`services.compare.poll`, `compare.py::poll`, `from services.compare import poll`) is checked
  against that module; any other reference is fine while src/ still has a function, class, module
  or field of that name. A plain word in prose is not a reference: `poll` is also English.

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


def changed_names(diff: str) -> tuple[set[str], set[str], set[str]]:
    """(net added, net removed, removed anywhere) public names; a name that only moved is in
    neither of the first two."""
    seen: dict[str, set[str]] = {"+": set(), "-": set()}
    for line in diff.splitlines():
        if match := _DEF.match(line):
            name = match.group(2) or match.group(3)
            if not name.startswith(("test_", "_")):
                seen[match.group(1)].add(name)
    return seen["+"] - seen["-"], seen["-"] - seen["+"], seen["-"]


Module = tuple[str, ...]                  # ("aibroker", "services", "compare")


def module_of(path: str) -> Module:
    """src/aibroker/services/compare.py -> ("aibroker", "services", "compare")."""
    parts = tuple(path.removesuffix(".py").split("/"))[1:]
    return parts[:-1] if parts and parts[-1] == "__init__" else parts


def definitions(src: Path) -> dict[Module, set[str]]:
    """What every module and package of src/ defines: functions and classes at any depth,
    module- and class-level variables / fields, and (for a package) its submodules."""
    found: dict[Module, set[str]] = {}
    for path in src.rglob("*.py"):
        module = module_of("src/" + path.relative_to(src).as_posix())
        for depth in range(1, len(module)):
            found.setdefault(module[:depth], set()).add(module[depth])
        names = found.setdefault(module, set())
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
    return found


def modules_at(rev: str) -> set[Module]:
    """Modules and packages that existed under src/ at `rev` (a removed module still counts
    as one, so that a reference qualified with it is recognised)."""
    found: set[Module] = set()
    for path in _git("ls-tree", "-r", "--name-only", rev, "--", "src").splitlines():
        if path.endswith(".py"):
            module = module_of(path)
            found.update(module[:depth] for depth in range(1, len(module) + 1))
    return found


def _word(name: str) -> str:
    return rf"(?<![A-Za-z0-9_]){name}(?![A-Za-z0-9_])"


def mentioned(name: str, text: str) -> bool:
    return re.search(_word(name), text) is not None


def _parts(qualifier: str) -> Module:
    """"services.compare." / "services/compare.py::" -> ("services", "compare")."""
    parts = [p for p in re.split(r"\.py(?![A-Za-z0-9_])|::|[./:]", qualifier) if p]
    return tuple(parts[1:] if parts[:1] == ["src"] else parts)


def references(name: str, text: str) -> set[Module]:
    """The qualifiers under which `text` writes `name` as code; () for a bare `name`."""
    found: set[Module] = set()
    whole = re.compile(rf"((?:[\w./:]*(?:\.|::))?){name}(?:\(.*\))?")
    call = re.compile(rf"(?<![A-Za-z0-9_])((?:[A-Za-z_]\w*\.)*){name}\(")
    from_import = re.compile(r"\bfrom\s+([\w.]+)\s+import\s+(\([^)]*\)|[^\n#`]*)")
    plain_import = re.compile(rf"\bimport\s+((?:[A-Za-z_]\w*\.)+){name}(?![A-Za-z0-9_])")

    def code(block: str) -> None:
        found.update(_parts(m.group(1)) for m in call.finditer(block))
        found.update(_parts(m.group(1)) for m in from_import.finditer(block)
                     if mentioned(name, m.group(2)))
        found.update(_parts(m.group(1)) for m in plain_import.finditer(block))

    # odd chunks between fence lines are code blocks
    for index, chunk in enumerate(_FENCE.split(text)):
        if index % 2:
            code(chunk)
            continue
        for span in _SPAN.findall(chunk):
            if match := whole.fullmatch(span.strip()):
                found.add(_parts(match.group(1)))
            else:
                code(span)
    return found


def named_module(qualifier: Module, modules: set[Module]) -> Module | None:
    """The leading part of `qualifier` that is a module of src/ (`compare.Tracker` -> `compare`);
    None when it is something else (a variable, a class, a JSON path)."""
    for length in range(len(qualifier), 0, -1):
        head = qualifier[:length]
        if any(module[-length:] == head for module in modules):
            return head
    return None


def orphans(removed: set[str], net_removed: set[str], docs: list[str],
            now: dict[Module, set[str]], before: set[Module]) -> set[str]:
    modules = before | set(now)
    alive = set().union(*now.values(), *now.keys()) if now else set()
    stale: set[str] = set()
    for name in removed:
        for qualifier in set().union(*(references(name, doc) for doc in docs)):
            module = named_module(qualifier, modules)
            if module is None:
                if name in net_removed and name not in alive:
                    stale.add(name)
            elif not any(name in names for key, names in now.items()
                         if key[-len(module):] == module):
                stale.add(name)
    return stale


def main(base: str, head: str, root: Path = Path(".")) -> int:
    if "docs-not-needed" in _git("log", "--format=%B", f"{base}..{head}").lower():
        print("::notice::'docs-not-needed' marker - skip docs name-sync")
        return 0
    added, removed, gone_lines = changed_names(
        _git("diff", base, head, "--", ":(glob)src/**/*.py"))
    docs = [p.read_text(encoding="utf-8", errors="replace")
            for p in sorted((root / "docs").rglob("*")) if p.is_file()]
    failures: list[str] = []
    if added:
        print("Added public names:", " ".join(sorted(added)))
        failures += [f"Added public symbol '{name}' not mentioned anywhere in docs/"
                     for name in sorted(added) if not any(mentioned(name, d) for d in docs)]
    if removed:
        print("Removed public names:", " ".join(sorted(removed)))
    if gone_lines:
        stale = orphans(gone_lines, removed, docs, definitions(root / "src"), modules_at(base))
        failures += [f"Removed symbol '{name}' still referenced as code in docs/ (orphan)"
                     for name in sorted(stale)]
    for failure in failures:
        print(f"::error::{failure}")
    if not failures:
        print("docs name-sync passed")
    return 1 if failures else 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: docs_name_sync.py BASE HEAD")
    sys.exit(main(sys.argv[1], sys.argv[2]))
