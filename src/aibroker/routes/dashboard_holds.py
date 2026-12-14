"""Dashboard: money holds with an unknown provider outcome, and the two buttons that close
them on the operator's confirmation. docs/dashboard.md."""
from __future__ import annotations

from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response

from aibroker.auth import client_ip
from aibroker.auth_session import OwnerSession, require_owner_session
from aibroker.routes.dashboard_pages import _ctx, _guard
from aibroker.services.unknown_hold_actions import close_hold
from aibroker.services.unknown_hold_confirmation import Action, HoldRefused
from aibroker.services.unknown_holds import AGE_AFTER, list_holds
from aibroker.telemetry import audit
from aibroker.web.render import render

router = APIRouter()
PAGE = "/dashboard/holds"


def _back(flash: str) -> RedirectResponse:
    return RedirectResponse(f"{PAGE}?flash={quote_plus(flash)}", status_code=303)


@router.get(PAGE)
async def holds_page(request: Request) -> Response:
    if (r := await _guard(request)):
        return r
    holds = await list_holds()
    return render("holds.html", **_ctx(request, "holds", ("Unknown holds", "Неясные холды")),
                  holds=holds, total=sum(h.amount for h in holds),
                  age_hours=int(AGE_AFTER.total_seconds() // 3600))


async def _close(ref: str, action: Action, request: Request, session: OwnerSession,
                 amount: str, currency: str, reference: str) -> RedirectResponse:
    """A success is audited by close_hold, together with the money; refusals are audited here."""
    ip = client_ip(request)
    try:
        hold, confirmed = await close_hold(
            ref, action, operator=session.user_id, amount=amount, currency=currency,
            reference=reference, ip=ip)
    except HoldRefused as exc:
        await audit(actor=f"tg:{session.user_id}" if session.user_id else "admin",
                    action=f"hold.{action}_refused", target=ref[:120],
                    metadata={"reason": str(exc), "amount": amount[:40],
                              "currency": currency[:10], "reference": reference[:120]}, ip=ip)
        return _back(f"!{exc}")
    done = "charged as spend" if action == "charge" else "refunded"
    return _back(f"Hold of job {hold.job_id} {done}: {confirmed.amount:f} USD")


@router.post(PAGE + "/{ref}/charge")
async def charge_hold(ref: str, request: Request,
                      session: OwnerSession = Depends(require_owner_session),
                      amount: str = Form(""), currency: str = Form(""),
                      reference: str = Form("")) -> RedirectResponse:
    return await _close(ref, "charge", request, session, amount, currency, reference)


@router.post(PAGE + "/{ref}/refund")
async def refund_hold(ref: str, request: Request,
                      session: OwnerSession = Depends(require_owner_session),
                      amount: str = Form(""), currency: str = Form(""),
                      reference: str = Form("")) -> RedirectResponse:
    return await _close(ref, "refund", request, session, amount, currency, reference)
