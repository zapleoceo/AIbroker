"""Optional, local-only Unix socket signal from Broker to a subscription worker.

The database remains authoritative. A missing socket merely leaves the existing
one-second polling path in charge of claiming queued jobs. The exception is
workspace-check (executor_check.py) and cloud-launch (codex_cloud.py): their answers matter, so without
the socket they are unavailable.
"""
from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import logging
import os
import stat
from collections.abc import Awaitable, Callable
from functools import partial
from http import HTTPStatus
from pathlib import Path

import httpx

from aibroker.agent.codex_cloud import LAUNCH_WAIT_S, LaunchReply, launch_card
from aibroker.agent.constants import GIT_API_SOCKET, GIT_WORKER_SOCKET, RPC_SOCKETS
from aibroker.agent.executor_check import CHECK_WAIT_S, CheckReply, check_workspace
from aibroker.agent.executor_profile import uses_agent_git
from aibroker.providers.subscriptions import PROVIDERS, subscription_models

log = logging.getLogger(__name__)

Respond = Callable[[str, str, bytes], Awaitable[bytes]]      # method, path, body -> the raw reply


async def wake_worker(capability: str, job_id: int) -> None:
    """Best-effort hint after commit; never changes queue correctness or response."""
    path = RPC_SOCKETS.get(capability)
    if path is None or not path.exists():
        return
    try:
        transport = httpx.AsyncHTTPTransport(uds=str(path))
        async with httpx.AsyncClient(transport=transport, timeout=0.25) as client:
            await client.post("http://worker/internal/v1/wake", json={"job_id": job_id})
    except (httpx.HTTPError, OSError):
        log.debug("worker RPC wake unavailable for %s", capability)


async def request_workspace_check(capability: str, project_id: int,
                                  project_key: str) -> CheckReply:
    """Ask whoever has the project's git store for a workspace check -> (HTTP status, body): agent-git
    for Claude, the worker of `capability` otherwise."""
    path = GIT_API_SOCKET if capability in {"agent:claude", "agent:opencode"} else RPC_SOCKETS.get(capability)
    return await _ask_check(path, capability, project_id, project_key)


async def _ask_check(path: Path | None, capability: str, project_id: int,
                     project_key: str) -> CheckReply:
    unavailable: CheckReply = (503, {"error": "the executor worker is not reachable"})
    if path is None or not path.exists():
        return unavailable
    try:
        transport = httpx.AsyncHTTPTransport(uds=str(path))
        limit = httpx.Timeout(CHECK_WAIT_S + 5.0, connect=2.0)
        async with httpx.AsyncClient(transport=transport, timeout=limit) as client:
            reply = await client.post("http://worker/internal/v1/workspace-check",
                                      json={"capability": capability, "project_id": project_id,
                                            "project_key": project_key})
        body = reply.json()
    except httpx.ReadTimeout:
        return 504, {"error": "workspace_check_timeout: no answer from the worker"}
    except (httpx.HTTPError, OSError, ValueError):
        log.warning("workspace check: worker RPC unavailable for %s", capability)
        return unavailable
    if reply.status_code in (400, 404) or not isinstance(body, dict):   # an older worker image
        return 503, {"error": "the executor worker does not support workspace checks"}
    return reply.status_code, body


async def request_cloud_launch(card_id: str) -> LaunchReply:
    """Ask the Codex worker to start a cloud session for an Office card -> (HTTP status, body)."""
    path = RPC_SOCKETS["agent:codex"]
    unavailable: LaunchReply = (503, {"error": "the codex worker is not reachable"})
    unknown: LaunchReply = (504, {"error": "codex_cloud_timeout: no answer from the worker"})
    if not path.exists():
        return unavailable
    try:
        transport = httpx.AsyncHTTPTransport(uds=str(path))
        limit = httpx.Timeout(LAUNCH_WAIT_S + 5.0, connect=2.0)
        async with httpx.AsyncClient(transport=transport, timeout=limit) as client:
            reply = await client.post("http://worker/internal/v1/cloud-launch", json={"card_id": card_id})
        body = reply.json()
    except (httpx.ConnectError, httpx.ConnectTimeout):
        return unavailable
    except (httpx.HTTPError, OSError, ValueError):       # sent, but not answered: the session may exist
        log.warning("cloud launch: no answer from the codex worker")
        return unknown
    if reply.status_code in (400, 404) or not isinstance(body, dict):   # an older worker image
        return 503, {"error": "the codex worker does not support cloud launches"}
    return reply.status_code, body


