"""A paid image call whose answer was lost: the job ends, the budget hold stays.

Gemini's unary generateContent gives no receipt, so there is nothing to poll and
nothing to resume. Like video and speech, the job is tied to its hold by a
media_dispatch row in phase `unknown`, and an operator resolves it from the Google
invoice: not billed -> media_dispatch.resolve_unknown_without_submission releases the
hold; billed -> resolve_unknown_billed books the held estimate as spend. Until then
the hold counts against the caps. Retention may delete the job row first: both work
from the receipt and the hold alone.
"""
from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from aibroker.db.budget_models import BudgetReservationRow
from aibroker.db.engine import get_session
from aibroker.db.media_models import MediaDispatchRow
from aibroker.db.models import DeepJobRow
from aibroker.db.resilience import retry_terminal_write
from aibroker.routing.selector import record_usage
from aibroker.services.image_service import CAPABILITY, IMAGE_FIELD, ImagePaidTimeout
from aibroker.services.media_dispatch import (
    MediaUnknown,
    job_allows_resolution,
    media_fingerprint,
)
from aibroker.telemetry.request_context import job_request_id

IMAGE_UNKNOWN = ("image outcome unknown: the paid call timed out and may be billed; "
                 "it is not re-run and its budget hold is kept")
RESOLVED_BILLED = "image outcome resolved: billed"


@retry_terminal_write
async def end_unknown_image(job_id: int, claim: datetime | None,
                            timeout: ImagePaidTimeout) -> None:
    """End this exact claim in `error` and tie the job to the hold, in one transaction.
    A job claimed elsewhere or already terminal is left alone."""
    async with get_session() as s:
        ended = await s.execute(
            update(DeepJobRow)
            .where(DeepJobRow.id == job_id, DeepJobRow.status == "running",
                   DeepJobRow.started_at == claim)
            .values(status="error", error_message=IMAGE_UNKNOWN, run_after=None,
                    completed_at=datetime.now(UTC).replace(tzinfo=None)))
        if ended.rowcount != 1:
            return
        job = await s.get(DeepJobRow, job_id)
        s.add(MediaDispatchRow(
            job_id=job_id, project_id=job.project_id,
            fingerprint=media_fingerprint(job.project_id, job.request), phase="unknown",
            claim=claim, key_id=timeout.key_id, reservation_id=timeout.reservation_id,
            model=timeout.model))
        # Nothing re-runs this job, so the references are dead weight.
        job.request = {k: v for k, v in job.request.items() if k != IMAGE_FIELD}


class _Billed:
    """record_usage's dispatch hook: receipt and job change in the booking transaction."""

    def __init__(self, job_id: int, reason: str) -> None:
        self.job_id, self.reason = job_id, reason

    async def finalize(self, s: AsyncSession, usage_id: int) -> None:
        receipt = await s.get(MediaDispatchRow, self.job_id)
        if receipt.phase == "settled" and receipt.usage_id == usage_id:
            return    # a replay after a lost commit acknowledgement
        if receipt.phase != "unknown":
            raise MediaUnknown("image outcome already resolved")
        receipt.phase, receipt.usage_id = "settled", usage_id
        if (job := await s.get(DeepJobRow, self.job_id)) is not None:
            job.error_message = self.reason


async def resolve_unknown_billed(job_id: int, project_id: int, evidence: str) -> dict:
    """Google billed an unknown image call: settle its hold at the held estimate."""
    async with get_session() as s:
        job = await s.get(DeepJobRow, job_id)
        receipt = await s.get(MediaDispatchRow, job_id)
        if (receipt is None or receipt.project_id != project_id or receipt.phase != "unknown"
                or not job_allows_resolution(job, receipt, CAPABILITY)):
            raise MediaUnknown("not an unknown image job")
        hold = (await s.get(BudgetReservationRow, receipt.reservation_id)
                if receipt.reservation_id else None)
        if hold is None or hold.state != "held":
            raise MediaUnknown("no held reservation to settle")
    cost = float(hold.amount)
    try:
        await record_usage(
            api_key_id=receipt.key_id, project_id=project_id, lease_id=None, provider="gemini",
            model=receipt.model, capability=CAPABILITY,
            workflow=job.request.get("workflow") if job else None,
            tokens_in=0, tokens_out=0, cost_usd=cost, latency_ms=None, status="error",
            error_kind="ImageTimedOut", http_status=None, request_id=job_request_id(job_id),
            reservation_id=hold.id,
            media_dispatch=_Billed(job_id, f"{RESOLVED_BILLED} ({evidence[:200]})"))
    except ValueError as exc:    # released meanwhile, or the hold's key is gone
        raise MediaUnknown(str(exc)) from exc
    return {"job_id": job_id, "status": "error", "reservation_id": hold.id,
            "reservation_state": "settled", "cost_usd": cost}
