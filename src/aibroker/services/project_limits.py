"""Limited project views and atomic changes from the owner console."""
from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Self

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import load_only

from aibroker.db import get_session
from aibroker.db.models import AuditLogRow, ProjectRow
from aibroker.telemetry.management_actor import management_actor

FIELDS = ("daily_cost_cap_usd", "monthly_cost_cap_usd", "total_request_cap")


class LimitsPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    version: str = Field(pattern=r"^[0-9a-f]{64}$")
    daily_cost_cap_usd: float | None = Field(default=None, ge=0)
    monthly_cost_cap_usd: float | None = Field(default=None, ge=0)
    total_request_cap: int | None = Field(default=None, ge=0, le=2147483647)
    confirm_clear: bool = False

    def _changes(self) -> dict:
        return {k: getattr(self, k) for k in FIELDS if k in self.model_fields_set}

    @model_validator(mode="after")
    def validate_changes(self) -> Self:
        fields = self._changes()
        if not fields or (None in fields.values() and not self.confirm_clear):
            raise ValueError("Specify limits and confirm any removal")
        return self


def _query():
    return select(ProjectRow).options(load_only(
        ProjectRow.id, ProjectRow.name, ProjectRow.is_active, ProjectRow.updated_at,
        ProjectRow.total_requests_used, *(getattr(ProjectRow, field) for field in FIELDS),
    ))


def _view(row: ProjectRow) -> dict:
    caps = {k: getattr(row, k) for k in FIELDS}
    # Counter updates do not overwrite configuration and may happen during an edit.
    identity = (row.id, row.updated_at.isoformat(), *caps.values())
    return dict(id=row.id, name=row.name, is_active=row.is_active, **caps,
                total_requests_used=row.total_requests_used,
                version=hashlib.sha256(repr(identity).encode()).hexdigest())


async def management_projects() -> list[dict]:
    try:
        async with get_session() as db:
            projects = await db.scalars(_query().order_by(ProjectRow.id))
            return [_view(row) for row in projects]
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Projects unavailable") from exc


async def update_project_limits(project_id: int, body: LimitsPatch) -> dict:
    try:
        async with get_session() as db:
            row = await db.scalar(
                _query().where(ProjectRow.id == project_id).with_for_update()
            )
            if row is None:
                raise HTTPException(404, "Project not found")
            before = _view(row)
            if body.version != before["version"]:
                raise HTTPException(409, "Limits changed")
            diff = {k: [before[k], v] for k, v in body._changes().items() if before[k] != v}
            if not diff:
                return before
            for k, (_, value) in diff.items():
                setattr(row, k, value)
            row.updated_at = max(datetime.now(UTC).replace(tzinfo=None),
                                 row.updated_at + timedelta(microseconds=1))
            await db.flush()
            db.add(AuditLogRow(actor=management_actor(), action="project.edit",
                               target=f"project:{row.id}", metadata_={"limits": diff}))
            await db.flush()
            return _view(row)
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Could not persist limits") from exc
