"""Was a queue job left without an answer only because its subscriptions are out of quota?

Read once, when the job ends (services/job_queue.py). It changes no route, order, deadline or pause:
the client gets `error_code: quota_exhausted` and the time from which a new job can be answered.
docs/api.md, "Status details on every poll".
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from aibroker.agent.accounts import excluded_accounts, exhausted_until
from aibroker.db.models import ProjectRow
from aibroker.providers.subscriptions import PROVIDERS
from aibroker.routing.queues import SUBSCRIPTION_PROVIDERS, QueueVersion
from aibroker.services import subscription_chain, subscription_only

log = logging.getLogger(__name__)
QUOTA_EXHAUSTED = "quota_exhausted"


@dataclass(frozen=True)
class SpentQuota:
    """`resets_at` (naive UTC) is the earliest reset; None when the reset of any account is unknown."""
    resets_at: datetime | None

    @property
    def meta(self) -> dict[str, Any]:
        at = self.resets_at.replace(tzinfo=UTC).isoformat() if self.resets_at else None
        return {"error_class": QUOTA_EXHAUSTED, "quota_resets_at": at}

    def message(self, reason: str) -> str:
        when = f"until {self.resets_at.isoformat()}Z" if self.resets_at else "and the reset time is unknown"
        return f"{reason}; every subscription of the job is out of quota {when}"


async def spent_quota(project: ProjectRow, capability: str, req: dict[str, Any],
                      queue: QueueVersion | None) -> SpentQuota | None:
    """None when anything but the quota kept the job from an answer, or when that cannot be read."""
    if not subscription_chain.subscription_only(req) and (
            queue is None or any(s.provider not in SUBSCRIPTION_PROVIDERS for s in queue.steps)):
        return None      # an API step could have answered as well
    try:
        found = await subscription_only.routes(project, capability, req, queue)
        resets: list[datetime | None] = []
        for model in found.models:
            proven = found.proofs.get(model, frozenset())
            if not subscription_chain.route_configured(project, model, proven):
                continue     # no reset makes it serve this project
            provider = model.partition("/")[0]
            excluded = excluded_accounts() if provider == "claude-sub" else frozenset()
            accounts = [a for a in subscription_chain.project_accounts(project.id, provider, proven)
                        if a not in excluded]
            if not accounts:
                return None
            for account in accounts:
                if not await _out(provider, account, model, req):
                    return None
                resets.append(await exhausted_until(account, PROVIDERS[provider]))
    except Exception:  # noqa: BLE001 - the job must still end, with its ordinary reason
        log.exception("quota state of project %d could not be read", project.id)
        return None
    if not resets:
        return None
    known = [at for at in resets if at is not None]
    return SpentQuota(min(known) if len(known) == len(resets) else None)


async def _out(provider: str, account: str, model: str, req: dict[str, Any]) -> bool:
    """The account is paused by its quota, or this very job has just been refused by it."""
    block = await subscription_chain.account_block(provider, account, video=True)  # the stable code, not a text
    return block == QUOTA_EXHAUSTED or (
        block is None and [model, account] in (req.get("subscription_quota_refusals") or ()))
