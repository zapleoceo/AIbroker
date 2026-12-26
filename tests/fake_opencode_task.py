"""The task half of the OpenCode CLI's stand-in: `serve --stdio` and `run --server`.

`plan.json` beside the login home says what happens: `limits` (the answer's `data`), `lines` (what `run`
prints; SID stands for the session), `cost` and `provider` (what the CLI recorded), `files` (written to the
task's folder), `home` (bytes added to the login home), `hang`, `exit`, `calls` (tools of the client
`run` calls after its lines; it prints what they answered), `after` (lines printed after the calls).
"""
import base64
import json
import os
import pathlib
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DATA = pathlib.Path(os.environ["XDG_DATA_HOME"])
TOKEN = "Basic " + base64.b64encode(f"opencode:{os.environ['OPENCODE_PASSWORD']}".encode()).decode()


def plan() -> dict:
    return json.loads((DATA / ".." / "plan.json").read_text(encoding="utf-8"))


def note(text: str) -> None:
    with open(DATA / ".." / "calls.txt", "a", encoding="utf-8") as f:
        f.write(text + "\n")


class Handler(BaseHTTPRequestHandler):
    sessions: dict = {}
    asked = [0]

    def log_message(self, *args) -> None:
        pass

    def do(self) -> None:
        assert self.headers["Authorization"] == TOKEN
        path, answer = self.path.split("?")[0], None
        if path == "/api/experimental/usage/limits":
            answer = {"location": {}, "data": plan().get("limits")}
        elif path == "/api/model":      # empty at first, then the paid list, then the subscription's
            answers = plan().get("models", [[]])
            self.asked[0] += 1
            answer = {"data": answers[min(self.asked[0], len(answers)) - 1]}
        elif path == "/fake/run":
            self.sessions["ses_1"] = {"id": "ses_1", "cost": plan().get("cost", 0)}
            answer = json.loads(os.environ.get("OPENCODE_CONFIG_CONTENT", "{}"))
        elif path == "/api/session":
            if plan().get("silent_sessions"):
                self.send_error(500, "tok_SECRET")
                return
            answer = {"data": list(self.sessions.values()), "cursor": {}}
        elif path.endswith("/message"):
            first = "cursor=" not in self.path
            answer = {"data": [{"type": "user"}] if first else [{"type": "assistant", "model": {
                "id": "kimi", "providerID": plan().get("provider", "opencode-go")}}],
                "cursor": {"next": "p2"} if first else {}}
        elif self.command == "DELETE":
            note("deleted " + str(self.sessions.pop(path.rsplit("/", 1)[1])["id"]))
        body = json.dumps(answer).encode() if answer is not None else b""
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_DELETE = do


def call_tools(config: dict, calls: list) -> None:
    server = config["mcp"]["servers"]["broker"]
    assert server["type"] == "remote" and server["oauth"] is False and server["codemode"] is False

    def ask(method: str, params: dict, ident: int | None = 1) -> dict:
        body = json.dumps({"jsonrpc": "2.0", "method": method, "params": params} | ({"id": ident} if ident else {}))
        with urllib.request.urlopen(urllib.request.Request(server["url"], body.encode(), server["headers"])) as r:
            return json.loads(r.read() or b"{}")

    assert ask("initialize", {"protocolVersion": "2025-06-18"})["result"]["capabilities"] == {"tools": {}}
    assert ask("notifications/initialized", {}, None) == {}
    note("tools " + ",".join(t["name"] for t in ask("tools/list", {})["result"]["tools"]))
    with ThreadPoolExecutor() as pool:          # a model may ask for several at once
        for (name, _), reply in zip(calls, pool.map(
                lambda c: ask("tools/call", {"name": c[0], "arguments": c[1]}), calls), strict=True):
            result = reply["result"]
            print(json.dumps({"sessionID": "ses_1", "type": "tool_use", "part": {
                "id": "x", "tool": f"broker_{name}", "state": {"status": "completed", "output": "SECRET"}}}))
            print(json.dumps({"sessionID": "ses_1", "type": "text", "part": {
                "text": f"{name}: {result['content'][0]['text']} {result['isError']}"}}), flush=True)


def main(mode: str, args: list[str]) -> int:
    if args[0] == "serve":
        assert args == ["serve", "--stdio", "--port", "0"], args
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        print(json.dumps({"url": f"http://127.0.0.1:{server.server_port}"}), flush=True)
        server.serve_forever()
    assert args[2:6] == ["run", "--format", "json", "--model"] and args[7] == "--title", args
    note(f"run {args[6]} {sys.stdin.read()}")
    todo = plan()
    config = json.loads(urllib.request.urlopen(urllib.request.Request(
        args[1] + "/fake/run", method="POST", headers={"Authorization": TOKEN})).read())
    for name, text in todo.get("files", {}).items():
        pathlib.Path(name).parent.mkdir(parents=True, exist_ok=True)
        pathlib.Path(name).write_text(text, encoding="utf-8")
    if size := todo.get("home"):
        (DATA / "grown").write_bytes(b"x" * size)
    def say(lines: list) -> None:
        for line in lines:
            print(line if isinstance(line, str) else json.dumps({"sessionID": "ses_1", **line}), flush=True)

    say(todo["lines"])
    if todo.get("calls"):
        call_tools(config, todo["calls"])
    say(todo.get("after", []))
    if todo.get("hang"):
        time.sleep(60)
    return todo.get("exit", 0)
