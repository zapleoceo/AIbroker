"""Repository paths held by an executor run. Missing paths reserve the whole project."""
from __future__ import annotations

MAX_EXECUTOR_PATHS = 64
_MAX_PATH_LENGTH = 512


def normalize_paths(paths: list[str]) -> list[str]:
    if len(paths) > MAX_EXECUTOR_PATHS:
        raise ValueError("too many executor paths")
    normalized = set()
    for raw in paths:
        path = raw.rstrip("/")
        if (len(raw) > _MAX_PATH_LENGTH or not path or ":" in path or "\\" in path
                or any(ord(c) < 32 or ord(c) == 127 for c in path)
                or any(part in {"", ".", ".."} for part in path.split("/"))):
            raise ValueError("executor paths must be repository-relative files or directories")
        normalized.add(path)
    return sorted(normalized)


def _contains(root: str, path: str) -> bool:
    return path == root or path.startswith(root + "/")


def paths_overlap(left: list[str], right: list[str]) -> bool:
    if not left or not right:
        return True
    return any(_contains(a, b) or _contains(b, a)
               for a in map(str.casefold, left) for b in map(str.casefold, right))


def outside_reservation(paths: list[str], reserved: list[str]) -> bool:
    return bool(reserved) and any(not any(_contains(root, path) for root in reserved) for path in paths)