def json_reply(status: int, payload: dict[str, object]) -> bytes:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return (f"HTTP/1.1 {status} {HTTPStatus(status).phrase}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode() + body


async def _respond(capability: str, wake: asyncio.Event, method: str, path: str, body: bytes) -> bytes:
    if method == "GET" and path == "/internal/v1/health":
        return json_reply(200, {"ready_for_queue": True, "capability": capability})
    if method == "GET" and path == "/internal/v1/provider":
        provider = next(name for name, cap in PROVIDERS.items() if cap == capability)
        candidates = [spec.id for spec in subscription_models()
                      if spec.provider == provider]
        return json_reply(200, {
            "provider": provider, "capability": capability,
            "candidate_models": candidates,
            "job_features": {"text": True, "tools": False, "vision": False},
            "statuses": ["pending", "waiting_quota", "running", "completed", "failed",
                         "cancelled", "timed_out"],
        })
    if method == "POST" and path == "/internal/v1/wake":
        value = json.loads(body)
        job_id = value.get("job_id") if isinstance(value, dict) else None
        if type(job_id) is not int or job_id <= 0:
            raise ValueError("invalid job_id")
        wake.set()
        return json_reply(202, {"accepted": True})
    if method == "POST" and path == "/internal/v1/workspace-check":
        value = json.loads(body)
        value = value if isinstance(value, dict) else {}
        project_id, project_key = value.get("project_id"), value.get("project_key")
        if type(project_id) is not int or not isinstance(project_key, str):
            raise ValueError("invalid workspace check")
        if uses_agent_git(capability):           # this worker has no key: agent-git answers
            return json_reply(*await _ask_check(GIT_WORKER_SOCKET, capability, project_id, project_key))
        return json_reply(*await check_workspace(capability, project_id, project_key))
    if method == "POST" and path == "/internal/v1/cloud-launch" and capability == "agent:codex":
        value = json.loads(body)
        card_id = value.get("card_id") if isinstance(value, dict) else None
        if not isinstance(card_id, str):
            raise ValueError("invalid cloud launch")
        return json_reply(*await launch_card(card_id))
    return json_reply(404, {"error": "not_found"})


async def _serve_one(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                     respond: Respond) -> None:
    try:
        header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=2.0)
        if len(header) > 4096:
            raise ValueError("oversize header")
        lines = header.decode("ascii").split("\r\n")
        method, path, version = lines[0].split(" ")
        if version != "HTTP/1.1":
            raise ValueError("unsupported HTTP version")
        lengths = [int(line.split(":", 1)[1].strip()) for line in lines[1:]
                   if line.lower().startswith("content-length:")]
        if len(lengths) > 1 or (lengths and not 0 <= lengths[0] <= 256):
            raise ValueError("invalid body length")
        body = await asyncio.wait_for(reader.readexactly(lengths[0]), timeout=2.0) if lengths else b""
        response = await respond(method, path, body)
    except (ValueError, UnicodeError, asyncio.IncompleteReadError,
            asyncio.LimitOverrunError, TimeoutError):
        response = json_reply(400, {"error": "bad_request"})
    except ConnectionError:
        response = b""      # the client is already gone
    # The API gives a wake call 0.25 s and hangs up: a reply nobody reads is not an error.
    try:
        with contextlib.suppress(ConnectionError):
            writer.write(response)
            await writer.drain()
    finally:
        writer.close()
        with contextlib.suppress(ConnectionError):
            await writer.wait_closed()


async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                  capability: str, wake: asyncio.Event) -> None:
    await _serve_one(reader, writer, partial(_respond, capability, wake))


def _log_polling_only(capability: str, path: Path) -> None:
    log.warning("worker RPC not mounted: capability=%s socket=%s mode=polling only "
                "(RPC dir read-only / not mounted); instant wake is inactive, "
                "database polling claims jobs", capability, path)


def claim_private_path(path: Path) -> None:
    """Make room for a socket only this uid can use; its directory must be a private volume."""
    directory = path.parent.stat()
    if directory.st_uid != os.getuid() or stat.S_IMODE(directory.st_mode) != 0o700:
        raise RuntimeError("worker RPC directory must be owned by worker uid and mode 0700")
    if os.path.lexists(path):
        existing = path.lstat()
        if not stat.S_ISSOCK(existing.st_mode) or existing.st_uid != os.getuid():
            raise RuntimeError("worker RPC path is not an owned socket")
        path.unlink()


async def listen_private(path: Path, respond: Respond) -> asyncio.AbstractServer:
    """Listen on a socket only this uid can use."""
    claim_private_path(path)
    server = await asyncio.start_unix_server(
        lambda r, w: _serve_one(r, w, respond), path=str(path), limit=4096)
    path.chmod(0o600)
    return server


async def close_private(server: asyncio.AbstractServer, path: Path) -> None:
    server.close()
    await server.wait_closed()
    if os.path.lexists(path) and stat.S_ISSOCK(path.lstat().st_mode) and path.lstat().st_uid == os.getuid():
        path.unlink()


async def start_worker_rpc(capability: str, wake: asyncio.Event) -> asyncio.AbstractServer | None:
    """Listen only when the approved worker-only RPC volume is mounted correctly."""
    path = RPC_SOCKETS.get(capability)
    if path is None or not path.parent.is_dir():
        return None
    try:
        return await listen_private(path, partial(_respond, capability, wake))
    except OSError as exc:
        if exc.errno != errno.EROFS:
            raise  # only the expected read-only mount is a mode; everything else stays an error
        _log_polling_only(capability, path)
        return None


async def stop_worker_rpc(server: asyncio.AbstractServer | None, capability: str) -> None:
    if server is not None:
        await close_private(server, RPC_SOCKETS[capability])
