"""Owner-maintained price table: read for billing, edited from the console, audited.

Known rows are listed even before the owner saves them, so an unpublished price shows as
"not set" instead of disappearing. A NULL price is never read as zero.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Self

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from aibroker.db import get_session
from aibroker.db.models import AuditLogRow
from aibroker.db.price_models import ProviderPriceRow

ACTOR = "console:owner"
_A1_SOURCE = ("Not published: docs.vivix.ai (avatar-video-generation, billing/balance, changelog, "
              "accounts-and-billing) and vivix.ai/pricing checked 2026-12-18; vivix.ai/pricing lists only "
              "Streaming Avatar plans, not the vivix-a1 API.")


@dataclass(frozen=True)
class Default:
    provider: str
    model: str
    variant: str
    unit: str
    usd_per_unit: Decimal | None
    source: str
    note: str = ""


# Vivix A1 bills seconds of output video. Owner decision 2026-12-18: price from the table.
DEFAULTS: tuple[Default, ...] = (
    Default("vivix", "vivix-a1", "720p", "usd_per_second", None, _A1_SOURCE, "цена не задана"),
    Default("vivix", "vivix-a1", "480p", "usd_per_second", None, _A1_SOURCE, "цена не задана"),
)


def _row_view(d: dict[str, Any]) -> dict[str, Any]:
    price = d["usd_per_unit"]
    identity = (d["provider"], d["model"], d["variant"], d["unit"],
                None if price is None else str(Decimal(price).normalize()),
                d["source"], d["note"], d["effective_date"])
    return {**d, "usd_per_unit": None if price is None else float(price),
            "effective_date": d["effective_date"].isoformat() if d["effective_date"] else None,
            "version": hashlib.sha256(repr(identity).encode()).hexdigest()}


def _from_row(row: ProviderPriceRow) -> dict[str, Any]:
    return {"provider": row.provider, "model": row.model, "variant": row.variant, "unit": row.unit,
            "usd_per_unit": row.usd_per_unit, "source": row.source, "note": row.note,
            "effective_date": row.effective_date}


def _from_default(d: Default) -> dict[str, Any]:
    return {"provider": d.provider, "model": d.model, "variant": d.variant, "unit": d.unit,
            "usd_per_unit": d.usd_per_unit, "source": d.source, "note": d.note, "effective_date": None}


async def _rows() -> dict[tuple[str, str, str], dict[str, Any]]:
    out = {(d.provider, d.model, d.variant): _from_default(d) for d in DEFAULTS}
    async with get_session() as db:
        for row in await db.scalars(select(ProviderPriceRow)):
            out[(row.provider, row.model, row.variant)] = _from_row(row)
    return out


async def list_prices() -> list[dict[str, Any]]:
    try:
        rows = await _rows()
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Prices unavailable") from exc
    return [_row_view(rows[k]) for k in sorted(rows)]


async def get_price(provider: str, model: str, variant: str) -> Decimal | None:
    """USD per unit, or None when the owner has not set it. A DB failure raises."""
    row = (await _rows()).get((provider, model, variant))
    return None if row is None or row["usd_per_unit"] is None else Decimal(row["usd_per_unit"])


class PricePatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    version: str = Field(pattern=r"^[0-9a-f]{64}$")
    usd_per_unit: float | None = Field(default=None, ge=0, le=1_000_000)
    source: str = Field(default="", max_length=2000)
    note: str = Field(default="", max_length=500)
    effective_date: date | None = Field(default=None, strict=False)
    confirm_clear: bool = False

    def changes(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.model_fields_set - {"version", "confirm_clear"}}

    @model_validator(mode="after")
    def _check(self) -> Self:
        if not self.changes():
            raise ValueError("nothing to change")
        if "usd_per_unit" in self.model_fields_set and self.usd_per_unit is None and not self.confirm_clear:
            raise ValueError("confirm removing the price")
        return self


async def update_price(provider: str, model: str, variant: str, body: PricePatch) -> dict[str, Any]:
    """Upsert one known row. Unknown rows are refused: billing reads only rows it knows."""
    key = (provider, model, variant)
    if key not in {(d.provider, d.model, d.variant) for d in DEFAULTS}:
        raise HTTPException(404, "Unknown price row")
    try:
        async with get_session() as db:
            row = await db.scalar(select(ProviderPriceRow).where(
                ProviderPriceRow.provider == provider, ProviderPriceRow.model == model,
                ProviderPriceRow.variant == variant).with_for_update())
            default = next(d for d in DEFAULTS if (d.provider, d.model, d.variant) == key)
            before = _row_view(_from_row(row) if row else _from_default(default))
            if body.version != before["version"]:
                raise HTTPException(409, "Price changed")
            if row is None:
                row = ProviderPriceRow(provider=provider, model=model, variant=variant,
                                       unit=default.unit, usd_per_unit=default.usd_per_unit,
                                       source=default.source, note=default.note)
                db.add(row)
            changes = body.changes()
            if "usd_per_unit" in changes and changes["usd_per_unit"] is not None:
                changes["usd_per_unit"] = Decimal(str(changes["usd_per_unit"]))
            diff = {k: [str(getattr(row, k)), str(v)] for k, v in changes.items() if getattr(row, k) != v}
            for k, value in changes.items():
                setattr(row, k, value)
            row.updated_at = datetime.now(UTC).replace(tzinfo=None)
            await db.flush()
            db.add(AuditLogRow(actor=ACTOR, action="price.edit", target=f"{provider}/{model}/{variant}",
                               metadata_={"changes": diff}))
            await db.flush()
            return _row_view(_from_row(row))
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Could not save the price") from exc
