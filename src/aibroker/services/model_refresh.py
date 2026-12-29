"""Keep this process in step with the owner's model table (migration 042).

Each process holds the table in memory (providers/model_table.py) and re-reads it every REFRESH_S
seconds; a console change refreshes its own process at once. The api also seeds the table: missing
models of the list in the code are added, and rows the owner never edited follow the code after a
release. The subscription workers only read. A failed read keeps the last state: at first the list
in the code.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from aibroker.agent.login_status import LISTING_KEY, stored_listing
from aibroker.db import get_session
from aibroker.db.model_models import BrokerModelRow, BrokerProviderRow
from aibroker.db.models import AgentLoginStatusRow
from aibroker.providers import model_table
from aibroker.providers.model_table import SEED_FACTS, CompatibleProvider, ModelRow
from aibroker.providers.subscriptions import CHAT_CAPABILITIES

log = logging.getLogger(__name__)
REFRESH_S = 10.0
_SEED_LOCK = 42_042          # pg advisory lock: the two web workers do not seed at the same time
NOT_OFFERED = "the subscription does not offer it now"
_seeded = False
_last_error: str | None = None


def reset() -> None:
    global _seeded, _last_error
    _seeded = False
    _last_error = None


def as_model_row(row: BrokerModelRow) -> ModelRow:
    return ModelRow(
        id=row.id, provider=row.provider, source=row.source, pricing=row.pricing,
        input_usd_per_mtok=row.input_usd_per_mtok, output_usd_per_mtok=row.output_usd_per_mtok,
        cache_read_usd_per_mtok=row.cache_read_usd_per_mtok, usd_per_minute=row.usd_per_minute,
        usd_per_kchar=row.usd_per_kchar, capabilities=tuple(sorted(row.capabilities or ())),
        tools=row.tools, context_tokens=row.context_tokens, enabled=row.enabled,
        verified=row.verified, note=row.note, probe_error=row.probe_error)


def _stored(name: str, value: Any) -> Any:
    return list(value) if name == "capabilities" else value


async def _seed(db: AsyncSession) -> None:
    if db.get_bind().dialect.name == "postgresql":
        await db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _SEED_LOCK})
    rows = {r.id: r for r in await db.scalars(select(BrokerModelRow))}
    seeds = {s.id: s for s in model_table.seed_rows()}
    for seed in seeds.values():
        facts = {name: _stored(name, getattr(seed, name)) for name in SEED_FACTS}
        row = rows.get(seed.id)
        if row is None:
            db.add(BrokerModelRow(id=seed.id, source="code", enabled=True, verified=seed.verified,
                                  probe_status="never", **facts))
        elif row.source == "code":
            for name, value in facts.items():
                if getattr(row, name) != value:
                    setattr(row, name, value)
            if (row.probe_status == "never" and row.probe_error != NOT_OFFERED
                    and row.verified != seed.verified):
                row.verified = seed.verified
    for row in rows.values():
        # Left the code and the owner never touched it: it leaves the table too.
        if row.source == "code" and row.id not in seeds and row.enabled and row.probe_status == "never":
            await db.delete(row)


async def sync_offered(
    provider: str, offered: Mapping[str, int | None], *,
    observed_login: tuple[AgentLoginStatusRow, datetime] | None = None,
) -> bool:
    """Make the table follow the list a subscription gives of itself: {model name: context tokens}. A new
    model is on at once, without a probe. One that left the list is kept, unusable, and comes back with it.
    The owner's switch and edits stay."""
    if not offered:
        raise ValueError("the subscription returned no usable model listing")
    async with get_session() as db:
        if observed_login is not None:
            before, observed_at = observed_login
            login = await db.get(AgentLoginStatusRow, (provider, before.account_id), with_for_update=True)
            if (not login or not login.logged_in or login.changed_at != before.changed_at
                    or login.email != before.email):
                return False
            previous = stored_listing(login)
            if previous and previous.checked_at >= observed_at:
                return False
            login.model_discovery = {
                **(login.model_discovery or {}),
                LISTING_KEY: {"models": sorted(offered), "checked_at": observed_at.isoformat()}}
        await _seed(db)         # its lock; and a table with only these models would hide the others
        gone = {r.id: r for r in await db.scalars(select(BrokerModelRow).where(
            BrokerModelRow.provider == provider))}
        for name, context in offered.items():
            row = gone.pop(f"{provider}/{name}", None)
            if row is None:
                db.add(BrokerModelRow(
                    id=f"{provider}/{name}", provider=provider, source="owner", pricing="subscription",
                    capabilities=sorted(CHAT_CAPABILITIES), context_tokens=context, enabled=True,
                    verified=True, probe_status="never", note=""))
            elif not row.verified:
                row.verified, row.probe_error = True, None
        for row in gone.values():
            row.verified, row.probe_error = False, NOT_OFFERED
    await refresh()
    return True


async def refresh(*, seed: bool = False) -> None:
    """Read the table (seeding it once per process when `seed`) and apply it to this process."""
    global _seeded
    async with get_session() as db:
        if seed and not _seeded:
            await _seed(db)
            await db.flush()
        rows = [as_model_row(r) for r in await db.scalars(select(BrokerModelRow))]
        providers = [CompatibleProvider(p.name, p.base_url, p.key_id)
                     for p in await db.scalars(select(BrokerProviderRow))]
    _seeded = _seeded or seed
    order = {s.id: i for i, s in enumerate(model_table.seed_rows())}
    rows.sort(key=lambda r: (order.get(r.id, len(order)), r.id))
    if model_table.apply(rows, providers):
        # Only what this process already uses: the subscription workers never load litellm.
        if (queues := sys.modules.get("aibroker.services.route_queues")) is not None:
            queues.clear_cache()
        if (cost := sys.modules.get("aibroker.providers.cost")) is not None:
            cost.register_price_overrides()


async def refresh_quietly(*, seed: bool = False) -> None:
    """`refresh`, keeping the last state on an error. One log line per distinct error."""
    global _last_error
    try:
        await refresh(seed=seed)
        _last_error = None
    except Exception as exc:  # noqa: BLE001 - the last known list keeps serving
        kind = type(exc).__name__
        if kind != _last_error:
            log.warning("model table cannot be read (%s): keeping the current model list", kind)
        _last_error = kind


async def refresh_loop(stop: asyncio.Event, *, seed: bool = False, interval: float = REFRESH_S) -> None:
    while not stop.is_set():
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=interval)
        if not stop.is_set():
            await refresh_quietly(seed=seed)
