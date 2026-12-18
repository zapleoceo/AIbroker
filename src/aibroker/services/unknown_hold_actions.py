"""An operator closes an unknown-outcome hold after checking the provider's invoice:
charge = the amount they confirm becomes spend, refund = the hold is released. Either way
the hold, the job and the evidence change in one transaction under the budget lock. Never
called automatically."""
from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from aibroker.db.budget_models import BudgetReservationRow
from aibroker.db.engine import get_session
from aibroker.db.media_models import MediaDispatchRow
from aibroker.db.models import ApiKeyRow, DeepJobRow
from aibroker.providers.gemini_video import VideoRejected
from aibroker.routing.budget_ledger import lock_budget, refund_debit
from aibroker.routing.selector import record_usage
from aibroker.services.media_dispatch import RESOLVED_NO_SUBMISSION, MediaUnknown
from aibroker.services.unknown_hold_confirmation import (
    NOT_OPEN,
    Action,
    Confirmation,
    HoldRefused,
    check_reference_free,
    confirm,
    record,
)
from aibroker.services.unknown_holds import Hold, list_holds, media_block
from aibroker.services.vivix_billing import BrokerVivixStore
from aibroker.services.vivix_service import VivixService
from aibroker.services.vivix_store import Snapshot
from aibroker.telemetry.request_context import job_request_id


async def _open_receipt(s: AsyncSession, hold: Hold) -> tuple[MediaDispatchRow, DeepJobRow | None]:
    """Re-read under the budget lock: the list the operator acted on may be stale."""
    receipt = await s.get(MediaDispatchRow, hold.job_id, with_for_update=True, populate_existing=True)
    job = await s.get(DeepJobRow, hold.job_id, with_for_update=True)
    if (receipt is None or receipt.reservation_id != hold.ref or receipt.phase != "unknown"
            or receipt.project_id != hold.project_id or receipt.key_id != hold.key_id
            or receipt.usage_id is not None or receipt.model != hold.model
            or (job is not None and (job.status in ("pending", "running")
                                     or job.project_id != hold.project_id or job.capability != hold.kind))):
        raise HoldRefused(NOT_OPEN, hold)
    if blocked := media_block(receipt, job, hold.kind):
        raise HoldRefused(blocked, hold)
    return receipt, job


class _Charged:
    """record_usage's dispatch hook: receipt, job and evidence in the booking transaction."""

    def __init__(self, hold: Hold, confirmed: Confirmation) -> None:
        self.hold, self.confirmed = hold, confirmed
        self.usage_id: int | None = None    # the row this request tried to commit

    async def finalize(self, s: AsyncSession, usage_id: int) -> None:
        receipt = await s.get(MediaDispatchRow, self.hold.job_id)
        if receipt.phase == "settled":
            if receipt.usage_id == usage_id == self.usage_id:
                return    # a replay after a lost commit acknowledgement
            raise HoldRefused(NOT_OPEN, self.hold)
        receipt, job = await _open_receipt(s, self.hold)
        await record(s, self.hold, self.confirmed)
        receipt.phase, receipt.usage_id = "settled", usage_id
        self.usage_id = usage_id
        # The tenant reads this message, so it names the outcome only; the operator's figures
        # stay in the audit row. Speech clients read the unknown state from it: left as is.
        if job is not None and job.capability != "speech":
            job.error_message = f"{job.capability} outcome resolved: billed"


async def _charge(hold: Hold, confirmed: Confirmation) -> None:
    async with get_session() as s:
        job = await s.get(DeepJobRow, hold.job_id)
        key = await s.get(ApiKeyRow, hold.key_id)
    await record_usage(
        api_key_id=key.id, project_id=hold.project_id, lease_id=None, provider=key.provider,
        model=hold.model, capability=hold.kind,
        workflow=job.request.get("workflow") if job else None,
        tokens_in=0, tokens_out=0, cost_usd=float(confirmed.amount), latency_ms=None,
        status="error", error_kind="HoldCharged", http_status=None,
        request_id=job_request_id(hold.job_id), reservation_id=hold.ref,
        media_dispatch=_Charged(hold, confirmed))


async def _refund(hold: Hold, confirmed: Confirmation) -> None:
    async with get_session() as s:
        await lock_budget(s)
        row = await s.get(BudgetReservationRow, hold.ref)
        if (row is None or row.state != "held" or row.project_id != hold.project_id
                or row.api_key_id != hold.key_id or row.usage_id is not None):
            raise HoldRefused(NOT_OPEN, hold)
        _receipt, job = await _open_receipt(s, hold)
        await record(s, hold, confirmed)
        await refund_debit(s, row)
        row.state = "released"
        if job is not None and job.capability != "speech":
            job.error_message = RESOLVED_NO_SUBMISSION    # tenant-visible: no evidence
            job.completed_at = job.completed_at or datetime.now(UTC).replace(tzinfo=None)


class _ConfirmedVivixStore(BrokerVivixStore):
    """Writes the evidence inside the ledger's settlement transaction."""

    def __init__(self, hold: Hold, confirmed: Confirmation) -> None:
        self.hold, self.confirmed, self.settled = hold, confirmed, False

    async def after_settle(self, session: AsyncSession, old: Snapshot,
                           body: dict[str, Any], amount: Decimal) -> None:
        await record(session, self.hold, self.confirmed)
        await super().after_settle(session, old, body, amount)
        self.settled = True


async def _close_vivix(hold: Hold, confirmed: Confirmation) -> None:
    store = _ConfirmedVivixStore(hold, confirmed)
    service = VivixService(store, None)    # ledger only: no provider call
    ids = {"job_id": str(hold.job_id), "project_id": str(hold.project_id)}
    snapshot = await store.load(**ids)
    if snapshot.body.get("task_id"):
        raise HoldRefused(NOT_OPEN, hold)
    if snapshot.body["state"] == "submitting":
        await service.recover_submission(**ids, evidence=confirmed.evidence)
    await service.reconcile(**ids, evidence=confirmed.evidence, actual_usd=str(confirmed.amount))
    if not store.settled:    # settled earlier by someone else with the same figures
        raise HoldRefused(NOT_OPEN, hold)


async def close_hold(ref: str, action: Action, *, operator: int | None, amount: str,
                     currency: str, reference: str) -> tuple[Hold, Confirmation]:
    """Charge or refund one listed hold on the operator's confirmation; HoldRefused says
    why not. Nothing changes on a refusal."""
    confirmed = confirm(action, operator=operator, amount=amount, currency=currency,
                        reference=reference)
    hold = next((h for h in await list_holds() if h.ref == ref), None)
    if hold is None:
        raise HoldRefused(NOT_OPEN)
    blocked = hold.charge_blocked if action == "charge" else hold.refund_blocked
    if blocked:
        raise HoldRefused(blocked, hold)
    await check_reference_free(confirmed)
    try:
        if hold.kind == "vivix":
            await _close_vivix(hold, confirmed)
        elif action == "charge":
            await _charge(hold, confirmed)
        else:
            await _refund(hold, confirmed)
    except (MediaUnknown, VideoRejected, ValueError) as exc:
        raise HoldRefused((str(exc), str(exc)), hold) from exc
    return hold, confirmed
