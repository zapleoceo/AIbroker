"""The console can read this one aggregate with the owner's existing Broker session."""
from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from aibroker.auth_session import require_owner_session
from aibroker.services.owner_usage import owner_usage
from aibroker.services.project_usage import default_range
from aibroker.web.render import CONSOLE_ORIGIN

router = APIRouter()


@router.get("/dashboard/usage", dependencies=[Depends(require_owner_session)])
async def owner_usage_report(request: Request, response: Response,
                             from_: Annotated[date | None, Query(alias="from")] = None,
                             to: date | None = None) -> dict[str, Any]:
    """Aggregate only. The project endpoint and its credentials remain separate."""
    origin = request.headers.get("origin")
    if origin and origin not in (CONSOLE_ORIGIN, str(request.base_url).rstrip("/")):
        raise HTTPException(403, "untrusted origin")
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Vary"] = "Origin"
    if origin == CONSOLE_ORIGIN:
        response.headers["Access-Control-Allow-Origin"] = CONSOLE_ORIGIN
        response.headers["Access-Control-Allow-Credentials"] = "true"
    start, end = default_range(datetime.now(UTC).date())
    try:
        return await owner_usage(from_ or start, to or end)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
