"""Server-to-server management. Disabled until a dedicated digest and scopes are set.

Two separate keys: the owner console (`CONSOLE_MANAGEMENT_*`) and Vera's MCP hub connector
`aib/broker` (`HUB_MANAGEMENT_*`). Both are sent in `X-Console-Key` and may hold the same scopes. The
hub's changes are journaled as `hub:<agent>`, and it never receives a project key."""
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
from aibroker.telemetry.management_actor import set_console, set_hub

router = APIRouter(prefix="/management", include_in_schema=False)
_SCOPES = {"projects:read", "projects:manage", "limits:write", "usage:read", "queues:read", "queues:write",
           "observability:read", "providers:manage", "subscriptions:manage", "jobs:read", "jobs:run"}
_HEX64 = "[a-f0-9]{64}"
_HUB_AGENT_HEADER = "x-vera-hub-agent"


def _granted(digest: str, raw: str) -> set[str] | None:
    """Scopes of one configured client, or None when its configuration is unusable."""
    scopes = {s.strip() for s in raw.split(",") if s.strip()}
    if not re.fullmatch(_HEX64, digest) or not scopes or not scopes <= _SCOPES:
        return None
    return scopes


def management_clients() -> list[tuple[str, set[str] | None]]:
    """(digest, scopes) for the console key and the hub key. A hub digest equal to the console
    digest is refused: the journal could not tell the two clients apart."""
    settings = get_settings()
    console = settings.CONSOLE_MANAGEMENT_KEY_SHA256
    hub = settings.HUB_MANAGEMENT_KEY_SHA256
    return [(console, _granted(console, settings.CONSOLE_MANAGEMENT_SCOPES)),
            (hub, None if hub == console else _granted(hub, settings.HUB_MANAGEMENT_SCOPES))]


def _require(scope: str):
    async def check(request: Request, response: Response) -> None:
        clients = management_clients()
        if all(scopes is None for _, scopes in clients):
            raise HTTPException(503, "Project management unavailable")
        keys = request.headers.getlist("x-console-key")
        if len(keys) != 1 or not re.fullmatch(_HEX64, keys[0]):
            raise HTTPException(401, "Unauthorized")
        presented = hashlib.sha256(keys[0].encode()).hexdigest()
        console, hub = clients
        if hub[0] == console[0] and hmac.compare_digest(presented, console[0]):
            raise HTTPException(403, "Not permitted")
        for is_hub, (digest, scopes) in ((False, console), (True, hub)):
            if re.fullmatch(_HEX64, digest) and hmac.compare_digest(presented, digest):
                if scopes is None:
                    raise HTTPException(503, "Project management unavailable")
                if scope not in scopes:
                    raise HTTPException(403, "Not permitted")
                response.headers["Cache-Control"] = "no-store"
                if is_hub:
                    set_hub(request.headers.get(_HUB_AGENT_HEADER))
                else:
                    set_console()
                return
        raise HTTPException(401, "Unauthorized")

    return Depends(check)


@router.get("/projects", dependencies=[_require("projects:read")])
async def console_projects() -> list[dict]:
    return await management_projects()


@router.patch("/projects/{project_id}/limits", dependencies=[_require("limits:write")])
async def console_limits(project_id: Annotated[int, Path(gt=0, le=2**63 - 1)], body: LimitsPatch) -> dict:
    return await update_project_limits(project_id, body)


@router.get("/usage", dependencies=[_require("usage:read")])
async def console_usage(from_: Annotated[date | None, Query(alias="from")] = None,
                        to: date | None = None) -> dict[str, Any]:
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
async def console_queue_stats(name: Annotated[str, _NAME],
                              hours: Annotated[int, Query(ge=1, le=168)] = 24) -> dict:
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
