"""Project views and atomic changes from the owner console: limits, settings, key, removal."""
from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Self

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import load_only

from aibroker import __version__
from aibroker.auth import generate_project_key, hash_project_key
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AuditLogRow, ProjectRow
from aibroker.routes.dashboard_scopes import _PROJECT_SCOPES
from aibroker.services.job_queue import _USAGE_RETENTION_DAYS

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
            db.add(AuditLogRow(actor="console:owner", action="project.edit",
                               target=f"project:{row.id}", metadata_={"limits": diff}))
            await db.flush()
            return _view(row)
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Could not persist limits") from exc


# ─── Project settings, key issue and removal (old dashboard parity, 2026-12-18) ───────────

_EMAIL = Field(default=None, max_length=255, pattern=r"^[^@\s]+@[^@\s]+$")


def project_scopes() -> list[str]:
    """Scopes a project may be granted: every routed capability plus agent and HeyGen."""
    return list(_PROJECT_SCOPES)


def _clean_scopes(scopes: list[str]) -> list[str]:
    known = set(project_scopes())
    clean = list(dict.fromkeys(s.strip() for s in scopes))
    if not clean or any(s not in known for s in clean):
        raise HTTPException(422, "Unknown or empty scope")
    return clean


class ProjectCreate(BaseModel):
    """A new client project. The daily cap is required (0 = free calls only), as before."""
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    name: str = Field(min_length=1, max_length=100)
    owner_email: str | None = _EMAIL
    allowed_scopes: list[str] = Field(min_length=1, max_length=30)
    daily_cost_cap_usd: float = Field(ge=0)
    monthly_cost_cap_usd: float | None = Field(default=None, ge=0)
    total_request_cap: int | None = Field(default=None, ge=0, le=2147483647)


class ProjectPatch(BaseModel):
    """Name, contact and scopes. Limits stay on the limits route."""
    model_config = ConfigDict(extra="forbid", strict=True)
    version: str = Field(pattern=r"^[0-9a-f]{64}$")
    # Defaults are never applied: only the fields sent change (model_fields_set).
    name: str = Field(default="", min_length=1, max_length=100)
    owner_email: str | None = _EMAIL
    allowed_scopes: list[str] = Field(default_factory=list, min_length=1, max_length=30)

    def changes(self) -> dict:
        return {k: getattr(self, k) for k in self.model_fields_set - {"version"}}

    @model_validator(mode="after")
    def _some(self) -> Self:
        if not self.changes():
            raise ValueError("nothing to change")
        return self


def _detail(row: ProjectRow) -> dict:
    """The limits view plus what the settings tab edits. Never the key, its hash or prefix."""
    return {**_view(row), "owner_email": row.owner_email,
            "allowed_scopes": list(row.allowed_scopes or []), "self_signup": row.self_signup,
            "created_at": row.created_at.isoformat() if row.created_at else None}


def _touch(row: ProjectRow) -> None:
    row.updated_at = max(datetime.now(UTC).replace(tzinfo=None),
                         row.updated_at + timedelta(microseconds=1))


async def _locked(db, project_id: int, version: str) -> ProjectRow:
    row = await db.scalar(select(ProjectRow).where(ProjectRow.id == project_id).with_for_update())
    if row is None:
        raise HTTPException(404, "Project not found")
    if version != _view(row)["version"]:
        raise HTTPException(409, "Project changed")
    return row


def _new_key(row: ProjectRow) -> str:
    plain = generate_project_key()
    row.project_key_hash, row.project_key_prefix = hash_project_key(plain), plain[:12]
    return plain


async def project_detail(project_id: int) -> dict:
    try:
        async with get_session() as db:
            row = await db.get(ProjectRow, project_id)
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Projects unavailable") from exc
    if row is None:
        raise HTTPException(404, "Project not found")
    return _detail(row)


async def create_project(body: ProjectCreate) -> dict:
    """-> {"project", "key"}. The key exists in this one response only; the broker keeps its hash."""
    scopes = _clean_scopes(body.allowed_scopes)
    try:
        async with get_session() as db:
            if await db.scalar(select(ProjectRow.id).where(ProjectRow.name == body.name)) is not None:
                raise HTTPException(409, "A project with this name exists")
            row = ProjectRow(name=body.name, owner_email=body.owner_email, allowed_scopes=scopes,
                             daily_cost_cap_usd=body.daily_cost_cap_usd,
                             monthly_cost_cap_usd=body.monthly_cost_cap_usd,
                             total_request_cap=body.total_request_cap,
                             project_key_hash="", project_key_prefix="")
            plain = _new_key(row)
            db.add(row)
            await db.flush()
            db.add(AuditLogRow(actor="console:owner", action="project.create",
                               target=f"project:{row.id}", metadata_={"name": row.name, "scopes": scopes}))
            await db.flush()
            await db.refresh(row)
            return {"project": _detail(row), "key": plain}
    except IntegrityError as exc:
        raise HTTPException(409, "A project with this name exists") from exc
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Could not create the project") from exc


async def update_project(project_id: int, body: ProjectPatch) -> dict:
    changes = body.changes()
    if "allowed_scopes" in changes:
        changes["allowed_scopes"] = _clean_scopes(changes["allowed_scopes"])
    try:
        async with get_session() as db:
            row = await _locked(db, project_id, body.version)
            diff = {k: [getattr(row, k), v] for k, v in changes.items() if getattr(row, k) != v}
            if not diff:
                return _detail(row)
            for k, (_, value) in diff.items():
                setattr(row, k, value)
            _touch(row)
            await db.flush()
            db.add(AuditLogRow(actor="console:owner", action="project.edit",
                               target=f"project:{row.id}", metadata_={"settings": diff}))
            await db.flush()
            return _detail(row)
    except IntegrityError as exc:
        raise HTTPException(409, "A project with this name exists") from exc
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Could not save the project") from exc


async def rotate_project_key(project_id: int, version: str) -> dict:
    """Replace the key at once (the old one stops working); -> {"project", "key"}, shown once."""
    try:
        async with get_session() as db:
            row = await _locked(db, project_id, version)
            plain = _new_key(row)
            _touch(row)
            db.add(AuditLogRow(actor="console:owner", action="project.rotate_token",
                               target=f"project:{row.id}", metadata_={}))
            await db.flush()
            return {"project": _detail(row), "key": plain}
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Could not rotate the key") from exc


async def delete_project(project_id: int, version: str) -> None:
    """Hard delete, as the old dashboard: its key stops at once, usage history stays."""
    try:
        async with get_session() as db:
            row = await _locked(db, project_id, version)
            db.add(AuditLogRow(actor="console:owner", action="project.delete",
                               target=f"project:{row.id}", metadata_={"name": row.name}))
            await db.delete(row)
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Could not delete the project") from exc


def instance_settings() -> dict:
    """The read-only facts of the old Settings page."""
    s = get_settings()
    return {"version": __version__, "public_host": s.PUBLIC_HOST,
            "global_daily_cap_usd": s.GLOBAL_DAILY_CAP_USD,
            "usage_retention_days": _USAGE_RETENTION_DAYS, "project_scopes": project_scopes()}
