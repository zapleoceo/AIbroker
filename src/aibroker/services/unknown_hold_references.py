"""A hold that carries a provider reference is never closed from the panel. This says what the
operator can still do: reconcile the job, or (no working path) why it stays undetermined and
the last step left. Read-only; no provider call. docs/budget-reservations.md."""
from __future__ import annotations

from aibroker.db.budget_models import BudgetReservationRow
from aibroker.db.media_models import MediaDispatchRow
from aibroker.db.models import DeepJobRow, ProjectRow
from aibroker.services.media_dispatch import (
    RECONCILIATION_REQUIRED,
    MediaUnknown,
    _project_can_dispatch,
    _video_provider,
    media_fingerprint,
    media_resume_key,
)

Reason = tuple[str, str]   # (English, Russian)

_CLOSED = ("Cannot be charged or refunded here.", "Здесь нельзя ни списать, ни вернуть.")
_ASK = ("ask the provider about this reference and keep the answer",
        "спросите провайдера по этому идентификатору и сохраните ответ")

JOB_GONE = (("the job row is gone (retention), so the broker cannot reconcile it",
             "строки задачи уже нет (ретеншн), брокер не может провести сверку"), _ASK)
NOT_WAITING = (("the job is not waiting for reconciliation",
                "задача не ждёт сверки"), _ASK)
MISMATCH = (("the stored receipt does not match the job or its hold, so reconciliation "
             "is refused",
             "сохранённая квитанция не совпадает с задачей или холдом, сверка отклоняется"),
            _ASK)
PROJECT = (("the project is disabled or has no video scope",
            "проект выключен или без доступа к видео"),
           ("re-enable it, then reconcile the job", "включите его и проведите сверку задачи"))
KEY = (("the original provider key is gone, changed, disabled or dead",
        "исходный ключ провайдера удалён, изменён, выключен или мёртв"),
       ("restore that key and reconcile the job; if it cannot be restored, " + _ASK[0],
        "восстановите ключ и проведите сверку; если нельзя, " + _ASK[1]))
NO_ID = (("the provider accepted the call but no id was stored, so there is nothing to "
          "reconcile",
          "провайдер принял запрос, но идентификатор не сохранён: сверять нечего"),
         ("find the call in the provider's account and keep the answer",
          "найдите вызов в кабинете провайдера и сохраните ответ"))
VIVIX = (("the broker has no operator reconciliation for Vivix",
          "у брокера нет операторской сверки для Vivix"),
         ("look this task id up at Vivix and keep the answer",
          "проверьте этот task id у Vivix и сохраните ответ"))


def undetermined(case: tuple[Reason, Reason]) -> Reason:
    why, step = case
    return (f"{_CLOSED[0]} Undetermined: {why[0]}. Next step: {step[0]}. The hold stays "
            "counted in the limits.",
            f"{_CLOSED[1]} Не определён: {why[1]}. Что делать: {step[1]}. Холд остаётся "
            "в лимитах.")


def reconcile_next(job_id: int) -> Reason:
    path = f"/admin/media/jobs/{job_id}/reconcile"
    return (f"{_CLOSED[0]} Reconcile first: GET then POST {path} (X-Admin-Key) fetches the "
            "result and books the real cost. If that keeps failing, the hold stays: "
            f"{_ASK[0]}.",
            f"{_CLOSED[1]} Сначала сверка: GET, затем POST {path} (X-Admin-Key) заберёт "
            f"результат и запишет фактическую цену. Если не выходит, холд остаётся: {_ASK[1]}.")


async def reference_state(receipt: MediaDispatchRow, job: DeepJobRow | None,
                          hold: BudgetReservationRow,
                          project: ProjectRow | None) -> tuple[bool, Reason]:
    """(undetermined, what to tell the operator) for a referenced media hold. Mirrors the
    conditions of media_dispatch.claim_media_resume without claiming anything."""
    if not receipt.provider_id:
        return True, undetermined(NO_ID)
    if job is None:
        return True, undetermined(JOB_GONE)
    if (job.status != "error" or job.error_message != RECONCILIATION_REQUIRED
            or job.started_at is None):
        return True, undetermined(NOT_WAITING)
    pid = receipt.project_id
    if (job.capability != "video" or "vivix" in job.request
            or receipt.phase not in ("submitted", "settled")
            or receipt.fingerprint != media_fingerprint(pid, job.request)
            or (hold.project_id, hold.api_key_id) != (pid, receipt.key_id)
            or hold.usage_id != receipt.usage_id):
        return True, undetermined(MISMATCH)
    try:
        if not _project_can_dispatch(project, _video_provider(job)):
            return True, undetermined(PROJECT)
    except MediaUnknown:
        return True, undetermined(MISMATCH)
    try:
        await media_resume_key(
            {c.name: getattr(receipt, c.name) for c in receipt.__table__.columns}, pid)
    except MediaUnknown:
        return True, undetermined(KEY)
    return False, reconcile_next(receipt.job_id)
