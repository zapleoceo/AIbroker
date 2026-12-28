"""The test tools of the worker image are the versions the project locks (docs/agent-runs.md)."""
from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).parents[1]


def test_a_codex_run_gets_the_locked_test_tools() -> None:
    dockerfile = (ROOT / "infra/agent-worker/Dockerfile").read_text(encoding="utf-8")
    locked = {p["name"]: p["version"] for p in tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))["package"]
              if "version" in p}
    for name in ("pytest", "pytest-asyncio", "aiosqlite"):
        assert re.findall(rf"(?<![\w-]){name}==(\S+)", dockerfile) == [locked[name]]
    assert dockerfile.index("pytest==") < dockerfile.index("USER app")
