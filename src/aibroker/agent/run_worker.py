"""Entry point of the agent-worker container: only the agent lane, no HTTP server and no
LLM job dispatcher. `python -m aibroker.agent.run_worker`."""
from __future__ import annotations

import asyncio
import contextlib
import ctypes
import logging
import os
import signal

from aibroker.agent.claude_executor import is_claude_executor_worker, isolation_loop
from aibroker.agent.executor_check import stop_checks
from aibroker.agent.login_install import recover
from aibroker.agent.login_worker import login_loop
from aibroker.agent.project_access import access_refresh_loop, refresh_access
from aibroker.agent.quick_checks import CHECKS, start_quick_checks
from aibroker.agent.rpc import start_worker_rpc, stop_worker_rpc
from aibroker.agent.worker import REQUIRED_HOME, agent_worker_loop, worker_capabilities
from aibroker.config import get_settings
from aibroker.db import close_engine, init_engine
from aibroker.logging_setup import configure_logging
from aibroker.services import model_refresh

PR_SET_DUMPABLE = 4
log = logging.getLogger(__name__)


def set_non_dumpable(libc: object | None = None) -> bool:
    """prctl(PR_SET_DUMPABLE, 0): /proc/<pid>/environ and memory of this worker become
    unreadable to same-uid processes (the CLI and its tools). The CLI itself is exec'd and
    is dumpable again, as normal. -> True when the call succeeded (False off Linux)."""
    try:
        lib = libc or ctypes.CDLL(None, use_errno=True)
        return lib.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) == 0   # type: ignore[attr-defined]
    except (OSError, AttributeError):
        return False


def recover_logins(capabilities: tuple[str, ...]) -> None:
    """Before anything is claimed: finish or drop a sign-in a killed worker left behind."""
    for capability in capabilities:
        try:
            recover(os.environ.get(REQUIRED_HOME.get(capability, ""), ""))
        except OSError:
            log.exception("could not tidy the %s sign-in left by a stopped worker", capability)


async def run_worker() -> None:
    configure_logging()                  # first: otherwise INFO from the aibroker loggers is dropped
    if not set_non_dumpable():
        raise RuntimeError("could not make the worker non-dumpable (PR_SET_DUMPABLE)")
    await init_engine()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)
    caps = worker_capabilities()
    recover_logins(caps)
    wake = asyncio.Event()
    rpc = None
    if len(caps) == 1:
        try:
            rpc = await start_worker_rpc(caps[0], wake)
        except (OSError, RuntimeError):
            log.exception("worker RPC unavailable; database polling remains active")
    await model_refresh.refresh_quietly()
    models = asyncio.create_task(model_refresh.refresh_loop(stop))
    # dashboard agent access: loaded before the first claim, then re-read every few seconds
    try:
        await refresh_access()
    except Exception:  # noqa: BLE001 - the loop below retries; until then dashboard projects wait
        log.exception("agent access load failed at start-up")
    access = asyncio.create_task(access_refresh_loop(stop))
    # login health + dashboard re-login: separate task, so a sign-in never blocks a run
    login = asyncio.create_task(login_loop(stop, caps))
    await start_quick_checks()
    isolation = asyncio.create_task(isolation_loop(stop)) if is_claude_executor_worker() else None
    try:
        await agent_worker_loop(stop, wake, drain_s=get_settings().AGENT_DRAIN_S)
    finally:
        access.cancel()
        models.cancel()
        login.cancel()
        if isolation is not None:
            isolation.cancel()
        await CHECKS.stop()
        await stop_checks()          # before the RPC server: closing it waits for open requests
        if len(caps) == 1:
            await stop_worker_rpc(rpc, caps[0])
        await close_engine()


if __name__ == "__main__":  # pragma: no cover
    asyncio.run(run_worker())
