"""Optional, local-only Unix socket signal from Broker to a subscription worker.

The database remains authoritative. A missing socket merely leaves the existing
one-second polling path in charge of claiming queued jobs. The exception is
workspace-check (executor_check.py): its answer matters, so without the socket it is unavailable.
"""
from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import logging
import os
import stat
from http import HTTPStatus
from pathlib import Path

import httpx

from aibroker.agent.executor_check import CHECK_WAIT_S, CheckReply, check_workspace
from aibroker.providers.subscriptions import PROVIDERS, subscription_models

log = logging.getLogger(__name__)

RPC_SOCKETS = {
    "agent:claude": Path("/run/aibroker-agent-rpc/claude/worker.sock"),
    "agent:codex": Path("/run/aibroker-agent-rpc/codex/worker.sock"),
}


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
    """Ask the worker of `capability` for a workspace check -> (HTTP status, body)."""
    path = RPC_SOCKETS.get(capability)
    unavailable: CheckReply = (503, {"error": "the executor worker is not reachable"})
    if path is None or not path.exists():
        return unavailable
    try:
        transport = httpx.AsyncHTTPTransport(uds=str(path))
        limit = httpx.Timeout(CHECK_WAIT_S + 5.0, connect=2.0)
        async with httpx.AsyncClient(transport=transport, timeout=limit) as client:
            reply = await client.post("http://worker/internal/v1/workspace-check",
                                      json={"project_id": project_id, "project_key": project_key})
        body = reply.json()
    except httpx.ReadTimeout:
        return 504, {"error": "workspace_check_timeout: no answer from the worker"}
    except (httpx.HTTPError, OSError, ValueError):
        log.warning("workspace check: worker RPC unavailable for %s", capability)
        return unavailable
    if reply.status_code in (400, 404) or not isinstance(body, dict):   # an older worker image
        return 503, {"error": "the executor worker does not support workspace checks"}
    return reply.status_code, body


def _reply(status: int, payload: dict[str, object]) -> bytes:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return (f"HTTP/1.1 {status} {HTTPStatus(status).phrase}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode() + body


async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                  capability: str, wake: asyncio.Event) -> None:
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
        if method == "GET" and path == "/internal/v1/health":
            response = _reply(200, {"ready_for_queue": True, "capability": capability})
        elif method == "GET" and path == "/internal/v1/provider":
            provider = next(name for name, cap in PROVIDERS.items() if cap == capability)
            candidates = [spec.id for spec in subscription_models()
                          if spec.provider == provider]
            response = _reply(200, {
                "provider": provider, "capability": capability,
                "candidate_models": candidates,
                "job_features": {"text": True, "tools": False, "vision": False},
                "statuses": ["pending", "waiting_quota", "running", "completed", "failed",
                             "cancelled", "timed_out"],
            })
        elif method == "POST" and path == "/internal/v1/wake":
            value = json.loads(body)
            job_id = value.get("job_id") if isinstance(value, dict) else None
            if type(job_id) is not int or job_id <= 0:
                raise ValueError("invalid job_id")
            wake.set()
            response = _reply(202, {"accepted": True})
        elif method == "POST" and path == "/internal/v1/workspace-check":
            value = json.loads(body)
            value = value if isinstance(value, dict) else {}
            project_id, project_key = value.get("project_id"), value.get("project_key")
            if type(project_id) is not int or not isinstance(project_key, str):
                raise ValueError("invalid workspace check")
            response = _reply(*await check_workspace(capability, project_id, project_key))
        else:
            response = _reply(404, {"error": "not_found"})
    except (ValueError, UnicodeError, asyncio.IncompleteReadError,
            asyncio.LimitOverrunError, TimeoutError):
        response = _reply(400, {"error": "bad_request"})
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


def _log_polling_only(capability: str, path: Path) -> None:
    log.warning("worker RPC not mounted: capability=%s socket=%s mode=polling only "
                "(RPC dir read-only / not mounted); instant wake is inactive, "
                "database polling claims jobs", capability, path)


async def start_worker_rpc(capability: str, wake: asyncio.Event) -> asyncio.AbstractServer | None:
    """Listen only when the approved worker-only RPC volume is mounted correctly."""
    path = RPC_SOCKETS.get(capability)
    if path is None or not path.parent.is_dir():
        return None
    directory = path.parent.stat()
    if directory.st_uid != os.getuid() or stat.S_IMODE(directory.st_mode) != 0o700:
        raise RuntimeError("worker RPC directory must be owned by worker uid and mode 0700")
    if os.path.lexists(path):
        existing = path.lstat()
        if not stat.S_ISSOCK(existing.st_mode) or existing.st_uid != os.getuid():
            raise RuntimeError("worker RPC path is not an owned socket")
    try:
        if os.path.lexists(path):
            path.unlink()
        server = await asyncio.start_unix_server(
            lambda r, w: _handle(r, w, capability, wake), path=str(path), limit=4096)
    except OSError as exc:
        if exc.errno != errno.EROFS:
            raise  # only the expected read-only mount is a mode; everything else stays an error
        _log_polling_only(capability, path)
        return None
    path.chmod(0o600)
    return server


async def stop_worker_rpc(server: asyncio.AbstractServer | None, capability: str) -> None:
    if server is None:
        return
    server.close()
    await server.wait_closed()
    path = RPC_SOCKETS[capability]
    if os.path.lexists(path) and stat.S_ISSOCK(path.lstat().st_mode) and path.lstat().st_uid == os.getuid():
        path.unlink()
