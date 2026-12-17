"""Read-only view of reservations with an unknown provider outcome."""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import Response

from aibroker.routes.dashboard_pages import _ctx, _guard
from aibroker.services.unknown_holds import AGE_AFTER, list_holds
from aibroker.web.render import render

router = APIRouter()
PAGE = "/dashboard/holds"


@router.get(PAGE)
async def holds_page(request: Request) -> Response:
    if (r := await _guard(request, console="usage")):
        return r
    holds = await list_holds()
    return render("holds.html", **_ctx(request, "holds", ("Unknown holds", "Неясные холды")),
                  holds=holds, total=sum(h.amount for h in holds),
                  age_hours=int(AGE_AFTER.total_seconds() // 3600))
