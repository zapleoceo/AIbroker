"""Server-to-server management. Disabled until a dedicated digest and scopes are set."""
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
