"""Which subscription models the signed-in accounts offer now (their own lists, agent/model_listing.py).

For the screens where a model is chosen. Nothing here admits, refuses or routes a run: a model an
account offers is not proven to answer, and one it no longer lists keeps serving where it is already
set. docs/subscription-models.md.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from aibroker.agent.account_choices import ACCOUNT_CHOICES
from aibroker.agent.login_status import OK, identity_since, stored_listing, verdict
from aibroker.agent.model_listing import listing_current
from aibroker.db import get_session
from aibroker.db.models import AgentLoginStatusRow

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Offers:
    models: frozenset[str] = frozenset()       # route ids at least one account offers
    complete: frozenset[str] = frozenset()     # providers whose every signed-in account has a current list

    def offered(self, model_id: str) -> bool | None:
        """None = unknown: a list is missing or old, so its silence says nothing."""
        if model_id in self.models:
            return True
        return False if model_id.partition("/")[0] in self.complete else None


async def current_offers(now: datetime | None = None) -> Offers:
    now = now or datetime.now(UTC).replace(tzinfo=None)
    known = {(choice.provider, choice.account_id) for choice in ACCOUNT_CHOICES}
    try:
        async with get_session() as db:
            rows = [row for row in await db.scalars(select(AgentLoginStatusRow))
                    if row.logged_in and (row.provider, row.account_id) in known]
    except (SQLAlchemyError, OSError) as exc:
        log.warning("model lists of the subscriptions cannot be read: %s", type(exc).__name__)
        return Offers()
    models: set[str] = set()
    providers, unknown = {row.provider for row in rows}, set()
    for row in rows:
        listing = stored_listing(row)
        if (listing is None or verdict(row, None, None, now)[0] != OK
                or not listing_current(listing, identity_since(row), now)):
            unknown.add(row.provider)
            continue
        models |= {f"{row.provider}/{model}" for model in listing.models}
    return Offers(frozenset(models), frozenset(providers - unknown))
