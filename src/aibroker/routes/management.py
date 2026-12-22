"""Server-to-server management. Disabled until a dedicated digest and scopes are set.

Two separate keys: the owner console (`CONSOLE_MANAGEMENT_*`) and Vera's MCP hub connector
(`HUB_MANAGEMENT_*`, no projects/limits scopes). Both are sent in `X-Console-Key`."""
from __future__ import annotations

import hashlib
import hmac
import re
from datetime import UTC, date, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import ProjectRow
from aibroker.services import queue_admin
from aibroker.services.owner_usage import owner_usage
from aibroker.services.project_limits import LimitsPatch, management_projects, update_project_limits
from aibroker.services.project_usage import default_range

router = APIRouter(prefix="/management", include_in_schema=False)
_SCOPES = {"projects:read", "limits:write", "usage:read", "queues:read", "queues:write", "observability:read"}
_SCOPES.add("projects:manage")
# A second, separate key for Vera's MCP hub connector `aib/broker` (T1 §18.2). It may hold
# only these scopes: never projects:read or limits:write. Which ones are actually granted is
# set by HUB_MANAGEMENT_SCOPES on the server; the read pair is enough for the connector.
_HUB_SCOPES = {"usage:read", "queues:read", "queues:write"}
# Deployment binding for aib/broker. Never infer a project from request data.
_VERA_ID = 2
_HEX64 = "[a-f0-9]{64}"


def _granted(digest: str, raw: str, allowed: set[str]) -> set[str] | None:
    """Scopes of one configured client, or None when its configuration is unusable."""
    scopes = {s.strip() for s in raw.split(",") if s.strip()}
    if not re.fullmatch(_HEX64, digest) or not scopes or not scopes <= allowed:
        return None
    return scopes


def management_clients() -> list[tuple[str, set[str] | None]]:
    """(digest, scopes) for the console key and the hub key. A hub digest equal to the console
    digest is refused: one key must never collect the rights of both clients."""
    settings = get_settings()
    console = settings.CONSOLE_MANAGEMENT_KEY_SHA256
    hub = settings.HUB_MANAGEMENT_KEY_SHA256
    return [(console, _granted(console, settings.CONSOLE_MANAGEMENT_SCOPES, _SCOPES)),
            (hub, None if hub == console else _granted(hub, settings.HUB_MANAGEMENT_SCOPES, _HUB_SCOPES))]


def _require(scope: str, *, project_reader: bool = False):
    async def check(request: Request, response: Response) -> int | None:
        clients = management_clients()
        if all(scopes is None for _, scopes in clients):
            raise HTTPException(503, "Project management unavailable")
        keys = request.headers.getlist("x-console-key")
        if len(keys) != 1 or not re.fullmatch(_HEX64, keys[0]):
            raise HTTPException(401, "Unauthorized")
        presented = hashlib.sha256(keys[0].encode()).hexdigest()
        console, hub = clients
        # If both clients share the same credential there is no way to
        # distinguish a reader from the console. Never select the wider role.
        if hub[0] == console[0] and hmac.compare_digest(presented, console[0]):
            raise HTTPException(403, "Not permitted")
        for is_hub, (digest, scopes) in ((False, console), (True, hub)):
            if re.fullmatch(_HEX64, digest) and hmac.compare_digest(presented, digest):
                if scopes is None:
                    raise HTTPException(503, "Project management unavailable")
                if scope not in scopes:
                    raise HTTPException(403, "Not permitted")
                response.headers["Cache-Control"] = "no-store"
                if not is_hub:
                    return None
                # Only the five GET operations of the H1 reader. In particular
                # a stale write scope must never reach a global mutation.
                if (not project_reader or request.method != "GET"
                        or not set(request.query_params) <= {"from", "to", "hours"}):
                    raise HTTPException(403, "Not permitted")
                async with get_session() as db:
                    name = await db.scalar(select(ProjectRow.name).where(
                        ProjectRow.id == _VERA_ID, ProjectRow.is_active.is_(True)))
                if not name or name.casefold() != "vera":
                    raise HTTPException(503, "Hub project unavailable")
                return _VERA_ID
        raise HTTPException(401, "Unauthorized")

    return Depends(check)


_SCOPES.update({"providers:manage", "subscriptions:manage"})


@router.get("/projects", dependencies=[_require("projects:read")])
async def console_projects() -> list[dict]:
    return await management_projects()


@router.patch("/projects/{project_id}/limits", dependencies=[_require("limits:write")])
async def console_limits(project_id: Annotated[int, Path(gt=0, le=2**63 - 1)], body: LimitsPatch) -> dict:
    return await update_project_limits(project_id, body)


_UsageReader = Annotated[int | None, _require("usage:read", project_reader=True)]
_QueueReader = Annotated[int | None, _require("queues:read", project_reader=True)]


@router.get("/usage")
async def console_usage(project_id: _UsageReader,
                        from_: Annotated[date | None, Query(alias="from")] = None,
                        to: date | None = None) -> dict[str, Any]:
    """The console sees owner totals. The hub is restricted before aggregation."""
    start, end = default_range(datetime.now(UTC).date())
    try:
        return await owner_usage(from_ or start, to or end, project_id=project_id)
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


@router.get("/queues")
async def console_queues(project_id: _QueueReader) -> list[dict]:
    return await queue_admin.list_queues(project_id=project_id)


@router.get("/queues/{name}")
async def console_queue(name: Annotated[str, _NAME], project_id: _QueueReader) -> dict:
    return await queue_admin.get_queue(name, project_id=project_id)


@router.get("/queues/{name}/stats")
async def console_queue_stats(name: Annotated[str, _NAME], project_id: _QueueReader,
                              hours: Annotated[int, Query(ge=1, le=168)] = 24) -> dict:
    return await queue_admin.stats(name, hours, project_id=project_id)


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


@router.get("/health")
async def console_health(project_id: _QueueReader) -> dict:
    return await queue_admin.health(project_id=project_id)
