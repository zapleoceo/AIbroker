"""Server-to-server management. Disabled until a dedicated digest and scopes are set."""
from __future__ import annotations

import hashlib
import hmac
import re
from datetime import UTC, date, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from aibroker.config import get_settings
from aibroker.services import queue_admin
from aibroker.services.owner_usage import owner_usage
from aibroker.services.project_limits import LimitsPatch, management_projects, update_project_limits
from aibroker.services.project_usage import default_range

router = APIRouter(prefix="/management", include_in_schema=False)
_SCOPES = {"projects:read", "limits:write", "usage:read", "queues:read", "queues:write", "observability:read"}
_SCOPES.add("projects:manage")


def _require(scope: str):
    async def check(request: Request, response: Response) -> None:
        settings = get_settings()
        digest = settings.CONSOLE_MANAGEMENT_KEY_SHA256
        scopes = {s.strip() for s in settings.CONSOLE_MANAGEMENT_SCOPES.split(",") if s.strip()}
        if not re.fullmatch("[a-f0-9]{64}", digest) or not scopes or not scopes <= _SCOPES:
            raise HTTPException(503, "Project management unavailable")
        keys = request.headers.getlist("x-console-key")
        if (len(keys) != 1 or not re.fullmatch("[a-f0-9]{64}", keys[0])
                or not hmac.compare_digest(hashlib.sha256(keys[0].encode()).hexdigest(), digest)):
            raise HTTPException(401, "Unauthorized")
        if scope not in scopes:
            raise HTTPException(403, "Not permitted")
        response.headers["Cache-Control"] = "no-store"

    return Depends(check)


_SCOPES.update({"providers:manage", "subscriptions:manage"})


@router.get("/projects", dependencies=[_require("projects:read")])
async def console_projects() -> list[dict]:
    return await management_projects()


@router.patch("/projects/{project_id}/limits", dependencies=[_require("limits:write")])
async def console_limits(project_id: Annotated[int, Path(gt=0, le=2**63 - 1)], body: LimitsPatch) -> dict:
    return await update_project_limits(project_id, body)


@router.get("/usage", dependencies=[_require("usage:read")])
async def console_usage(from_: Annotated[date | None, Query(alias="from")] = None,
                        to: date | None = None) -> dict[str, Any]:
    """The same aggregate as the owner page `/dashboard/usage`, under the management key."""
    start, end = default_range(datetime.now(UTC).date())
    try:
        return await owner_usage(from_ or start, to or end)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


_NAME = Path(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")


class _Activate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    op: str = Field(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")


class _Rollback(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_current: int = Field(ge=0)   # the version the caller saw as active (0: built-in)
    to: int = Field(ge=0)                 # explicit target (0: built-in chain of a system queue, inactive for the others)
    op: str = Field(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")   # operation id, one per click


@router.get("/queues", dependencies=[_require("queues:read")])
async def console_queues() -> list[dict]:
    return await queue_admin.list_queues()


@router.get("/queues/{name}", dependencies=[_require("queues:read")])
async def console_queue(name: Annotated[str, _NAME]) -> dict:
    return await queue_admin.get_queue(name)


@router.get("/queues/{name}/stats", dependencies=[_require("queues:read")])
async def console_queue_stats(name: Annotated[str, _NAME], hours: Annotated[int, Query(ge=1, le=168)] = 24) -> dict:
    return await queue_admin.stats(name, hours)


@router.post("/queues/{name}/versions", dependencies=[_require("queues:write")])
async def console_queue_draft(name: Annotated[str, _NAME], body: queue_admin.VersionIn) -> dict:
    return await queue_admin.create_version(name, body)


@router.post("/queues/{name}/save", dependencies=[_require("queues:write")])
async def console_queue_save(name: Annotated[str, _NAME], body: queue_admin.SaveIn) -> dict:
    return await queue_admin.save(name, body)


@router.post("/queues/{name}/versions/{version}/check", dependencies=[_require("queues:read")])
async def console_queue_check(name: Annotated[str, _NAME], version: Annotated[int, Path(gt=0)]) -> dict:
    return await queue_admin.check(name, version)


@router.post("/queues/{name}/versions/{version}/activate", dependencies=[_require("queues:write")])
async def console_queue_activate(name: Annotated[str, _NAME], version: Annotated[int, Path(gt=0)],
                                 body: _Activate | None = None) -> dict:
    return await queue_admin.activate(name, version, body.op if body else None)


@router.post("/queues/{name}/rollback", dependencies=[_require("queues:write")])
async def console_queue_rollback(name: Annotated[str, _NAME], body: _Rollback) -> dict:
    return await queue_admin.rollback(name, body.expected_current, body.to, body.op)


@router.get("/health", dependencies=[_require("queues:read")])
async def console_health() -> dict:
    return await queue_admin.health()
