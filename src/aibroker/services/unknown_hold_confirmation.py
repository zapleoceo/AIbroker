"""Validate a confirmation and reserve its normalized number in the settlement transaction.
The ordinary audit expires. Only a unique SHA-256 digest survives its retention period."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from aibroker.db.budget_models import HoldReferenceKey
from aibroker.db.engine import get_session
from aibroker.db.models import AuditLogRow
from aibroker.services.unknown_holds import Hold, Reason

Action = Literal["charge", "refund"]
_AMOUNT = re.compile(r"[0-9]{1,9}(\.[0-9]{1,8})?")
# A number, not text: no spaces, 3-40 characters with a digit, never more than 8 letters in a
# row, and after a separator every part carries a digit (only a leading prefix may be letters).
_REFERENCE = re.compile(
    r"(?=.{3,40}\Z)(?=[^0-9]*[0-9])(?!.*[A-Za-z]{9})"
    r"(?:[A-Za-z]{1,8}|[A-Za-z0-9]*[0-9][A-Za-z0-9]*)"
    r"(?:[-_./#][A-Za-z0-9]*[0-9][A-Za-z0-9]*)*")

NOT_OPEN: Reason = (
    "This hold is already closed, or its job is still running.",
    "Этот холд уже закрыт, или его задача ещё выполняется.")
NO_OPERATOR: Reason = (
    "Sign in as the operator: a hold cannot be closed without a user id (X-Admin-Key).",
    "Войдите как оператор: без ID пользователя (X-Admin-Key) холд не закрыть.")
BAD_CURRENCY: Reason = ("Choose the currency: only USD is accepted.",
                        "Выберите валюту: принимается только USD.")
BAD_AMOUNT: Reason = (
    "Enter the confirmed amount as a plain number, for example 1.25.",
    "Введите подтверждённую сумму числом, например 1.25.")
CHARGE_ZERO: Reason = (
    "A charge needs an amount above 0. No charge by the provider is a refund.",
    "Для списания сумма должна быть больше 0. Если провайдер не списал, это возврат.")
REFUND_NONZERO: Reason = (
    "A refund needs the confirmed amount 0: the provider charged nothing.",
    "Для возврата подтверждённая сумма должна быть 0: провайдер ничего не списал.")
BAD_REFERENCE: Reason = (
    "Enter only the invoice or ticket number, without words or spaces, for example "
    "INV-2026-0042 (3-40 characters).",
    "Введите только номер счёта или тикета, без слов и пробелов, например INV-2026-0042 "
    "(3-40 символов).")
REFERENCE_USED: Reason = (
    "This number already closed another hold. If one invoice covers several calls, "
    "add the line number, for example INV-2026-0042-L2.",
    "Этим номером уже закрыт другой холд. Если в одном счёте несколько вызовов, "
    "добавьте номер строки, например INV-2026-0042-L2.")


class HoldRefused(Exception):
    def __init__(self, reason: Reason, hold: Hold | None = None) -> None:
        super().__init__(reason[0])
        self.hold = hold


@dataclass(frozen=True)
class Confirmation:
    action: Action
    operator: int
    amount: Decimal
    reference: str

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.reference.lower().encode("ascii")).hexdigest()

    @property
    def evidence(self) -> str:
        return f"{self.reference}: {self.amount:f} USD"


def confirm(action: Action, *, operator: int | None, amount: str, currency: str,
            reference: str) -> Confirmation:
    """Validate the operator's input; HoldRefused says what is wrong."""
    if not operator:
        raise HoldRefused(NO_OPERATOR)
    if currency != "USD":
        raise HoldRefused(BAD_CURRENCY)
    if not _AMOUNT.fullmatch(amount.strip()):
        raise HoldRefused(BAD_AMOUNT)
    value = Decimal(amount.strip())
    if action == "charge" and value == 0:
        raise HoldRefused(CHARGE_ZERO)
    if action == "refund" and value != 0:
        raise HoldRefused(REFUND_NONZERO)
    reference = reference.strip()
    if not _REFERENCE.fullmatch(reference):
        raise HoldRefused(BAD_REFERENCE)
    return Confirmation(action, operator, value, reference)


async def check_reference_free(confirmed: Confirmation) -> None:
    """Early refusal, before any side effect; `record` is the authoritative check."""
    async with get_session() as s:
        if await s.get(HoldReferenceKey, confirmed.digest) is not None:
            raise HoldRefused(REFERENCE_USED)


async def record(s: AsyncSession, hold: Hold, confirmed: Confirmation) -> None:
    """Claim the number and write the evidence. The caller holds the budget lock and moves
    the money in this same transaction: a refusal here rolls everything back."""
    claimed = await s.scalar(text(
        "INSERT INTO hold_reference_keys (digest) VALUES (:digest) "
        "ON CONFLICT (digest) DO NOTHING RETURNING digest"), {"digest": confirmed.digest})
    if claimed is None:
        raise HoldRefused(REFERENCE_USED, hold)
    s.add(AuditLogRow(
        actor=f"tg:{confirmed.operator}", action=f"hold.{confirmed.action}",
        target=confirmed.reference.lower(),
        metadata_={
            "hold": hold.ref, "job_id": hold.job_id, "project_id": hold.project_id,
            "kind": hold.kind, "amount_usd": f"{confirmed.amount:f}", "currency": "USD",
            "reference": confirmed.reference, "operator": confirmed.operator}))
    await s.flush()
