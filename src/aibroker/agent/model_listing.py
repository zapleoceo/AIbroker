"""Which models a worker's own subscription login offers, read from its CLI. No model turn runs.

Claude Code: the `models` of the `initialize` answer (its model menu). Codex: `model/list` over
`codex app-server`. The list depends on the CLI version as well as on the login: a model released
after the pinned CLI is missing here until the CLI is updated. docs/subscription-models.md.
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from aibroker.agent.lock import check_fence, session_lock
from aibroker.agent.login_gate import login_pending
from aibroker.agent.login_probe import probe_codex_models
from aibroker.agent.login_status import LISTING_KEY, ModelListing, stored_listing
from aibroker.agent.quota_probe import claude_session
from aibroker.db import get_session
from aibroker.db.models import AgentLoginStatusRow
from aibroker.providers.subscriptions import PROVIDERS

log = logging.getLogger(__name__)
LISTING_REFRESH = timedelta(hours=1)
# Past an hour every login check (5 min) retries the read. Two more hours of failures are not a
# missed read: the list then describes the past.
LISTING_CURRENT_FOR = 3 * LISTING_REFRESH
LISTING_TIMEOUT_S = 40.0
_CLAUDE_ID = re.compile(r"claude-[a-z0-9]+(?:-[a-z0-9]+)*")


def listing_current(listing: ModelListing, identity: datetime | None, now: datetime) -> bool:
    """The list says what the account offers now. One read while the mailbox was unknown may be
    another subscription's."""
    return (now - listing.checked_at <= LISTING_CURRENT_FOR
            and identity is not None and listing.checked_at >= identity)


def parse_claude_models(answer: dict[str, Any]) -> tuple[str, ...]:
    """Exact ids behind the menu entries: `opus` and `default` name the same model as its id."""
    entries = answer.get("models")
    named = (entry.get("resolvedModel") for entry in entries if isinstance(entry, dict)
             ) if isinstance(entries, list) else ()
    ids = {name.removesuffix("[1m]") for name in named if isinstance(name, str)}
    return tuple(sorted(i for i in ids if _CLAUDE_ID.fullmatch(i)))


async def _claude_models(binary: str) -> tuple[str, ...]:
    async with claude_session(binary) as session:
        return parse_claude_models(session.initialized) if session else ()


async def probe_models(provider: str) -> tuple[str, ...]:
    """Bare model ids the login offers; () when the CLI gave no usable list."""
    if provider == "codex-sub":
        return await probe_codex_models() or ()
    try:
        return await asyncio.wait_for(_claude_models("claude"), LISTING_TIMEOUT_S)
    except (TimeoutError, OSError, ValueError) as exc:
        log.warning("model list of %s failed: %s", provider, type(exc).__name__)
        return ()


async def refresh_listing(provider: str, account_id: str) -> None:
    """Read the list when the last one is older than LISTING_REFRESH. A failed read keeps the
    last list with its own date. Shown to people (offered_models.py): selection and queues never read it."""
    # The keys of model discovery: Codex may rotate its credentials during any backend call.
    key = (("__codex_auth__", "refresh") if provider == "codex-sub" else
           ("__model_discovery__", f"{provider}:{account_id}"))
    async with session_lock(*key) as lease:
        if lease is None or await login_pending(PROVIDERS[provider]):
            return
        now = datetime.now(UTC).replace(tzinfo=None)
        async with get_session() as db:
            login = await db.get(AgentLoginStatusRow, (provider, account_id))
            if login is None or not login.logged_in:
                return
            last = stored_listing(login)
            if last is not None and now - last.checked_at < LISTING_REFRESH:
                return
            identity = (login.changed_at, login.email)
        models = await probe_models(provider)
        if not models or lease.lost.is_set():
            return
        async with get_session() as db:
            await check_fence(db, lease)
            login = await db.get(AgentLoginStatusRow, (provider, account_id), with_for_update=True)
            if (login is not None and login.logged_in
                    and identity == (login.changed_at, login.email)):
                login.model_discovery = {
                    **(login.model_discovery or {}),
                    LISTING_KEY: {"checked_at": now.isoformat(), "models": list(models)}}
