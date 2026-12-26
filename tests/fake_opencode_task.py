"""The task half of the OpenCode CLI's stand-in: `serve --stdio` and `run --server`.

`plan.json` beside the login home says what happens: `limits` (the answer's `data`), `lines` (what `run`
prints; SID stands for the session), `cost` and `provider` (what the CLI recorded), `files` (written to the
task's folder), `home` (bytes added to the login home), `hang`, `exit`.
"""
import base64
import json
import os
import pathlib
import sys
import time
import urllib.request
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


def main(mode: str, args: list[str]) -> int:
    if args[0] == "serve":
        assert args == ["serve", "--stdio", "--port", "0"], args
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        print(json.dumps({"url": f"http://127.0.0.1:{server.server_port}"}), flush=True)
        server.serve_forever()
    assert args[2:6] == ["run", "--format", "json", "--model"] and args[7] == "--title", args
    note(f"run {args[6]} {sys.stdin.read()}")
    todo = plan()
    urllib.request.urlopen(urllib.request.Request(args[1] + "/fake/run", method="POST",
                                                  headers={"Authorization": TOKEN})).read()
    for name, text in todo.get("files", {}).items():
        pathlib.Path(name).parent.mkdir(parents=True, exist_ok=True)
        pathlib.Path(name).write_text(text, encoding="utf-8")
    if size := todo.get("home"):
        (DATA / "grown").write_bytes(b"x" * size)
    for line in todo["lines"]:
        print(line if isinstance(line, str) else json.dumps({"sessionID": "ses_1", **line}), flush=True)
    if todo.get("hang"):
        time.sleep(60)
    return todo.get("exit", 0)
