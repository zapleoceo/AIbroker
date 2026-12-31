#!/usr/bin/env bash
# Supplement the full Postgres selection once per PR. Do not mount the checkout or its .git.
set -euo pipefail
files="$(jq -ce '.files[:3]' <<< "$TESTS")"
if [[ "$files" == '[]' ]]; then echo 'No related tests'; exit 0; fi
docker version --format 'Docker server {{.Server.Version}}'
test "$(git rev-parse HEAD)" = "$GITHUB_SHA"
packages="$PWD/.venv/lib/python3.12/site-packages"
test -d "$packages/aiosqlite"
tmp="$(mktemp -d)"
trap 'rm -rf -- "$tmp"' EXIT
mkdir "$tmp/tree" "$tmp/claude-state"
git archive "$GITHUB_SHA" | tar -x -C "$tmp/tree"
# A host-only fixture. Neither the directory nor the marker variable belongs in Docker.
printf '%s\n' '{"synthetic":true}' > "$tmp/claude-state/.credentials.json"
export CLAUDE_CONFIG_DIR="$tmp/claude-state" AIB_HOST_ONLY=synthetic
echo "Isolated tests at $GITHUB_SHA: $files"
docker run --rm -i --network none --read-only --user 10001:10001 --cap-drop ALL \
  --security-opt no-new-privileges --cpus 1 --memory 768m --memory-swap 768m --pids-limit 128 \
  --tmpfs /tmp:rw,exec,nosuid,nodev,size=192m,mode=1777 \
  --mount "type=bind,src=$tmp/tree,dst=/project,readonly" \
  --mount "type=bind,src=$packages,dst=/packages,readonly" \
  -w /project python:3.12-slim python -IB - "$CLAUDE_CONFIG_DIR" "$files" <<'PY'
import base64
import importlib.util
import json
import os
import socket
import subprocess
import sys
from pathlib import Path

# Isolated mode excludes both mounted trees from the base interpreter's search path.
assert importlib.util.find_spec("aiosqlite") is None
assert os.getuid() != 0 and {name for _, name in socket.if_nameindex()} <= {"lo"}
assert not {"AIB_HOST_ONLY", "CLAUDE_CONFIG_DIR", "GITHUB_TOKEN", "GH_TOKEN"} & os.environ.keys()
assert not any(Path(path).exists() for path in (
    sys.argv[1], ".git", "/home/app/claude-state", "/home/app/codex-state", "/var/run/docker.sock"))
env = dict(PATH=os.environ["PATH"], HOME="/tmp", PYTHONDONTWRITEBYTECODE="1",
           PYTHONPATH="/packages:/project/src", AIB_TEST_SANDBOX="1",
           TEST_DATABASE_URL="sqlite+aiosqlite:///:memory:", LITELLM_LOCAL_MODEL_COST_MAP="True",
           ADMIN_KEY="admin_test_key_for_ci_only", INTERNAL_SECRET="internal_test_secret",
           SESSION_SECRET="test-session-secret-not-for-prod", OWNER_TELEGRAM_ID="1",
           TOKEN_SECRET=base64.urlsafe_b64encode(os.urandom(32)).decode())
probe = Path("/tmp/test_dependency.py")
probe.write_text("""
import asyncio
import aiosqlite

def test_locked_dependency():
    assert aiosqlite.__file__.startswith('/packages/')
    async def query():
        async with aiosqlite.connect(':memory:') as db:
            assert await db.execute_fetchall('select 42') == [(42,)]
    asyncio.run(query())
""")
pytest = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
subprocess.run([*pytest, str(probe)], cwd="/tmp", env=env, check=True)
files = json.loads(sys.argv[2])
assert all(path.startswith("tests/") and path.endswith(".py") and
           Path(path).resolve().is_relative_to("/project/tests") for path in files)
os.execve(sys.executable, [*pytest, "--", *files], env)
PY
