"""Project management for the owner console, with scoped authentication."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError

from aibroker.agent.account_choices import (
    ACCOUNT_CHOICES,
    ACCOUNT_ONLY,
    NO_ACCOUNTS,
    clean_account_choices,
)
from aibroker.agent.project_access import KNOWN_ACCOUNTS, refresh_access
from aibroker.db import get_session
from aibroker.db.models import AuditLogRow, ProjectRow
from aibroker.routes.dashboard_agent_access import agent_form_values, known_models
from aibroker.routes.dashboard_scopes import _PROJECT_SCOPES, _validate_scope_list
from aibroker.routes.management import _require
from aibroker.services.project_credentials import new_project, rotate_project_key
from aibroker.telemetry.management_actor import is_hub, management_actor

router = APIRouter(prefix="/management", include_in_schema=False,
                   dependencies=[_require("projects:manage")])

_Id = Annotated[int, Path(gt=0, le=2**63 - 1)]
_Name = Annotated[str, Field(min_length=1, max_length=100)]
_Email = Annotated[str, Field(max_length=255)]
_Notes = Annotated[str, Field(max_length=8000)]
_Scopes = Annotated[list[str], Field(min_length=1, max_length=len(_PROJECT_SCOPES))]


class ConsoleProjectCreate(BaseModel):
    """New console projects require a daily cap, including zero for free-only."""

    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    name: _Name
    daily_cost_cap_usd: float = Field(ge=0)
    owner_email: _Email | None = None
    allowed_scopes: _Scopes = Field(default_factory=lambda: ["llm:chat", "llm:embed"])
    total_request_cap: int | None = Field(default=None, ge=0, le=2**31 - 1)
    notes: _Notes = ""


class ConsoleProjectEdit(BaseModel):
    """Metadata patch. Limits and agent access have their own contracts."""

    model_config = ConfigDict(strict=True, extra="forbid")
    name: _Name | None = None
    owner_email: _Email | None = None
    allowed_scopes: _Scopes | None = None
    is_active: bool | None = None
    notes: _Notes | None = None


class ConsoleAgentAccess(BaseModel):
    """Replace a legacy exact model list or select provider-qualified accounts."""

    model_config = ConfigDict(strict=True, extra="forbid")
    enabled: bool
    account_only: bool
    models: list[str] = Field(default_factory=list, max_length=100)
    accounts: list[str] = Field(max_length=len(ACCOUNT_CHOICES))


class ConsoleProjectDetail(BaseModel):
    """Safe project metadata, without stored credentials."""

    id: int
    name: str
    owner_email: str | None
    allowed_scopes: list[str]
    is_active: bool
    project_key_prefix: str | None          # null for the MCP hub: no part of a key goes to an agent
    notes: str
    agent: ConsoleAgentAccess
    daily_cost_cap_usd: float | None
    monthly_cost_cap_usd: float | None
    total_request_cap: int | None
    total_requests_used: int


class ConsoleProjectReceipt(ConsoleProjectDetail):
    """Return the plaintext only to the owner creating or replacing it."""

    project_key: str


def _view(row: ProjectRow) -> ConsoleProjectDetail:
    account_only = row.agent_models == [ACCOUNT_ONLY]
    return ConsoleProjectDetail(
        id=row.id, name=row.name, owner_email=row.owner_email, allowed_scopes=row.allowed_scopes,
        is_active=row.is_active, project_key_prefix=None if is_hub() else row.project_key_prefix, notes=row.notes,
        agent=ConsoleAgentAccess(enabled=row.agent_enabled, account_only=account_only,
                                models=[] if account_only else row.agent_models,
                                accounts=[item for item in row.agent_accounts if item != NO_ACCOUNTS]),
        daily_cost_cap_usd=row.daily_cost_cap_usd, monthly_cost_cap_usd=row.monthly_cost_cap_usd,
        total_request_cap=row.total_request_cap, total_requests_used=row.total_requests_used,
    )


async def _project(db, project_id: int, *, lock: bool = False) -> ProjectRow:
    row = await db.get(ProjectRow, project_id, with_for_update=lock)
    if row is None:
        raise HTTPException(404, "Project not found")
    return row


def _scope_list(scopes: list[str]) -> list[str]:
    result = _validate_scope_list(scopes, project=True)
    if result is None:
        raise HTTPException(422, "Invalid project scopes")
    return result


def _audit(db, action: str, project_id: int, **metadata: object) -> None:
    db.add(AuditLogRow(actor=management_actor(), action=action, target=f"project:{project_id}",
                       metadata_=metadata))


@router.get("/project-options")
async def console_project_options() -> dict:
    return {"scopes": _PROJECT_SCOPES,
            "models": [{"value": bare, "label": full} for bare, full in known_models()],
            "accounts": KNOWN_ACCOUNTS,
            "account_choices": [{"value": c.value, "label": c.account_id, "provider": c.provider, "kind": c.kind}
                                for c in ACCOUNT_CHOICES]}


@router.get("/projects/{project_id}")
async def console_project_detail(project_id: _Id) -> ConsoleProjectDetail:
    async with get_session() as db:
        return _view(await _project(db, project_id))


@router.post("/projects", status_code=201)
async def console_project_create(body: ConsoleProjectCreate) -> ConsoleProjectReceipt | ConsoleProjectDetail:
    """The hub gets the project without its key; the owner issues one in the console (rotate)."""
    data = body.model_dump()
    data["allowed_scopes"] = _scope_list(body.allowed_scopes)
    data["owner_email"] = body.owner_email or None
    try:
        async with get_session() as db:
            row, plain = new_project(**data)
            db.add(row)
            await db.flush()
            detail = _view(row)
            _audit(db, "project.create", row.id, scopes=row.allowed_scopes)
            await db.flush()
    except IntegrityError as exc:
        raise HTTPException(409, "Could not create project with that name") from exc
    if is_hub():
        return detail
    return ConsoleProjectReceipt(**detail.model_dump(), project_key=plain)


@router.patch("/projects/{project_id}")
async def console_project_edit(project_id: _Id, body: ConsoleProjectEdit) -> ConsoleProjectDetail:
    changes = body.model_dump(exclude_unset=True)
    if not changes or any(value is None and field != "owner_email" for field, value in changes.items()):
        raise HTTPException(422, "Supply project fields to edit")
    if body.allowed_scopes is not None:
        changes["allowed_scopes"] = _scope_list(body.allowed_scopes)
    if "owner_email" in changes:
        changes["owner_email"] = body.owner_email or None
    try:
        async with get_session() as db:
            row = await _project(db, project_id, lock=True)
            diff = {field: value for field, value in changes.items() if getattr(row, field) != value}
            for field, value in diff.items():
                setattr(row, field, value)
            if diff:
                _audit(db, "project.edit", row.id, fields=list(diff))
                await db.flush()
            return _view(row)
    except IntegrityError as exc:
        raise HTTPException(409, "Could not save project with that name") from exc


@router.put("/projects/{project_id}/agent")
async def console_project_agent(project_id: _Id, body: ConsoleAgentAccess) -> ConsoleProjectDetail:
    if body.account_only:
        if body.models:
            raise HTTPException(422, "Account-only policy does not accept model selections")
        try:
            accounts = list(clean_account_choices(body.accounts)) or [NO_ACCOUNTS]
        except ValueError as exc:
            raise HTTPException(422, "Unknown subscription account") from exc
        models = [ACCOUNT_ONLY]
    else:
        _, models, accounts = agent_form_values("on", body.models, body.accounts)
        if set(models) != set(body.models) or set(accounts) != set(body.accounts):
            raise HTTPException(422, "Unknown model or account")
        if body.enabled and not (models and accounts):
            raise HTTPException(422, "Select models and accounts for this legacy policy")

    async with get_session() as db:
        row = await _project(db, project_id, lock=True)
        if row.agent_models == [ACCOUNT_ONLY] and not body.account_only:
            raise HTTPException(409, "Project already uses account-only policy")
        if (row.agent_enabled, row.agent_models, row.agent_accounts) != (body.enabled, models, accounts):
            row.agent_enabled, row.agent_models, row.agent_accounts = body.enabled, models, accounts
            _audit(db, "project.agent", row.id, enabled=body.enabled, models=models, accounts=accounts)
            await db.flush()
        detail = _view(row)
    await refresh_access()
    return detail


@router.post("/projects/{project_id}/rotate-token")
async def console_project_rotate(project_id: _Id) -> ConsoleProjectReceipt:
    if is_hub():        # the new key could not be shown, and the old one would stop working
        raise HTTPException(403, "Only the owner console can issue a project key")
    async with get_session() as db:
        row = await _project(db, project_id, lock=True)
        plain = rotate_project_key(row)
        _audit(db, "project.rotate_token", row.id)
        await db.flush()
        detail = _view(row)
    return ConsoleProjectReceipt(**detail.model_dump(), project_key=plain)


@router.delete("/projects/{project_id}", status_code=204)
async def console_project_delete(project_id: _Id) -> Response:
    async with get_session() as db:
        row = await _project(db, project_id, lock=True)
        _audit(db, "project.delete", row.id)
        await db.delete(row)
    return Response(status_code=204, headers={"Cache-Control": "no-store"})
