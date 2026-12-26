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
import time
from pathlib import Path

from aibroker.agent import opencode_box as ob
from aibroker.agent import opencode_runner as runner
from aibroker.agent.opencode_tools import SERVER, ToolServer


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
    space = box.scratch / "space"
    env, run = box._env(box.live, space), space / "run"
    for folder in (run, space / "tmp"):
        folder.mkdir(parents=True)

    def run_cli(*args):
        done = subprocess.run(["opencode", *args], env=env, cwd=run, stdin=subprocess.DEVNULL, timeout=60,
                              capture_output=True, text=True)
        return ob._ANSI.sub("", done.stdout)

    print(run_cli("--version").strip())
    # the CLI drops a policy statement it does not understand with only a warning
    loaded = json.loads(run_cli("--standalone", "debug", "config"))
    assert [p for part in loaded for p in part.get("info", {}).get("policies", [])] == ob.POLICY["policies"]
    assert [p for part in loaded for p in part.get("info", {}).get("permissions", [])] == ob.POLICY["permissions"]
    assert "Integration not found" in run_cli("--standalone", "auth", "login", "anthropic", "--method", "key")


async def task():
    """The CLI's server and one task without a sign-in: no model can answer, nothing can be paid."""
    box = ob.Box(Path("/scratch/check/home"), Path("/scratch/check/run"))
    async with box._server() as server:
        assert (await server.ask("GET", runner.LIMITS_PATH))["data"] is None
        try:
            await runner.ask_limits(server)
            raise AssertionError("limits without a sign-in")
        except ob.Refused as exc:
            assert str(exc) == "no_limits"
        run = ob.Run(1, "opencode-go/kimi-k2.5", "say hello")
        try:
            await box._cli_task(run, server)
            raise AssertionError("a task without a sign-in")
        except ob.Refused as exc:
            print("task without a sign-in:", exc, run.steps, sorted({e["type"] for e in run.events}))
        assert run.steps == 0
        models: set[tuple[str, str]] = set()
        await runner.answered_models(server, models, run.owns)
        print("models:", models)
        await runner.forget_sessions(server, run.owns)
        assert (await server.ask("GET", "/api/session?limit=200"))["data"] == []
        print("memory with a task", int(Path("/sys/fs/cgroup/memory.current").read_text()) >> 20, "MiB")
    print("home after a task", ob._size(box.live), "bytes")


async def tools():
    """The most tasks at a time, each with tools of a client: every CLI takes our server and its tools."""
    box = ob.Box(Path("/scratch/check/home"), Path("/scratch/check/run"))
    declared = [{"name": "catalog_search", "description": "Search", "inputSchema": {"type": "object"}}]

    async def one():
        async with ToolServer(declared, lambda *call: None) as mine, box._server(mine.config()) as server:
            asked, reply = [], mine.reply

            async def spy(message):
                asked.append(message.get("method"))
                return await reply(message)

            mine.reply = spy
            for _ in range(60):
                listed = (await server.ask("GET", "/api/mcp"))["data"]
                if [s["status"]["status"] for s in listed if s["name"] == SERVER] == ["connected"]:
                    break
                await asyncio.sleep(0.5)
            else:
                raise AssertionError(f"tools of the client: {listed} {asked}")
            assert "tools/list" in asked, asked
            await everyone.wait()       # all of them are alive at this moment

    everyone = asyncio.Barrier(ob.RUNS_MAX)
    await asyncio.gather(*(one() for _ in range(ob.RUNS_MAX)))
    print("tools of a client: connected in", ob.RUNS_MAX, "tasks at a time")


assert ob.policy_in_place(ob.POLICY_FILE)
assert ask("GET", "/v1/status")["reason"] == "signed_out"
asyncio.run(cli())
asyncio.run(task())
asyncio.run(tools())
assert ask("GET", "/v1/run/check")["error"] == "signed_out"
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
