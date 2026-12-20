"""Asks the worker's own CLI whether its subscription login works.

Claude: `claude auth status` (JSON). Codex: `account/read` over `codex app-server`, the
official account query, so the mailbox and plan are known without opening auth.json.
Both run with the same minimal environment as a real run (no DB URL, no broker secret).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
from collections.abc import AsyncIterator
from typing import Any

from aibroker.agent.codex_cli import CONFIG_OVERRIDES, codex_env
from aibroker.agent.login_identity import LoginReport, parse_claude_status, parse_codex_account
from aibroker.agent.real_cli import cli_env
from aibroker.providers.subscription_families import subscription_family

PROBE_TIMEOUT_S = 40.0
_MODEL_LIST_PAGE_SIZE = 50
_MODEL_LIST_MAX_PAGES = 8
_INIT_PARAMS = {"clientInfo": {"name": "aibroker", "title": "AIbroker", "version": "1"},
                "capabilities": {"experimentalApi": True}}


def codex_overrides() -> list[str]:
    """`-c` pairs that make a login/probe use the runs' file credential store and ChatGPT-only
    login (never an API key)."""
    out: list[str] = []
    for override in CONFIG_OVERRIDES:
        if override.startswith(("cli_auth_credentials_store", "forced_login_method")):
            out += ["-c", override]
    return out


async def kill_group(proc: asyncio.subprocess.Process) -> None:
    """Kill the CLI and everything it spawned. `codex app-server` starts helpers that inherit our
    pipes; killing only the main pid left them open, so `wait()` never returned (prod
    2026-11-11: every Codex probe hit the timeout although the answer came in < 1 s)."""
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError, AttributeError):
        os.killpg(proc.pid, signal.SIGKILL)   # AttributeError: no process groups on Windows
    with contextlib.suppress(ProcessLookupError):
        proc.kill()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), 5)


async def probe_claude(binary: str = "claude") -> LoginReport:
    proc = await asyncio.create_subprocess_exec(
        binary, "auth", "status", stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, env=cli_env(),
        start_new_session=True)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=PROBE_TIMEOUT_S)
    except TimeoutError:
        await kill_group(proc)
        return LoginReport(False, detail="`claude auth status` timed out", failed=True)
    return parse_claude_status(out.decode(errors="replace"))


class _CodexProbe:
    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self.proc = proc

    async def send(self, message: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write((json.dumps(message) + "\n").encode())
        await self.proc.stdin.drain()

    async def request(self, request_id: int, method: str,
                      params: dict[str, Any]) -> dict[str, Any] | None:
        assert self.proc.stdout is not None
        await self.send({"id": request_id, "method": method, "params": params})
        while raw := await self.proc.stdout.readline():
            with contextlib.suppress(ValueError):
                message = json.loads(raw)
                if (isinstance(message, dict) and type(message.get("id")) is int
                        and message["id"] == request_id and "method" not in message):
                    result = message.get("result")
                    return result if isinstance(result, dict) and "error" not in message else None
        return None


@contextlib.asynccontextmanager
async def _codex_probe(binary: str) -> AsyncIterator[_CodexProbe | None]:
    proc = await asyncio.create_subprocess_exec(
        binary, "app-server", *codex_overrides(), stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        env=codex_env(), cwd="/tmp", limit=1 << 20, start_new_session=True)
    try:
        rpc = _CodexProbe(proc)
        if await rpc.request(1, "initialize", _INIT_PARAMS) is None:
            yield None
        else:
            await rpc.send({"method": "initialized", "params": {}})
            yield rpc
    finally:
        await kill_group(proc)


async def _codex_account(binary: str) -> dict[str, Any] | None:
    async with _codex_probe(binary) as rpc:
        return await rpc.request(2, "account/read", {}) if rpc else None


async def _codex_models(binary: str) -> tuple[str, ...] | None:
    async with _codex_probe(binary) as rpc:
        if rpc is None:
            return None
        account = await rpc.request(2, "account/read", {})
        if not parse_codex_account(account).logged_in:
            return None
        models: set[str] = set()
        seen: set[str] = set()
        params: dict[str, Any] = {"limit": _MODEL_LIST_PAGE_SIZE, "includeHidden": False}
        for page in range(_MODEL_LIST_MAX_PAGES):
            result = await rpc.request(page + 3, "model/list", params)
            entries = result.get("data") if result is not None else None
            if not isinstance(entries, list) or len(entries) > _MODEL_LIST_PAGE_SIZE:
                return None
            for entry in entries:
                model = entry.get("model") if isinstance(entry, dict) else None
                if (isinstance(model, str) and entry.get("hidden") is False
                        and subscription_family(f"codex-sub/{model}")):
                    models.add(model)
            cursor = result.get("nextCursor")
            if cursor is None:
                return tuple(sorted(models))
            if not isinstance(cursor, str) or not cursor or len(cursor) > 512 or cursor in seen:
                return None
            seen.add(cursor)
            params["cursor"] = cursor
    return None


async def probe_codex_models(binary: str = "codex") -> tuple[str, ...] | None:
    """Canonical visible candidates from a worker's ChatGPT CLI. Listing is not entitlement."""
    try:
        return await asyncio.wait_for(_codex_models(binary), timeout=PROBE_TIMEOUT_S)
    except (TimeoutError, OSError, ValueError):  # timeout, process unavailable, invalid frame
        return None


async def probe_codex(binary: str = "codex") -> LoginReport:
    try:
        result = await asyncio.wait_for(_codex_account(binary), timeout=PROBE_TIMEOUT_S)
    except TimeoutError:
        return LoginReport(False, detail="`codex app-server` account/read timed out", failed=True)
    except OSError as exc:
        return LoginReport(False, detail=f"codex not runnable: {exc.__class__.__name__}",
                           failed=True)
    if result is None:
        return LoginReport(False, detail="`codex app-server` gave no account/read answer",
                           failed=True)
    return parse_codex_account(result)


async def probe(provider: str) -> LoginReport:
    return await (probe_claude() if provider == "claude-sub" else probe_codex())
