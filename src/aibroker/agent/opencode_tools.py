"""Tools the Broker's client declared for a task, offered to the OpenCode CLI as one MCP server on the
loopback of the agent-opencode container (docs/opencode-login.md, "Tools of the client").

Nothing is executed here: a call becomes an event of the run and waits until the api brings the client's
result. Standard library only, like opencode_box.py.
"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import re
import secrets
from collections.abc import Callable
from http import HTTPStatus
from typing import Any

SERVER = "broker"
PREFIX = f"{SERVER}_"                   # the CLI names a tool <server>_<tool>
PROTOCOL = "2025-06-18"
TOOLS_MAX = 64
BODY_LIMIT = 256 * 1024
EXECUTION_MS = 7_500_000                # the api limits the wait itself
_NAME = re.compile(r"[A-Za-z0-9_-]{1,51}")


def clean_tools(tools: object) -> list[dict[str, Any]]:
    """The declared tools as MCP lists them; ValueError for anything else."""
    if tools is None:
        return []
    if not isinstance(tools, list) or len(tools) > TOOLS_MAX:
        raise ValueError("tools")
    out = []
    for tool in tools:
        if (not isinstance(tool, dict) or not isinstance(tool.get("name"), str)
                or _NAME.fullmatch(tool["name"]) is None or not isinstance(tool.get("inputSchema"), dict)
                or not isinstance(tool.get("description"), str)):
            raise ValueError("tool")
        out.append({key: tool[key] for key in ("name", "description", "inputSchema")})
    if len({tool["name"] for tool in out}) != len(out):
        raise ValueError("tool names")
    return out


class ToolServer:
    """`announce(call_id, name, arguments)` tells the api about a call; `answer()` ends the wait."""

    def __init__(self, tools: list[dict[str, Any]], announce: Callable[[int, str, Any], None]) -> None:
        self.tools, self.announce = tools, announce
        self._token = secrets.token_urlsafe(32)
        self._turn = asyncio.Lock()         # the client answers one call at a time
        self._calls = 0
        self._waiting: tuple[int, asyncio.Future[tuple[str, bool]]] | None = None
        self._server: asyncio.Server | None = None

    async def __aenter__(self) -> ToolServer:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0, limit=16 * 1024)
        return self

    async def __aexit__(self, *_: object) -> None:
        assert self._server is not None
        self._server.close()
        if self._waiting is not None:
            self._waiting[1].cancel()

    def config(self) -> dict[str, Any]:
        """The CLI's setting that adds this server."""
        assert self._server is not None
        port = self._server.sockets[0].getsockname()[1]
        return {"mcp": {"servers": {SERVER: {
            "type": "remote", "url": f"http://127.0.0.1:{port}/mcp",
            "headers": {"Authorization": f"Bearer {self._token}"}, "oauth": False, "protocol": "legacy",
            "codemode": False, "pool": False, "timeout": {"execution": EXECUTION_MS}}}}}

    def answer(self, call_id: int, text: str, error: bool) -> bool:
        """False when this call does not wait."""
        if self._waiting is None or self._waiting[0] != call_id or self._waiting[1].done():
            return False
        self._waiting[1].set_result((text, error))
        return True

    async def _call(self, name: str, arguments: Any) -> dict[str, Any]:
        async with self._turn:
            self._calls += 1
            waiting = asyncio.get_running_loop().create_future()
            self._waiting = (self._calls, waiting)
            self.announce(self._calls, name, arguments)
            try:
                text, error = await waiting
            finally:
                self._waiting = None
        return {"content": [{"type": "text", "text": text}], "isError": error}

    async def reply(self, message: object) -> dict[str, Any] | None:
        """The JSON-RPC answer; None for a notification."""
        if not isinstance(message, dict):
            raise ValueError("message")
        method, params = message.get("method"), message.get("params")
        params = params if isinstance(params, dict) else {}
        if message.get("id") is None:
            return None
        out: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"], "result": {}}
        if method == "initialize":
            version = params.get("protocolVersion")
            out["result"] = {"protocolVersion": version if isinstance(version, str) else PROTOCOL,
                             "capabilities": {"tools": {}}, "serverInfo": {"name": SERVER, "version": "1"}}
        elif method == "tools/list":
            out["result"] = {"tools": self.tools}
        elif method == "tools/call" and isinstance(params.get("name"), str):
            arguments = params.get("arguments")
            out["result"] = await self._call(params["name"], {} if arguments is None else arguments)
        elif method != "ping":
            del out["result"]
            out["error"] = {"code": -32601, "message": "method not found"}
        return out

    async def _answer_http(self, reader: asyncio.StreamReader) -> tuple[int, bytes]:
        lines = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
        method = lines[0].split(" ")[0]
        headers = {key.strip().lower(): value.strip() for key, _, value in
                   (line.partition(":") for line in lines[1:] if line)}
        if not hmac.compare_digest(headers.get("authorization", "").encode(), f"Bearer {self._token}".encode()):
            return 401, b""
        if method != "POST":                # no stream of server messages and no session to delete
            return 405, b""
        length = int(headers.get("content-length", "-1"))
        if not 0 <= length <= BODY_LIMIT:
            return 413, b""
        answer = await self.reply(json.loads(await reader.readexactly(length)))
        return (202, b"") if answer is None else (200, json.dumps(answer).encode())

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            code, body = await self._answer_http(reader)
        except (ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            code, body = 400, b""
        except (asyncio.CancelledError, ConnectionError):       # the run is over
            writer.close()
            return
        with contextlib.suppress(ConnectionError):
            kind = "Content-Type: application/json\r\n" if body else ""
            writer.write(f"HTTP/1.1 {code} {HTTPStatus(code).phrase}\r\n{kind}Content-Length: {len(body)}\r\n"
                         "Connection: close\r\n\r\n".encode() + body)
            await writer.drain()
        writer.close()
