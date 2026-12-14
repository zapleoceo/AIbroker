"""An operator closes an unknown-outcome hold after checking the provider's invoice:
charge = the held estimate becomes spend, refund = it is released. Never called
automatically."""
from __future__ import annotations

from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from aibroker.db.budget_models import BudgetReservationRow
from aibroker.db.engine import get_session
from aibroker.db.media_models import MediaDispatchRow
from aibroker.db.models import ApiKeyRow, DeepJobRow
from aibroker.providers.gemini_video import VideoRejected
from aibroker.routing.cost_guard import release_cost
from aibroker.routing.selector import record_usage
from aibroker.services.image_unknown import resolve_unknown_billed
from aibroker.services.media_dispatch import MediaUnknown, resolve_unknown_without_submission
from aibroker.services.unknown_holds import Hold, Reason, list_holds
from aibroker.services.vivix_billing import BrokerVivixStore
from aibroker.services.vivix_service import VivixService
from aibroker.telemetry.request_context import job_request_id

Action = Literal["charge", "refund"]
EVIDENCE = "operator checked the provider invoice"
NOT_OPEN: Reason = (
    "This hold is already closed, or its job is still running.",
    "Этот холд уже закрыт, или его задача ещё выполняется.")


class HoldRefused(Exception):
    def __init__(self, reason: Reason, hold: Hold | None = None) -> None:
        super().__init__(reason[0])
        self.hold = hold


class _Charged:
    """record_usage's dispatch hook: receipt and job change in the booking transaction."""

    def __init__(self, hold: Hold, phase: str) -> None:
        self.hold, self.phase = hold, phase

    async def finalize(self, s: AsyncSession, usage_id: int) -> None:
        receipt = await s.get(MediaDispatchRow, self.hold.job_id)
        if receipt.phase == "settled" and receipt.usage_id == usage_id:
            return    # a replay after a lost commit acknowledgement
        if receipt.phase != self.phase or receipt.reservation_id != self.hold.ref:
            raise MediaUnknown("hold already resolved")
        receipt.phase, receipt.usage_id = "settled", usage_id
        job = await s.get(DeepJobRow, self.hold.job_id, with_for_update=True)
        if job is None:
            return
        if job.status in ("pending", "running"):    # a reconciliation pass took it meanwhile
            raise MediaUnknown("the job is running again")
        if job.capability != "speech":    # speech clients read the unknown state from the message
            job.error_message = f"{job.capability} outcome resolved: billed ({EVIDENCE})"


async def _charge(hold: Hold) -> None:
    if hold.kind == "image" and not hold.provider_ref:
        await resolve_unknown_billed(hold.job_id, hold.project_id, EVIDENCE)
        return
    async with get_session() as s:
        receipt = await s.get(MediaDispatchRow, hold.job_id)
        job = await s.get(DeepJobRow, hold.job_id)
        key = await s.get(ApiKeyRow, hold.key_id)
    await record_usage(
        api_key_id=key.id, project_id=hold.project_id, lease_id=None, provider=key.provider,
        model=hold.model, capability=hold.kind,
        workflow=job.request.get("workflow") if job else None,
        tokens_in=0, tokens_out=0, cost_usd=float(hold.amount), latency_ms=None, status="error",
        error_kind="HoldCharged", http_status=None, request_id=job_request_id(hold.job_id),
        reservation_id=hold.ref, media_dispatch=_Charged(hold, receipt.phase))


async def _refund(hold: Hold) -> None:
    if hold.kind != "speech":
        await resolve_unknown_without_submission(hold.job_id, hold.project_id, EVIDENCE)
        return
    # The job keeps `speech_outcome_unknown`: clients read its state from that message.
    async with get_session() as s:
        key = await s.get(ApiKeyRow, hold.key_id)
    await release_cost(api_key=key, reservation_id=hold.ref)
    async with get_session() as s:
        if (await s.get(BudgetReservationRow, hold.ref)).state != "released":
            raise MediaUnknown("hold already settled")


async def _close_vivix(hold: Hold, action: Action) -> None:
    service = VivixService(BrokerVivixStore(), None)    # ledger only: no provider call
    ids = {"job_id": str(hold.job_id), "project_id": str(hold.project_id)}
    snapshot = await service.store.load(**ids)
    if snapshot.body["state"] == "submitting":
        await service.recover_submission(**ids, evidence=EVIDENCE)
    await service.reconcile(**ids, evidence=EVIDENCE,
                            actual_usd=str(hold.amount) if action == "charge" else "0")


async def close_hold(ref: str, action: Action) -> Hold:
    """Charge or refund one listed hold; HoldRefused says why not."""
    hold = next((h for h in await list_holds() if h.ref == ref), None)
    if hold is None:
        raise HoldRefused(NOT_OPEN)
    blocked = hold.charge_blocked if action == "charge" else hold.refund_blocked
    if blocked:
        raise HoldRefused(blocked, hold)
    try:
        if hold.kind == "vivix":
            await _close_vivix(hold, action)
        elif action == "charge":
            await _charge(hold)
        else:
            await _refund(hold)
    except (MediaUnknown, VideoRejected, ValueError) as exc:
        raise HoldRefused((str(exc), str(exc)), hold) from exc
    return hold
