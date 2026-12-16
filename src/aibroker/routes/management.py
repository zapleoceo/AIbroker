"""Server-to-server management. Disabled until a dedicated digest and scopes are set."""
from __future__ import annotations

import hashlib
import hmac
import re
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response

from aibroker.config import get_settings
from aibroker.services.project_limits import LimitsPatch, management_projects, update_project_limits

router = APIRouter(prefix="/management", include_in_schema=False)
_SCOPES = {"projects:read", "limits:write"}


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
