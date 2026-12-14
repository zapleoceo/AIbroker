"""Money holds whose provider outcome is unknown: the list and its ageing.

Such a hold stays `held`, so every cap keeps counting it, until an operator charges or
refunds it (unknown_hold_actions). Nothing here moves money. Ageing is a label only, derived
and not stored: AGE_AFTER after the call a hold reads "estimate / not reconciled", and that
transition is written to audit_log once. It never changes what may be done with the hold.
docs/budget-reservations.md.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal

from sqlalchemy import or_, select

from aibroker.db.budget_models import BudgetReservationRow
from aibroker.db.engine import get_session
from aibroker.db.media_models import MediaDispatchRow
from aibroker.db.models import ApiKeyRow, AuditLogRow, DeepJobRow, ProjectRow
from aibroker.db.vivix_models import VivixJobRow
from aibroker.providers.registry import model_spec
from aibroker.services.media_dispatch import (
    _provider_may_have_accepted,
    job_allows_resolution,
)
from aibroker.services.unknown_hold_references import (
    VIVIX,
    Reason,
    reference_state,
    undetermined,
)
from aibroker.telemetry import audit

log = logging.getLogger(__name__)

AGE_AFTER = timedelta(hours=72)
AGED_ACTION = "hold.estimate_unreconciled"
_ACTIVE = ("pending", "running")
_KINDS = ("image", "video", "speech")

UNIDENTIFIED: Reason = (
    "The job row is gone and the model does not say what was called.",
    "Строки задачи уже нет, а по модели не понять, что вызывали.")
NO_KEY: Reason = (
    "The API key of this hold was deleted: it can only be settled by hand.",
    "API-ключ этого холда удалён: закрыть можно только вручную.")
NO_PROJECT: Reason = (
    "The project was deleted: spend cannot be booked to it.",
    "Проект удалён: расход не на что записать.")
JOB_NOT_FAILED: Reason = (
    "The job did not end in error, so the resolution path refuses it.",
    "Задача не завершилась ошибкой, поэтому закрытие отклоняется.")
REFERENCED: Reason = (
    "Cannot be charged or refunded here. The provider accepted this call: it needs "
    "reconciliation. Reload the page for the next step.",
    "Здесь нельзя ни списать, ни вернуть. Провайдер принял запрос: нужна сверка. "
    "Обновите страницу, чтобы увидеть следующий шаг.")


@dataclass(frozen=True)
class Hold:
    ref: str                     # reservation id, or "vivix-<job id>"
    job_id: int | str
    project_id: int
    project: str
    kind: str                    # image | video | speech | vivix | unknown
    model: str | None
    amount: Decimal
    since: datetime | None       # naive UTC time of the call; None = older than job retention
    provider_ref: str | None
    aged: bool
    key_id: int | None
    charge_blocked: Reason | None = None
    refund_blocked: Reason | None = None
    undetermined: bool = False   # referenced, and no working reconcile path


def _is_aged(since: datetime | None) -> bool:
    return since is None or datetime.now(UTC).replace(tzinfo=None) - since >= AGE_AFTER


def _media_kind(receipt: MediaDispatchRow, job: DeepJobRow | None) -> str:
    if job is not None:
        return job.capability if job.capability in _KINDS else "unknown"
    spec = model_spec(receipt.model) if receipt.model else None
    return next((k for k in _KINDS if spec and k in spec.capabilities), "unknown")


def _referenced(receipt: MediaDispatchRow, job: DeepJobRow | None) -> bool:
    return bool(receipt.provider_id) or (
        job is not None and _provider_may_have_accepted(job.result_meta))


def media_block(receipt: MediaDispatchRow, job: DeepJobRow | None,
                kind: str) -> Reason | None:
    """Why this media hold can be neither charged nor refunded; None = it can. A provider
    reference always blocks: such a call is reconciled, whatever its age."""
    if kind not in _KINDS:
        return UNIDENTIFIED
    if _referenced(receipt, job):
        return REFERENCED
    if kind != "speech" and not job_allows_resolution(job, receipt, kind):
        return JOB_NOT_FAILED
    return None


async def _media_holds(projects: dict[int, ProjectRow], keys: set[int]) -> list[Hold]:
    async with get_session() as s:
        rows = (await s.execute(
            select(MediaDispatchRow, BudgetReservationRow, DeepJobRow)
            .join(BudgetReservationRow, BudgetReservationRow.id == MediaDispatchRow.reservation_id)
            .outerjoin(DeepJobRow, DeepJobRow.id == MediaDispatchRow.job_id)
            .where(BudgetReservationRow.state == "held",
                   MediaDispatchRow.phase.in_(("unknown", "submitted")),
                   or_(DeepJobRow.id.is_(None), DeepJobRow.status.not_in(_ACTIVE))))).all()
    out = []
    for receipt, hold, job in rows:
        kind = _media_kind(receipt, job)
        # A later reconciliation pass moves `claim` forward; the admission day does not move.
        since = receipt.claim
        if since is None or since.date() > hold.day:
            since = datetime.combine(hold.day, time.min)
        project = projects.get(receipt.project_id)
        stuck = False
        if _referenced(receipt, job):    # said first: nothing else opens such a hold
            stuck, refund = await reference_state(receipt, job, hold, project)
        else:
            refund = media_block(receipt, job, kind) if receipt.key_id in keys else NO_KEY
        charge = refund or (None if project is not None else NO_PROJECT)
        out.append(Hold(
            ref=hold.id, job_id=receipt.job_id, project_id=receipt.project_id,
            project=project.name if project else f"#{receipt.project_id}", kind=kind,
            undetermined=stuck,
            model=receipt.model, amount=hold.amount, since=since,
            provider_ref=receipt.provider_id, aged=_is_aged(since), key_id=receipt.key_id,
            charge_blocked=charge, refund_blocked=refund))
    return out


async def _vivix_holds(projects: dict[int, ProjectRow], keys: set[int]) -> list[Hold]:
    """Vivix keeps its own ledger: a submission whose answer was lost is `unknown`, or still
    `submitting` when the worker died."""
    async with get_session() as s:
        rows = (await s.scalars(select(VivixJobRow).where(
            VivixJobRow.api_key_id.is_not(None), VivixJobRow.reserved_usd > 0))).all()
        rows = [r for r in rows if r.body.get("state") in ("unknown", "submitting")
                and r.id.isdigit() and r.project_id.isdigit()]
        jobs = {j.id: j for j in (await s.scalars(select(DeepJobRow).where(
            DeepJobRow.id.in_([int(r.id) for r in rows])))).all()}
    out = []
    for r in rows:
        job = jobs.get(int(r.id))
        if job is not None and job.status in _ACTIVE:
            continue
        pid = int(r.project_id)
        since = (job.started_at or job.created_at) if job is not None else None
        project = projects.get(pid)
        referenced = bool(r.body.get("task_id"))
        blocked = (undetermined(VIVIX) if referenced else
                   NO_KEY if r.api_key_id not in keys else
                   None if project is not None else NO_PROJECT)
        out.append(Hold(
            ref=f"vivix-{r.id}", job_id=int(r.id), project_id=pid,
            project=project.name if project else f"#{pid}", kind="vivix",
            model=r.body.get("model"), undetermined=referenced,
            amount=r.reserved_usd, since=since, provider_ref=r.body.get("task_id"),
            aged=_is_aged(since), key_id=r.api_key_id,
            charge_blocked=blocked, refund_blocked=blocked))
    return out


async def list_holds() -> list[Hold]:
    """Every open unknown-outcome hold of a job that is no longer running, oldest first."""
    async with get_session() as s:
        projects = {p.id: p for p in (await s.scalars(select(ProjectRow))).all()}
        keys = set((await s.scalars(select(ApiKeyRow.id))).all())
    holds = await _media_holds(projects, keys) + await _vivix_holds(projects, keys)
    return sorted(holds, key=lambda h: (h.since or datetime.min, h.ref))


async def mark_aged() -> int:
    """Log each hold's transition to "estimate / not reconciled" once; -> how many now."""
    aged = [h for h in await list_holds() if h.aged]
    if not aged:
        return 0
    async with get_session() as s:
        logged = set((await s.scalars(select(AuditLogRow.target).where(
            AuditLogRow.action == AGED_ACTION,
            AuditLogRow.target.in_([h.ref for h in aged])))).all())
    new = [h for h in aged if h.ref not in logged]
    for h in new:
        log.warning("hold %s (%s job %s, project %s, $%s) is unconfirmed for over %d h: "
                    "estimate / not reconciled; it stays in the budget until charged or refunded",
                    h.ref, h.kind, h.job_id, h.project_id, h.amount,
                    AGE_AFTER // timedelta(hours=1))
        await audit(actor="monitor", action=AGED_ACTION, target=h.ref, metadata={
            "project_id": h.project_id, "job_id": h.job_id, "kind": h.kind,
            "amount_usd": float(h.amount)})
    return len(new)
