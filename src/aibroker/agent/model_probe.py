"""Probe a subscription model the owner asked about in the console (/management/models).

The api cannot run the vendor CLI, so it marks the row `queued`; the worker of that subscription
picks it up here, asks the exact model for one word on its own login and writes the result back.
The billing guard is the one of every ordinary run: without a proven subscription nothing is sent.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import AsyncIterator
from contextlib import aclosing
from datetime import UTC, datetime, timedelta
from tempfile import TemporaryDirectory

from sqlalchemy import and_, or_, select, update

from aibroker.agent import events as ev
from aibroker.agent.adapter import AgentRunSpec, AuthAttestation, StreamEvent
from aibroker.agent.billing import check_billing_mode
from aibroker.agent.codex_app_server import run_tool_turn
from aibroker.agent.codex_cli import SUBSCRIPTION_PROVIDER, CodexCLI
from aibroker.agent.lock import session_lock
from aibroker.agent.login_gate import login_pending
from aibroker.agent.real_cli import ClaudeCLI
from aibroker.agent.redact import redact
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.model_models import BrokerModelRow
from aibroker.db.models import AgentLoginStatusRow
from aibroker.providers.subscriptions import PROVIDERS

log = logging.getLogger(__name__)
PROBE_TIMEOUT_S = 60
STUCK_AFTER = timedelta(minutes=5)      # a worker that died mid-probe: another one may take it
_PROMPT = "Reply with exactly OK."


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _served_as(requested: str, served: str) -> bool:
    """The exact model, or its dated release (`claude-x-1-20270101` for `claude-x-1`)."""
    return served == requested or re.fullmatch(re.escape(requested) + r"-\d{8}", served) is not None


async def _judge(provider: str, model: str, stream: AsyncIterator[StreamEvent]) -> str | None:
    """None when the turn completed on the requested model, else why not."""
    source = ("codex.app_server.thread_start" if provider == "codex-sub" else "claude.assistant.message")
    served: set[str] = set()
    async for event in stream:
        if isinstance(event, ev.ModelObserved) and event.source == source:
            served.add(event.model)
        elif isinstance(event, ev.ModelRerouted):
            return "the subscription answered with another model"
        elif isinstance(event, ev.RunFailed):
            return f"{event.error_class}: {event.message}" if event.message else event.error_class
        elif isinstance(event, ev.RunCompleted):
            if served and all(_served_as(model, name) for name in served):
                return None
            return ("the subscription answered with another model" if served
                    else "the subscription did not say which model answered")
        elif event.type in ev.TERMINAL_TYPES:
            return "the turn did not finish"
    return "the turn did not finish"


async def _ask(provider: str, account_id: str, model: str) -> str | None:
    s = get_settings()
    codex = provider == "codex-sub"
    if codex and not s.AGENT_SUBSCRIPTION_CODEX_ENABLED:
        return "the Codex subscription route is switched off"
    capability = PROVIDERS[provider]
    adapter = CodexCLI() if codex else ClaudeCLI()
    verified_off = (s.AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF if codex
                    else s.AGENT_PAID_CONTINUATION_VERIFIED_OFF)
    try:
        async with asyncio.timeout(PROBE_TIMEOUT_S):
            mode, refused = await check_billing_mode(capability, adapter, os.environ,
                                                     verified_off=verified_off)
            expected = (AuthAttestation("chatgpt", SUBSCRIPTION_PROVIDER) if codex
                        else AuthAttestation("claude.ai", "firstParty"))
            if refused or mode != "subscription" or adapter.attestation() != expected:
                return refused.message if refused else "the login is not a proven subscription"
            with TemporaryDirectory(prefix="model-probe-") as workspace:
                run = AgentRunSpec(0, capability, _PROMPT, workspace, account_id, model=model,
                                   no_shell=True)
                stream = run_tool_turn(adapter, run) if codex else adapter.start(run)
                async with aclosing(stream):
                    return await _judge(provider, model, stream)
    except TimeoutError:
        return f"no answer within {PROBE_TIMEOUT_S} seconds"
    except (OSError, ValueError) as exc:
        return f"the subscription CLI could not run ({type(exc).__name__})"


async def _claim(provider: str, account_id: str) -> str | None:
    """One waiting model for this worker; None without one or while its login cannot serve."""
    waiting = and_(BrokerModelRow.provider == provider, or_(
        BrokerModelRow.probe_status == "queued",
        and_(BrokerModelRow.probe_status == "running",
             BrokerModelRow.probed_at < _now() - STUCK_AFTER)))
    async with get_session() as db:
        model = await db.scalar(select(BrokerModelRow.id).where(waiting).order_by(BrokerModelRow.id).limit(1))
        if model is None:
            return None
        login = await db.get(AgentLoginStatusRow, (provider, account_id))
        if login is None or not login.logged_in:
            return None
        claimed = await db.execute(update(BrokerModelRow).where(BrokerModelRow.id == model, waiting).values(
            probe_status="running", probed_at=_now(), updated_at=_now()))
        return model if claimed.rowcount == 1 else None


async def _finish(model: str, reason: str | None) -> None:
    """A passed probe switches a new model on. A failed one leaves it off. A model that already
    worked keeps the owner's switch either way; the result is only shown."""
    now = _now()
    values = ({"probe_status": "ok", "probe_error": None, "verified": True,
               "enabled": or_(BrokerModelRow.enabled, BrokerModelRow.verified.is_(False))}
              if reason is None else {"probe_status": "failed", "probe_error": redact(reason)[:400]})
    async with get_session() as db:
        await db.execute(update(BrokerModelRow).where(
            BrokerModelRow.id == model, BrokerModelRow.probe_status == "running")
            .values(**values, probed_at=now, updated_at=now))
        if reason is not None:
            await db.execute(update(BrokerModelRow).where(
                BrokerModelRow.id == model, BrokerModelRow.verified.is_(False)).values(enabled=False))


async def probe_requested_model(provider: str, account_id: str) -> str | None:
    """Run at most one requested probe. -> the model id it handled, or None."""
    if await login_pending(PROVIDERS[provider]):
        return None
    # The lock a Codex start takes too: its credentials may rotate during the turn.
    key = (("__codex_auth__", "refresh") if provider == "codex-sub"
           else ("__model_probe__", f"{provider}:{account_id}"))
    async with get_session() as db:       # nothing asked: do not touch the lock
        if await db.scalar(select(BrokerModelRow.id).where(
                BrokerModelRow.provider == provider,
                BrokerModelRow.probe_status.in_(("queued", "running"))).limit(1)) is None:
            return None
    async with session_lock(*key) as lease:
        if lease is None or (model := await _claim(provider, account_id)) is None:
            return None
        reason = await _ask(provider, account_id, model.partition("/")[2])
        await _finish(model, reason)
    log.info("model probe of %s: %s", model, "passed" if reason is None else "failed")
    return model
