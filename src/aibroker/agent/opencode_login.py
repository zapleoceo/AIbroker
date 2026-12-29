"""The api's side of the OpenCode Go sign-in (docs/opencode-login.md).

The agent-opencode container cannot reach the database, so the api carries a sign-in session between
the database and the container's private socket. Every web worker runs opencode_login_loop(): a step
reads both sides afresh and each transition is a compare-and-swap, so two loops, or a restart in the
middle, do no harm.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from aibroker.agent import login_sessions as ls
from aibroker.agent import opencode_box as box
from aibroker.agent.account_choices import OPENCODE
from aibroker.agent.lock import session_lock
from aibroker.agent.login_identity import LoginReport
from aibroker.agent.login_status import record_status
from aibroker.agent.quota_reading import (
    QUOTA_REFRESH,
    current_reading,
    store_box_reading,
)
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AgentLoginSessionRow, AgentLoginStatusRow
from aibroker.services.model_refresh import sync_offered

log = logging.getLogger(__name__)
ACCOUNT = (OPENCODE.provider, OPENCODE.account_id)
SOCKET = box.SOCKET
TICK_S = 2.0
PROBE_S = 600.0                 # a probe starts the CLI; two fit in login_status.STALE_AFTER
RETRY_S = 60.0
HANDOVER = timedelta(seconds=20)        # the other web worker may be between two steps
CLEAN_UP = timedelta(minutes=5)
MODELS_S = 3600.0               # how often the list of models is read again
MODELS_RETRY_S = 120.0
_BROKEN_OFF = "the sign-in was interrupted; start it again"
_ERRORS = {
    "policy": "the CLI was not started: its policy file is missing or changed",
    "disk": "the CLI was not started: its disk space is used up",
    "no_link": "the CLI gave no sign-in link",
    "denied": "the sign-in was refused on the OpenCode page",
    "not_connected": "the CLI finished without a subscription sign-in",
    "cli_failed": "the CLI stopped with an error",
}
_REASONS = {"needs_auth": "the sign-in is no longer valid", "signed_out": "not signed in",
            "api_key": "an API key is stored instead of a subscription sign-in"}


class BoxError(Exception):
    """The container gave no usable answer. `args[0]` is a code of ours, never CLI text."""


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def call(method: str, path: str, body: dict[str, Any] | None = None, *,
               timeout: float = 5.0) -> dict[str, Any]:
    if not Path(SOCKET).exists():
        raise BoxError("unavailable")
    try:
        transport = httpx.AsyncHTTPTransport(uds=str(SOCKET))
        async with httpx.AsyncClient(transport=transport, timeout=timeout) as client:
            reply = await client.request(method, f"http://opencode{path}", json=body)
        data = reply.json()
    except (httpx.HTTPError, OSError, ValueError):
        raise BoxError("unavailable") from None
    if not isinstance(data, dict):
        raise BoxError("unavailable")
    if reply.status_code != 200:
        error = data.get("error")
        raise BoxError(error if isinstance(error, str) and error.isidentifier() else "unavailable")
    return data


def _report(status: dict[str, Any]) -> LoginReport:
    if status.get("logged_in") is True:
        label = status.get("label")
        return LoginReport(True, plan=label[:64] if isinstance(label, str) else None)
    return LoginReport(False, detail=_REASONS.get(str(status.get("reason")), "not signed in"))


async def _fail(session_id: int, error: object) -> None:
    await ls.finish(session_id, ls.FAILED, _ERRORS.get(str(error), _BROKEN_OFF))


async def _follow(row: AgentLoginSessionRow, now: datetime) -> None:
    """One step of an unfinished session."""
    if row.state == ls.REQUESTED:
        if await ls.claim_requested(*ACCOUNT) is None:
            return
        try:
            await call("POST", "/v1/login", {"id": row.id}, timeout=20)
        except BoxError as exc:
            await ls.finish(row.id, ls.FAILED, "a task is running; sign in again when it has ended"
                            if str(exc) == "task_running" else "the OpenCode container does not answer")
        return
    try:
        login = await call("GET", "/v1/login")
    except BoxError:
        await _fail(row.id, None)
        return
    waited = now - row.updated_at
    if login.get("id") != row.id:           # not started yet, or the container was restarted
        if waited > HANDOVER:
            await _fail(row.id, None)
        return
    state = login.get("state")
    if state == box.AWAITING and row.state == ls.STARTING:
        link, code = box.clean_link(login.get("url")), box.clean_code(login.get("code"))
        if link is None or code is None:
            await _fail(row.id, "no_link")
        else:
            await ls.advance(row.id, (ls.STARTING,), state=ls.AWAITING, verify_url=link, user_code=code,
                             message="confirm the code on the OpenCode page")
    elif state == box.AWAITING and waited.total_seconds() > get_settings().AGENT_LOGIN_CODE_WAIT_S:
        await ls.finish(row.id, ls.EXPIRED, "the code was not confirmed in time")
    elif state in (box.READY, box.DONE):
        if row.state == ls.VERIFYING:
            if waited <= HANDOVER:
                return
        elif not await ls.advance(row.id, (ls.STARTING, ls.AWAITING), state=ls.VERIFYING, user_code=None):
            return
        await _install(row.id)
    elif state == box.EXPIRED:
        await ls.finish(row.id, ls.EXPIRED, "the code was not confirmed in time")
    elif state in (box.FAILED, box.CANCELLED):
        await _fail(row.id, login.get("error"))


async def _install(session_id: int) -> None:
    try:
        login = await call("POST", "/v1/login/install", {"id": session_id})
    except BoxError as exc:
        await _fail(session_id, exc)
        return
    report = _report({"logged_in": True, "label": login.get("label")})
    await record_status(*ACCOUNT, report, new_login=True, signed_in=True)
    await ls.finish(session_id, ls.DONE, "signed in")


async def _stop_left_over(row: AgentLoginSessionRow) -> None:
    """A session that ended here (cancelled, late) may still wait in the container. A newer one,
    which the other web worker may have just started, has a higher id and is left alone."""
    login = await call("GET", "/v1/login")
    if login.get("state") in box.RUNNING and login["id"] <= row.id:
        await call("POST", "/v1/login/cancel", {"id": login["id"]}, timeout=100)


class Driver:
    def __init__(self) -> None:
        self.not_before = 0.0           # after a failed probe
        self.models_at = 0.0            # when to read the list of models next
        self.quota_at = 0.0

    async def step(self) -> None:
        now = _now()
        row = await ls.latest_session(*ACCOUNT)
        if row is not None and row.state in ls.ACTIVE:
            self.models_at = 0.0        # another subscription may offer other models
            self.quota_at = 0.0
            await _follow(row, now)
            return
        with contextlib.suppress(BoxError):
            if row is not None and row.state != ls.DONE and now - row.updated_at < CLEAN_UP:
                await _stop_left_over(row)
        try:
            await self.probe(now)
            await self.read_quota(now)
            await self.read_models()
        except BoxError as exc:         # unknown is not "signed out": the stored row grows stale
            if str(exc) == "busy" and row is not None:
                with contextlib.suppress(BoxError):
                    await _stop_left_over(row)

    async def probe(self, now: datetime) -> None:
        if time.monotonic() < self.not_before:
            return
        async with get_session() as s:
            stored = await s.get(AgentLoginStatusRow, ACCOUNT)
        if stored is not None and (now - stored.checked_at).total_seconds() < PROBE_S:
            return
        self.not_before = time.monotonic() + RETRY_S
        await record_status(*ACCOUNT, _report(await call("GET", "/v1/status", timeout=60)))

    async def read_quota(self, now: datetime) -> None:
        """Refresh through the box's read-only check even if no model has been called."""
        if time.monotonic() < self.quota_at:
            return
        self.quota_at = time.monotonic() + RETRY_S
        async with session_lock("__opencode__", "quota") as lease:
            if lease is None:
                return
            async with get_session() as s:
                stored = await s.get(AgentLoginStatusRow, ACCOUNT)
            if stored is None or not stored.logged_in:
                return
            recent = current_reading(stored, now)
            if recent and now - recent.measured_at < QUOTA_REFRESH:
                return
            with contextlib.suppress(BoxError):
                found = await call("GET", "/v1/run/check", timeout=120)
                if not lease.lost.is_set() and await store_box_reading(*ACCOUNT, found):
                    self.quota_at = time.monotonic() + QUOTA_REFRESH.total_seconds()

    async def read_models(self) -> None:
        """The subscription's own list of models goes into the model table, like a price list."""
        if time.monotonic() < self.models_at or not get_settings().opencode_runs:
            return
        async with get_session() as s:
            stored = await s.get(AgentLoginStatusRow, ACCOUNT)
        if stored is None or not stored.logged_in:
            return
        self.models_at = time.monotonic() + MODELS_RETRY_S
        observed_at = _now()
        found = (await call("GET", "/v1/models", timeout=120))["models"]
        offered = {m["id"]: m["context_tokens"] for m in found}
        if await sync_offered(OPENCODE.provider, offered, observed_login=(stored, observed_at)):
            self.models_at = time.monotonic() + MODELS_S


async def opencode_login_loop(stop: asyncio.Event) -> None:
    driver = Driver()
    while not stop.is_set():
        try:
            await driver.step()
        except Exception as exc:  # noqa: BLE001 - the next step reads both sides again
            log.warning("opencode sign-in step failed: %s", type(exc).__name__)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), TICK_S)


async def sign_out() -> str | None:
    """Forget the login. -> what went wrong, or None."""
    row = await ls.latest_session(*ACCOUNT)
    if row is not None and row.state in ls.ACTIVE:
        return "a sign-in is running; cancel it first"
    try:
        status = await call("POST", "/v1/logout", timeout=100)
    except BoxError as exc:
        return ("the OpenCode container is busy; try again in a minute" if str(exc) == "busy"
                else "the OpenCode container does not answer")
    await record_status(*ACCOUNT, _report(status), new_login=True)
    return None
