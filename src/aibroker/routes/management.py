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

from aibroker.config import get_settings
from aibroker.services.owner_usage import owner_usage
from aibroker.services.project_limits import LimitsPatch, management_projects, update_project_limits
from aibroker.services.project_usage import default_range

router = APIRouter(prefix="/management", include_in_schema=False)
_SCOPES = {"projects:read", "limits:write", "usage:read"}
# A second, separate key for Vera's MCP hub connector `aib/broker` (T1 §18.2). It may hold
# only these scopes: never projects:read or limits:write. Which ones are actually granted is
# set by HUB_MANAGEMENT_SCOPES on the server; the read pair is enough for the connector.
_HUB_SCOPES = {"usage:read", "queues:read", "queues:write"}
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


def _require(scope: str):
    async def check(request: Request, response: Response) -> None:
        clients = management_clients()
        if all(scopes is None for _, scopes in clients):
            raise HTTPException(503, "Project management unavailable")
        keys = request.headers.getlist("x-console-key")
        if len(keys) != 1 or not re.fullmatch(_HEX64, keys[0]):
            raise HTTPException(401, "Unauthorized")
        presented = hashlib.sha256(keys[0].encode()).hexdigest()
        for digest, scopes in clients:
            if re.fullmatch(_HEX64, digest) and hmac.compare_digest(presented, digest):
                if scopes is None:
                    raise HTTPException(503, "Project management unavailable")
                if scope not in scopes:
                    raise HTTPException(403, "Not permitted")
                response.headers["Cache-Control"] = "no-store"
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
    """The same aggregate as the owner page `/dashboard/usage`, under the management key."""
    start, end = default_range(datetime.now(UTC).date())
    try:
        return await owner_usage(from_ or start, to or end)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
