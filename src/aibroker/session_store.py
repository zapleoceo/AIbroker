"""Login and session state shared by the uvicorn workers: used login payloads and the
logout cutoff, kept as audit_log rows in Postgres. Redis is not used: it is optional,
evicts and is not persisted, so a logout could be forgotten.

A store outage never blocks the owner. Each worker falls back to what it remembers: a
used payload is refused by that worker (others only until the freshness window closes),
and sessions stay valid unless this worker already knows they were revoked.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time

from sqlalchemy import select, text

from aibroker.db import get_session
from aibroker.db.models import AuditLogRow

log = logging.getLogger(__name__)

STORE_TIMEOUT_S = 3.0      # a hung database counts as down
_USED_TTL_S = 3600.0       # in memory; well past the login freshness window
_LOGIN = "login.success"
_REVOKE = "session.revoke"
_IP_LEN = 45    # audit_log.ip; X-Forwarded-For is caller-supplied, a long one must not fail the write

_used: dict[str, float] = {}
_revoked_before = 0


def reset() -> None:
    """Forget the in-memory state (tests)."""
    global _revoked_before
    _used.clear()
    _revoked_before = 0


def _unavailable(exc: Exception) -> None:
    log.warning("session store unavailable (%s); using this worker's memory", type(exc).__name__)


async def _claim_row(digest: str, actor: str, ip: str | None) -> bool:
    async with get_session() as s:
        if s.get_bind().dialect.name == "postgresql":
            # No unique constraint on audit_log: serialise claims of one payload instead.
            await s.execute(text("SELECT pg_advisory_xact_lock(hashtext(:d))"), {"d": digest})
        used = await s.execute(select(AuditLogRow.id).where(
            AuditLogRow.action == _LOGIN, AuditLogRow.target == digest).limit(1))
        if used.first() is not None:
            return False
        s.add(AuditLogRow(actor=actor, action=_LOGIN, target=digest, ip=ip and ip[:_IP_LEN]))
    return True


async def claim_login(proof: str, *, actor: str, ip: str | None) -> bool:
    """True the first time a verified login payload is presented; records the login."""
    digest = hashlib.sha256(proof.encode()).hexdigest()
    now = time.monotonic()
    for key in [k for k, expires in _used.items() if expires <= now]:
        del _used[key]
    if digest in _used:
        return False
    _used[digest] = now + _USED_TTL_S    # before the first await: atomic within a worker
    try:
        return await asyncio.wait_for(_claim_row(digest, actor, ip), STORE_TIMEOUT_S)
    except Exception as e:
        _unavailable(e)
        return True


async def _read_cutoff() -> int:
    async with get_session() as s:
        row = await s.execute(
            select(AuditLogRow.target).where(AuditLogRow.action == _REVOKE)
            .order_by(AuditLogRow.created_at.desc(), AuditLogRow.id.desc()).limit(1))
        return int(row.scalar() or 0)


async def revoked_before() -> int:
    """Sessions issued at or before this Unix second are dead (0: no logout yet)."""
    global _revoked_before
    try:
        stored = await asyncio.wait_for(_read_cutoff(), STORE_TIMEOUT_S)
    except Exception as e:
        _unavailable(e)
    else:
        _revoked_before = max(_revoked_before, stored)
    return _revoked_before


async def _write_cutoff(cutoff: int, actor: str, ip: str | None) -> None:
    async with get_session() as s:
        s.add(AuditLogRow(actor=actor, action=_REVOKE, target=str(cutoff), ip=ip and ip[:_IP_LEN]))


async def revoke_sessions(*, actor: str, ip: str | None) -> bool:
    """End every session issued until now. False: only this worker knows about it."""
    global _revoked_before
    cutoff = int(time.time())
    _revoked_before = max(_revoked_before, cutoff)
    try:
        await asyncio.wait_for(_write_cutoff(cutoff, actor, ip), STORE_TIMEOUT_S)
    except Exception as e:
        _unavailable(e)
        return False
    return True
