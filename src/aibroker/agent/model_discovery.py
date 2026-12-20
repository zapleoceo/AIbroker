"""Refresh model candidates and evidence for one subscription worker login."""
from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncIterator
from contextlib import aclosing
from datetime import UTC, datetime, timedelta
from tempfile import TemporaryDirectory
from typing import Any

from aibroker.agent import events as ev
from aibroker.agent.account_choices import ACCOUNT_CHOICES
from aibroker.agent.adapter import AgentRunSpec, AuthAttestation, StreamEvent
from aibroker.agent.billing import check_billing_mode, paid_continuation_refusal
from aibroker.agent.codex_app_server import run_tool_turn
from aibroker.agent.codex_cli import SUBSCRIPTION_PROVIDER, CodexCLI
from aibroker.agent.lock import check_fence, session_lock
from aibroker.agent.login_gate import login_pending
from aibroker.agent.login_probe import probe_codex_models
from aibroker.agent.login_status import STALE_AFTER
from aibroker.agent.real_cli import ClaudeCLI
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AgentLoginStatusRow
from aibroker.providers.subscription_families import subscription_family
from aibroker.providers.subscriptions import PROVIDERS

log = logging.getLogger(__name__)
REFRESH_INTERVAL = timedelta(hours=12)
CANARY_TIMEOUT_S = 25
_CANARY_PROMPT = "Reply with exactly OK."


async def _completed_proof(provider: str, model: str,
                           stream: AsyncIterator[StreamEvent]) -> tuple[str, str] | None:
    """Accept only provider metadata from a completed, unrouted synthetic turn."""
    expected = ("thread_config", "codex.app_server.thread_start") if provider == "codex-sub" else (
        "response", "claude.assistant.message")
    observed: set[str] = set()
    async for event in stream:
        if isinstance(event, ev.ModelObserved):
            if (event.kind, event.source) == expected:
                observed.add(event.model)
            elif event.kind == "response":
                return None  # conflicting response metadata cannot confirm the configured thread
        if isinstance(event, ev.ModelRerouted | ev.ToolCall):
            return None
        if event.type in ev.TERMINAL_TYPES:
            if (not isinstance(event, ev.RunCompleted) or event.final_text.strip() != "OK"
                    or len(observed) != 1):
                return None
            served = next(iter(observed))
            if provider == "codex-sub":
                return (served, "configured_and_completed") if served == model else None
            family = subscription_family(f"claude-sub/{served}")
            return (served, "response") if family and family[0] == "family:claude-sub/haiku" else None
    return None


async def _canary(provider: str, account_id: str, model: str) -> tuple[str, str] | None:
    # Paid continuation is checked before any inference, and again by the same
    # billing guard as ordinary worker jobs. Only its vendor CLI sees the prompt.
    s = get_settings()
    verified_off = (s.AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF if provider == "codex-sub"
                    else s.AGENT_PAID_CONTINUATION_VERIFIED_OFF)
    if paid_continuation_refusal("autonomous", False, verified_off):
        return None
    capability = PROVIDERS[provider]
    adapter = CodexCLI() if provider == "codex-sub" else ClaudeCLI()
    try:
        async with asyncio.timeout(CANARY_TIMEOUT_S):
            mode, refused = await check_billing_mode(capability, adapter, os.environ,
                                                    verified_off=verified_off)
            expected = (AuthAttestation("chatgpt", SUBSCRIPTION_PROVIDER) if provider == "codex-sub"
                        else AuthAttestation("claude.ai", "firstParty"))
            if refused or mode != "subscription" or adapter.attestation() != expected:
                return None
            with TemporaryDirectory(prefix="model-probe-") as workspace:
                run = AgentRunSpec(0, capability, _CANARY_PROMPT, workspace, account_id,
                                   model=model, no_shell=True)
                stream = (run_tool_turn(adapter, run) if provider == "codex-sub" else
                          adapter.start(run))
                async with aclosing(stream):
                    return await _completed_proof(provider, model, stream)
    except (TimeoutError, OSError, ValueError):
        # Metadata is best effort. The previous proven model stays usable until expiry.
        log.info("subscription model probe did not finish for %s/%s", provider, account_id)
        return None


def _terra_candidate(models: tuple[str, ...]) -> str | None:
    versions = [(entry[1], model) for model in models
                if (entry := subscription_family(f"codex-sub/{model}"))
                and entry[0] == "family:codex-sub/terra"]
    return max(versions)[1] if versions else None


async def _refresh(provider: str, account_id: str, prior: dict[str, Any],
                   now: datetime) -> dict[str, Any]:
    # Never promote a bare catalog entry, or recognize another Claude family
    # if the vendor redirects its Haiku alias.
    if provider == "codex-sub":
        candidates = await probe_codex_models()
        if candidates is None:   # failed reads neither clear evidence nor refresh its age
            return prior
        candidate = _terra_candidate(candidates)
        if candidate is None:
            return prior
        current = {**prior, "candidates": list(candidates), "listed_at": now.isoformat()}
    else:
        candidate, current = "haiku", dict(prior)
    if proof := await _canary(provider, account_id, candidate):
        model, kind = proof
        current["proof"] = {"model": f"{provider}/{model}", "kind": kind,
                            "account": account_id, "billing": "subscription",
                            "verified_at": now.isoformat()}
        if provider == "claude-sub":
            current["candidates"] = [model]
    return current


async def refresh_worker_models(provider: str, account_id: str) -> None:
    """At most one periodic refresh per real login, separate from production model selection."""
    s = get_settings()
    if (not s.AGENT_SUBSCRIPTION_DISCOVERY_ENABLED
            or account_id != (s.AGENT_ACCOUNT_ID.strip() or "owner")
            or not any(c.provider == provider and c.account_id == account_id for c in ACCOUNT_CHOICES)):
        return
    if (provider == "claude-sub" and not s.AGENT_PAID_CONTINUATION_VERIFIED_OFF
            or provider == "codex-sub" and not s.AGENT_SUBSCRIPTION_CODEX_ENABLED):
        return
    # Codex may refresh rotating credentials during a turn. Use the same startup
    # lock as the normal executor so due refreshes cannot race this canary.
    key = (("__codex_auth__", "refresh") if provider == "codex-sub" else
           ("__model_discovery__", f"{provider}:{account_id}"))
    async with session_lock(*key) as lease:
        if lease is None or await login_pending(PROVIDERS[provider]):
            return
        now = datetime.now(UTC).replace(tzinfo=None)
        async with get_session() as db:
            await check_fence(db, lease)
            login = await db.get(AgentLoginStatusRow, (provider, account_id), with_for_update=True)
            if (login is None or not login.logged_in or now - login.checked_at >= STALE_AFTER
                    or (login.model_discovery_at and now - login.model_discovery_at < REFRESH_INTERVAL)):
                return
            login.model_discovery_at = now
            prior = login.model_discovery if isinstance(login.model_discovery, dict) else {}
            identity = (login.changed_at, login.email, login.plan)
        current = await _refresh(provider, account_id, prior, now)
        if lease.lost.is_set():
            return
        async with get_session() as db:
            await check_fence(db, lease)
            login = await db.get(AgentLoginStatusRow, (provider, account_id), with_for_update=True)
            if (login is not None and login.logged_in and login.model_discovery_at == now
                    and identity == (login.changed_at, login.email, login.plan)):
                login.model_discovery = current
