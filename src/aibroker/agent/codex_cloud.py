"""Worker side of POST /v1/agent/cloud-launches: one Codex Cloud session for one Office card.

Off until AGENT_CODEX_CLOUD_ENV_ID names the environment. The answer is the thread id, sent as soon as the
CLI prints it; the CLI client then goes on in the background until its session ends. The environment id,
the CLI's output and its error text are never logged or returned."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import signal
import tempfile
import time

from aibroker.agent.codex_cli import codex_env, read_auth_mode, read_last_refresh, refresh_due
from aibroker.agent.lock import session_lock
from aibroker.config import get_settings

log = logging.getLogger(__name__)

BINARY = "/opt/codex-cloud/bin/codex"
CARD_PATTERN = r"^(?:[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}|проверка)$"      # «проверка» = a sign-in test without a card
LAUNCH_WAIT_S = 40.0            # for the thread id; the API waits 5 s more, Office 50 s
REPEAT_S = 600.0                # Office gives a launched card back after this long
MAX_CLIENT_S = 4 * 3600.0       # a client that never ends must not stay for ever
ACTIVE_TURN = "remote thread already has an active turn"
PROMPT = ("Прочитай vera3/docs/cloud-task-prompt.md в репозитории zapleoceo/muai и выполни задание из блока text. "
          "Текст запуска: {card_id}")

LaunchReply = tuple[int, dict[str, object]]
_CARD = re.compile(CARD_PATTERN)
_ENV_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_THREAD_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_CLIENTS: dict[str, asyncio.Task[None]] = {}
_LAST_START: dict[str, float] = {}


def _thread_id(line: bytes) -> str | None:
    try:
        event = json.loads(line)
    except ValueError:
        return None
    if not isinstance(event, dict) or event.get("type") != "thread.started":
        return None
    found = event.get("thread_id")
    return found if isinstance(found, str) and _THREAD_ID.fullmatch(found) else None


def _refusal(env_id: str) -> str | None:
    if not env_id:
        return "codex_cloud_off: no cloud environment is configured"
    if not _ENV_ID.fullmatch(env_id):
        return "codex_cloud_off: the configured cloud environment id is malformed"
    if not get_settings().AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF:
        return "billing_mode_refused: paid continuation is not verified off"
    if read_auth_mode(os.environ.get("CODEX_HOME")) != "chatgpt":
        return "billing_mode_refused: the Codex login is not a ChatGPT subscription"
    return None


def _repeated(card_id: str) -> bool:
    now = time.monotonic()
    for old in [card for card, at in _LAST_START.items() if now - at >= REPEAT_S and card not in _CLIENTS]:
        del _LAST_START[old]
    return card_id in _LAST_START


async def _tail(stream: asyncio.StreamReader, kept: bytearray) -> None:
    while chunk := await stream.read(4096):
        kept.extend(chunk)
        del kept[:-8192]


async def _stop(proc: asyncio.subprocess.Process) -> None:
    """The whole process group: SIGTERM, a short grace, SIGKILL (also for children that outlived the CLI)."""
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGTERM)
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(proc.wait(), timeout=5.0)
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
    await proc.wait()


async def _talk(card_id: str, proc: asyncio.subprocess.Process, answer: asyncio.Future[LaunchReply]) -> None:
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    errors, active = bytearray(), False
    stderr = asyncio.create_task(_tail(proc.stderr, errors))
    try:
        with contextlib.suppress(ConnectionError):          # a CLI that refused at once reads no prompt
            proc.stdin.write(PROMPT.format(card_id=card_id).encode())
            await proc.stdin.drain()
        proc.stdin.close()
        async for line in proc.stdout:
            active = active or ACTIVE_TURN.encode() in line
            if not answer.done() and (found := _thread_id(line)):
                answer.set_result((200, {"thread_id": found}))
        code = await proc.wait()
        await stderr
    finally:
        stderr.cancel()
    active = active or ACTIVE_TURN.encode() in errors
    log.info("codex cloud client of card %s ended: exit=%s active_turn=%s", card_id, code, active)
    if not answer.done():
        answer.set_result((409, {"error": "codex_cloud_busy: the remote thread already has an active turn"})
                          if active else (502, {"error": f"codex_cloud_failed: no thread, exit code {code}"}))


async def _client(card_id: str, env_id: str, answer: asyncio.Future[LaunchReply]) -> None:
    """The CLI from start to end. Its HOME is an empty directory of its own; the login stays in CODEX_HOME."""
    home = tempfile.mkdtemp(prefix="codex-cloud-")
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            BINARY, "exec", "--cloud", "--env", env_id, "--skip-git-repo-check", "--json",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            cwd=home, env={**codex_env(), "HOME": home}, limit=1 << 24, start_new_session=True)
        async with asyncio.timeout(MAX_CLIENT_S):
            await _talk(card_id, proc, answer)
    except (OSError, ValueError, TimeoutError) as exc:      # the text may hold the argv: only its type is logged
        log.warning("codex cloud client of card %s stopped: %s", card_id, type(exc).__name__)
        if not answer.done():
            answer.set_result((502, {"error": "codex_cloud_failed: the CLI could not be run"}))
    finally:
        try:
            if proc is not None:
                await _stop(proc)
        finally:
            shutil.rmtree(home, ignore_errors=True)


async def _launch(card_id: str, env_id: str) -> LaunchReply:
    answer: asyncio.Future[LaunchReply] = asyncio.get_running_loop().create_future()
    client = asyncio.create_task(_client(card_id, env_id, answer))
    _CLIENTS[card_id] = client
    client.add_done_callback(lambda _done: _CLIENTS.pop(card_id, None))
    await asyncio.wait({answer, client}, timeout=LAUNCH_WAIT_S, return_when=asyncio.FIRST_COMPLETED)
    if answer.done():
        return answer.result()
    if client.done():
        return 503, {"error": "the worker is stopping"}
    client.cancel()
    await asyncio.wait({client})
    log.warning("codex cloud launch of card %s: no thread id in %.0f s", card_id, LAUNCH_WAIT_S)
    return 504, {"error": "codex_cloud_timeout: no thread id, the session may still have started"}


async def launch_card(card_id: str) -> LaunchReply:
    """(HTTP status, body). A card is launched once in REPEAT_S whatever came of it: after a lost answer
    nobody knows whether the session started."""
    env_id = get_settings().AGENT_CODEX_CLOUD_ENV_ID.strip()
    if problem := _refusal(env_id):
        return 503, {"error": problem}
    if not _CARD.fullmatch(card_id):
        return 422, {"error": "invalid card_id"}
    if _repeated(card_id):
        return 409, {"error": "card_already_launched"}
    _LAST_START[card_id] = time.monotonic()
    if not refresh_due(read_last_refresh(os.environ.get("CODEX_HOME"))):
        return await _launch(card_id, env_id)
    # The CLI may refresh the shared login while it starts: the same lease as for the runs (executor._codex_auth_gate).
    async with session_lock("__codex_auth__", "refresh") as lease:
        if lease is None:
            del _LAST_START[card_id]        # nothing was started
            return 503, {"error": "codex_auth_busy: another run is refreshing the login"}
        return await _launch(card_id, env_id)


async def stop_launches() -> None:
    """Worker shutdown: end the clients; each stops its own process group."""
    clients = list(_CLIENTS.values())
    for client in clients:
        client.cancel()
    await asyncio.gather(*clients, return_exceptions=True)
