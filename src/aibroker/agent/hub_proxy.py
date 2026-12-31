"""The tools of the Vera hub for an executor run, the same way for every CLI (docs/agent-runs.md, "Vera hub").

The worker reads the hub token of its executor and calls the hub itself. The CLI gets a server on the loopback
of this container with a key made for this one run, so the hub token never reaches the CLI, its commands, its
files or its arguments. The tools, the rules for using them and the rights come from the hub, by the name of
the executor: here nothing depends on the CLI.
"""
from __future__ import annotations

import contextlib
import logging
import re
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import httpx

from aibroker.agent.opencode_tools import PROTOCOL, ToolServer
from aibroker.config import get_settings

log = logging.getLogger(__name__)

SERVER = "vera"
KEY_ENV = "BROKER_HUB_KEY"              # the key of the loopback server, not the hub token
START_TIMEOUT_S = 15.0                  # the hub answers late: the run starts without it
CALL_TIMEOUT_S = 600.0
RESULT_LIMIT = 4 * 1024 * 1024
UNAVAILABLE = "The Vera hub did not answer. The call may have been executed: check before repeating it."
_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")


class HubError(Exception):
    """The hub refused or gave no usable answer; the text has no secrets."""


class HubProxy(ToolServer):
    def __init__(self, client: httpx.AsyncClient, tools: list[dict[str, Any]], rules: object = None) -> None:
        super().__init__(tools, lambda *_: None)
        self._client, self._rules = client, rules

    @property
    def url(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}/mcp"

    @property
    def env(self) -> dict[str, str]:
        return {KEY_ENV: self._token}

    @property
    def reads_office(self) -> bool:
        return any(str(tool.get("name", "")).endswith("__task_get") for tool in self.tools)

    async def reply(self, message: object) -> dict[str, Any] | None:
        out = await super().reply(message)
        if out and isinstance(message, dict) and message.get("method") == "initialize" and isinstance(self._rules, str):
            out["result"]["instructions"] = self._rules
        return out

    async def _call(self, name: str, arguments: Any) -> dict[str, Any]:
        try:
            return await _ask(self._client, "tools/call", {"name": name, "arguments": arguments})
        except HubError as exc:
            text = str(exc)
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("hub call %s failed: %s", name[:120], type(exc).__name__)
            text = UNAVAILABLE
        return {"content": [{"type": "text", "text": text}], "isError": True}


async def _ask(client: httpx.AsyncClient, method: str, params: dict[str, Any]) -> dict[str, Any]:
    response = await client.post(get_settings().HUB_MCP_URL, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    if response.status_code != 200:
        raise HubError(f"The Vera hub answered HTTP {response.status_code}.")
    if len(response.content) > RESULT_LIMIT:
        raise HubError("The answer of the Vera hub is too large: ask for less.")
    answer = response.json()
    if not isinstance(answer, dict):
        raise HubError("The Vera hub gave an unreadable answer.")
    result: Any = answer.get("result")
    if isinstance(result, dict):
        return result
    problem = answer.get("error")
    raise HubError(str(problem.get("message") if isinstance(problem, dict) else "unreadable answer")[:500])


def _token(name: str, folder: str) -> str | None:
    """The hub token of this executor; None (with a line in the log) without a usable file."""
    if _NAME.fullmatch(name) is None:
        log.warning("hub is off for this worker: AGENT_HUB_NAME is not an executor name")
        return None
    try:
        token = (Path(folder) / f"{name}.token").read_text("ascii").strip()
    except (OSError, ValueError) as exc:
        log.warning("hub is off for this run: no token of %s (%s)", name, type(exc).__name__)
        return None
    if not token or any(ch.isspace() for ch in token):
        log.warning("hub is off for this run: the token file of %s is not a token", name)
        return None
    return token


@contextlib.asynccontextmanager
async def open_hub(wanted: bool, transport: httpx.AsyncBaseTransport | None = None) -> AsyncIterator[HubProxy | None]:
    """The hub of one run, or None: the run then goes on without it."""
    s = get_settings()
    token = None
    if wanted and s.HUB_MCP_URL and s.AGENT_HUB_NAME:
        token = _token(s.AGENT_HUB_NAME, s.AGENT_HUB_TOKEN_DIR)
    if token is None:
        yield None
        return
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
               "MCP-Protocol-Version": PROTOCOL, "User-Agent": "aibroker-agent-worker/1"}
    async with httpx.AsyncClient(headers=headers, transport=transport,
                                 timeout=httpx.Timeout(START_TIMEOUT_S)) as client:
        found = await _tools(client)
        if found is None:
            yield None
            return
        tools, rules = found
        client.timeout = httpx.Timeout(CALL_TIMEOUT_S, connect=START_TIMEOUT_S)
        hub = HubProxy(client, tools, rules)
        async with hub:
            log.info("hub is on for this run: %s, %d tools", s.AGENT_HUB_NAME, len(tools))
            yield hub


async def _tools(client: httpx.AsyncClient) -> tuple[list[dict[str, Any]], object] | None:
    """What the hub offers this executor, and its rules."""
    try:
        rules = (await _ask(client, "initialize", {
            "protocolVersion": PROTOCOL, "capabilities": {},
            "clientInfo": {"name": "aibroker", "version": "1"}})).get("instructions")
        tools = (await _ask(client, "tools/list", {})).get("tools")
    except (HubError, httpx.HTTPError, ValueError) as exc:
        log.warning("hub is off for this run: %s", exc if isinstance(exc, HubError) else type(exc).__name__)
        return None
    if not isinstance(tools, list) or not all(isinstance(t, Mapping) and isinstance(t.get("name"), str) for t in tools):
        log.warning("hub is off for this run: unreadable tool list")
        return None
    if not tools:
        log.warning("hub is off for this run: the executor has no tools there")
        return None
    return tools, rules
