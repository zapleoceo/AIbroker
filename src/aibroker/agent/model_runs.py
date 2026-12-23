"""Which models an account itself has answered with, read from its finished runs.

Only existing run records are read. A run counts when the vendor's own response message named the
model (`model.observed`, kind `response`); a model the CLI merely configured for a thread does not,
so Codex runs give nothing here. docs/subscription-models.md.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import aliased

from aibroker.db import get_session
from aibroker.db.models import AgentRunEventRow, AgentRunRow
from aibroker.providers.subscriptions import PROVIDERS

RUN_PROOF_WINDOW = timedelta(days=7)      # finished jobs and their events are kept this long
AccountKey = tuple[str, str]              # (provider, account_id)


async def account_run_proofs(since: Mapping[AccountKey, datetime | None],
                             now: datetime) -> dict[AccountKey, dict[str, datetime]]:
    """{account: {served model: last time}} for completed subscription runs that started at or
    after `since`, the start of the account's identity (None = unknown: nothing is proven).
    Times are naive UTC."""
    # A run may change its account and start again; only its last start belongs to the account
    # the row names now. An answer after `since` of a run started before it is not a proof.
    started = (select(AgentRunEventRow.run_id, func.max(AgentRunEventRow.seq).label("seq"),
                      func.max(AgentRunEventRow.ts).label("ts"))
               .where(AgentRunEventRow.type == "run.started")
               .group_by(AgentRunEventRow.run_id).subquery())
    served = aliased(AgentRunEventRow)
    model = served.payload["model"].as_string()
    known = [and_(AgentRunRow.capability == PROVIDERS[provider], AgentRunRow.account_id == account,
                  started.c.ts >= at) for (provider, account), at in since.items() if at is not None]
    if not known:
        return {}
    async with get_session() as s:
        rows = (await s.execute(
            select(AgentRunRow.capability, AgentRunRow.account_id, model, func.max(served.ts))
            .join(served, served.run_id == AgentRunRow.run_id)
            .join(started, and_(started.c.run_id == served.run_id, started.c.seq < served.seq))
            .where(AgentRunRow.outcome == "completed", AgentRunRow.billing_mode == "subscription",
                   AgentRunRow.last_event_at >= now - RUN_PROOF_WINDOW,
                   served.type == "model.observed",
                   served.payload["kind"].as_string() == "response", or_(*known))
            .group_by(AgentRunRow.capability, AgentRunRow.account_id, model))).all()
    provider_of = {capability: provider for provider, capability in PROVIDERS.items()}
    proofs: dict[AccountKey, dict[str, datetime]] = {}
    for capability, account, name, at in rows:
        proofs.setdefault((provider_of[capability], account), {})[name] = at
    return proofs
