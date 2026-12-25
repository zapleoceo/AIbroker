"""CI check of the built image, run inside the container (.github/workflows/opencode-image.yml).

    docker exec -i aibroker-agent-opencode python -I - < infra/opencode-worker/check_image.py

Asks the real CLI for a sign-in link and cancels it: nobody signs in, no model is called. The link and
the code are not printed.
"""
import asyncio
import http.client
import json
import socket
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, "/opt/opencode")
import opencode_box as ob  # noqa: E402


def ask(method, path, body=None):
    conn = http.client.HTTPConnection("opencode", timeout=100)
    conn.sock = socket.socket(socket.AF_UNIX)
    conn.sock.settimeout(100)
    conn.sock.connect(str(ob.SOCKET))
    conn.request(method, path, json.dumps(body) if body else None)
    return json.loads(conn.getresponse().read())


async def cli():
    """The real CLI under our policy, in a home that is not empty."""
    box = ob.Box(Path("/scratch/check/home"), Path("/scratch/check/run"))
    box.live.mkdir(parents=True)
    (box.live / "x").touch()
    started = time.monotonic()
    assert ob.account_status(await box._accounts(box.live))["reason"] == "signed_out"
    print(f"status by the CLI: {time.monotonic() - started:.1f} s, home {ob._size(box.live)} bytes")
    assert not any(box.scratch.iterdir()), "files are left after a run"
    env, run = box._env(box.live), box.scratch / "run"
    for folder in (run, box.scratch / "tmp"):
        folder.mkdir()

    def run_cli(*args):
        done = subprocess.run(["opencode", *args], env=env, cwd=run, stdin=subprocess.DEVNULL, timeout=60,
                              capture_output=True, text=True)
        return ob._ANSI.sub("", done.stdout)

    print(run_cli("--version").strip())
    # the CLI drops a policy statement it does not understand with only a warning
    loaded = json.loads(run_cli("--standalone", "debug", "config"))
    assert [p for part in loaded for p in part.get("info", {}).get("policies", [])] == ob.POLICY["policies"]
    assert "Integration not found" in run_cli("--standalone", "auth", "login", "anthropic", "--method", "key")


assert ob.policy_in_place(ob.POLICY_FILE)
assert ask("GET", "/v1/status")["reason"] == "signed_out"
asyncio.run(cli())
login = ask("POST", "/v1/login", {"id": 1})
for _ in range(120):
    login = ask("GET", "/v1/login")
    if login["state"] != ob.STARTING:
        break
    time.sleep(0.5)
print("sign-in", login["state"], login["error"])
assert login["state"] == ob.AWAITING and ob.clean_link(login["url"]) and ob.clean_code(login["code"])
time.sleep(5)       # the memory of a waiting CLI is part of the peak
assert ask("POST", "/v1/login/cancel", {"id": 1})["state"] == ob.CANCELLED
assert ask("GET", "/v1/status")["reason"] == "signed_out"
assert not any(Path("/scratch").iterdir()), "files are left after a sign-in"
for name in ("memory.peak", "memory.current"):
    print(name, int(Path("/sys/fs/cgroup", name).read_text()) >> 20, "MiB")
