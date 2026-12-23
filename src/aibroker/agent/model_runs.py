"""Which models an account itself has answered with, read from its finished runs.

Only existing run records are read. A run counts when the vendor's own response message named the
model (`model.observed`, kind `response`); a model the CLI merely configured for a thread does not,
so Codex runs give nothing here. docs/subscription-models.md.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import aliased

from aibroker.agent.account_choices import CAPABILITY_PROVIDER
from aibroker.db import get_session
from aibroker.db.models import (
    AgentLoginSessionRow,
    AgentLoginStatusRow,
    AgentRunEventRow,
    AgentRunRow,
)

RUN_PROOF_WINDOW = timedelta(days=7)      # finished jobs and their events are kept this long


async def account_run_proofs(now: datetime) -> dict[tuple[str, str], dict[str, datetime]]:
    """{(provider, account): {served model: last time}} for completed subscription runs of the
    current sign-in. Times are naive UTC."""
    served, later = aliased(AgentRunEventRow), aliased(AgentRunEventRow)
    model = served.payload["model"].as_string()
    # A run may change its account and start again; only events of its last start belong to the
    # account the row names now.
    restarted = select(later.seq).where(later.run_id == served.run_id, later.seq > served.seq,
                                        later.type == "run.started").exists()
    async with get_session() as s:
        signed_in = {(provider, account): changed for provider, account, changed in (await s.execute(
            select(AgentLoginStatusRow.provider, AgentLoginStatusRow.account_id,
                   AgentLoginStatusRow.changed_at))).all()}
        # Signing in again over a working login leaves changed_at alone.
        sessions = (await s.execute(
            select(AgentLoginSessionRow.provider, AgentLoginSessionRow.account_id,
                   func.max(AgentLoginSessionRow.updated_at))
            .group_by(AgentLoginSessionRow.provider, AgentLoginSessionRow.account_id))).all()
        rows = (await s.execute(
            select(AgentRunRow.capability, AgentRunRow.account_id, model, func.max(served.ts))
            .join(served, served.run_id == AgentRunRow.run_id)
            .where(AgentRunRow.outcome == "completed", AgentRunRow.billing_mode == "subscription",
                   AgentRunRow.last_event_at >= now - RUN_PROOF_WINDOW,
                   served.type == "model.observed",
                   served.payload["kind"].as_string() == "response", ~restarted)
            .group_by(AgentRunRow.capability, AgentRunRow.account_id, model))).all()
    for provider, account, at in sessions:
        if (provider, account) in signed_in:
            signed_in[provider, account] = max(at, signed_in[provider, account])
    proofs: dict[tuple[str, str], dict[str, datetime]] = {}
    for capability, account, name, at in rows:
        key = (CAPABILITY_PROVIDER.get(capability, capability), account)
        if key in signed_in and at >= signed_in[key]:
            proofs.setdefault(key, {})[name] = at
    return proofs
