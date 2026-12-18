"""Subscription sign-ins, unknown holds and the audit log for the owner console.

Same model as the old dashboard pages (routes/dashboard_subscriptions.py, dashboard_holds.py,
dashboard_pages.audit_page): the broker only records a sign-in request, the account's own
worker runs it, and the pasted code is sealed to that worker at once. The code is never
returned, logged or audited; a session view carries only the sign-in page address while the
worker waits for the owner, and never `user_code`, the public key or the sealed code.
"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from aibroker.agent import login_sessions as ls
from aibroker.agent.account_choices import ACCOUNT_CHOICES
from aibroker.agent.login_status import account_logins
from aibroker.db import get_session
from aibroker.db.models import AgentLoginSessionRow, AuditLogRow
from aibroker.routes import dashboard_queries as q
from aibroker.routes.dashboard_subscriptions import SHOW_FINISHED
from aibroker.services.unknown_holds import AGE_AFTER, list_holds

ACTOR = "console:owner"


class LoginCode(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    code: SecretStr = Field(min_length=1, max_length=4000)


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() + "Z" if value else None


def _session(row: AgentLoginSessionRow | None, now: datetime) -> dict[str, Any] | None:
    if row is None or (row.state not in ls.ACTIVE and now - row.updated_at > SHOW_FINISHED):
        return None
    waiting = row.state == ls.AWAITING
    return {"id": row.id, "state": row.state, "message": row.message,
            "active": row.state in ls.ACTIVE, "wants_code": waiting,
            "verify_url": row.verify_url if waiting else None, "updated_at": _iso(row.updated_at)}


async def _audit(action: str, target: str, metadata: dict[str, Any] | None = None) -> None:
    async with get_session() as db:
        db.add(AuditLogRow(actor=ACTOR, action=action, target=target, metadata_=metadata or {}))


async def subscription_accounts() -> list[dict[str, Any]]:
    """Login health of every subscription account and its current or last-hour sign-in."""
    now = _now()
    out = []
    for acc in await account_logins(now):
        row = await ls.latest_session(acc.provider, acc.account_id)
        out.append({"provider": acc.provider, "account_id": acc.account_id, "name": acc.name,
                    "app": acc.app, "email": acc.email, "plan": acc.plan, "state": acc.state,
                    "reason": acc.reason, "checked_at": _iso(acc.checked_at),
                    "session": _session(row, now)})
    return out


async def start_login(provider: str, account_id: str) -> dict[str, Any]:
    if not any(c.provider == provider and c.account_id == account_id for c in ACCOUNT_CHOICES):
        raise HTTPException(404, "Unknown subscription account")
    session_id = await ls.start_session(provider, account_id)
    await _audit("subscription.relogin", f"{provider}/{account_id} session={session_id}")
    return _session(await ls.get_login(session_id), _now()) or {}


async def submit_login_code(session_id: int, body: LoginCode) -> dict[str, Any]:
    """Seal the code to the worker. 409 when the sign-in no longer waits for one."""
    problem = await ls.submit_code(session_id, body.code.get_secret_value())
    await _audit("subscription.relogin.code", f"session={session_id} ok={problem is None}")
    if problem:
        # Fixed texts from login_sessions/login_seal; none of them quotes the code.
        raise HTTPException(409, problem)
    return _session(await ls.get_login(session_id), _now()) or {}


async def cancel_login(session_id: int) -> dict[str, Any]:
    done = await ls.cancel_session(session_id)
    await _audit("subscription.relogin.cancel", f"session={session_id}")
    if not done:
        raise HTTPException(409, "This sign-in had already finished")
    return _session(await ls.get_login(session_id), _now()) or {}


async def holds() -> dict[str, Any]:
    """Reservations whose provider outcome is unknown. Read-only, as on the old page."""
    rows = await list_holds()
    return {"age_hours": int(AGE_AFTER.total_seconds() // 3600),
            "total_usd": float(sum(h.amount for h in rows)),
            "holds": [{"ref": h.ref, "job_id": str(h.job_id), "project_id": h.project_id,
                       "project": h.project, "kind": h.kind, "model": h.model,
                       "amount_usd": float(h.amount), "since": _iso(h.since),
                       "provider_ref": h.provider_ref, "aged": h.aged,
                       "undetermined": h.undetermined, "guidance": h.guidance[1]} for h in rows]}


async def audit_entries(before: int | None, actor: str | None, action: str | None) -> dict[str, Any]:
    """One page of the audit log, newest first; `action` matches a prefix."""
    rows, more = await q.audit_page(before_id=before, actor=actor, action=action)
    return {"entries": [{**r, "created_at": _iso(r["created_at"])} for r in rows],
            "next_before": rows[-1]["id"] if more and rows else None}
