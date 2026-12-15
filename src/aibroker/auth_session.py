"""Telegram Login Widget verification + HMAC cookie sessions.

Flow:
  1. Browser loads /login → renders TG Login Widget pointed at /api/tg_login
  2. User clicks "Login with Telegram" → TG returns query params
  3. We verify HMAC-SHA256 signature using bot_token-derived key
  4. We check user_id == OWNER_TELEGRAM_ID (single-owner broker)
  5. We set an HMAC-signed cookie with TTL — browser is now authenticated

A payload is accepted once and only for a few minutes; logout revokes every session
issued so far (state shared between workers: session_store). If that store is down no
session is issued and no cookie session is accepted (503).
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

from fastapi import HTTPException, Request

from aibroker import session_store
from aibroker.config import get_settings

log = logging.getLogger(__name__)

COOKIE_NAME = "aib_session"
SESSION_TTL_S = 30 * 24 * 3600   # 30 days
TG_AUTH_FRESHNESS_S = 5 * 60     # oldest auth_date accepted from the TG widget
TG_AUTH_SKEW_S = 60              # tolerated clock difference for a future auth_date


def verify_telegram_widget(data: dict[str, str]) -> int | None:
    """Verify TG Login Widget signature. Returns Telegram user_id or None."""
    s = get_settings()
    if not s.TELEGRAM_BOT_TOKEN:
        return None
    incoming_hash = data.get("hash")
    if not incoming_hash:
        return None
    pairs = sorted(
        (k, v) for k, v in data.items()
        if k != "hash" and v not in (None, "")
    )
    data_check_string = "\n".join(f"{k}={v}" for k, v in pairs)
    secret_key = hashlib.sha256(s.TELEGRAM_BOT_TOKEN.encode()).digest()
    expected = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected.encode(), incoming_hash.encode()):
        log.warning("TG widget signature mismatch")
        return None
    try:
        auth_date = int(data.get("auth_date", "0"))
    except ValueError:
        return None
    age = time.time() - auth_date
    if age > TG_AUTH_FRESHNESS_S or age < -TG_AUTH_SKEW_S:
        log.warning("TG widget auth_date outside the accepted window")
        return None
    try:
        return int(data["id"])
    except (KeyError, ValueError):
        return None


# ─── Session cookies (HMAC-SHA256 signed) ───────────────────────────────────


def _session_secret() -> str:
    s = get_settings().SESSION_SECRET
    if not s:
        raise RuntimeError("SESSION_SECRET not configured")
    return s


def issue_session_cookie(user_id: int, *, after: int = 0) -> tuple[str, int]:
    """Return (cookie_value, max_age_seconds). Format: <user_id>.<exp>.<hmac>.
    The issue time is exp - SESSION_TTL_S; `after` is the logout cutoff it must exceed."""
    exp = max(int(time.time()), after + 1) + SESSION_TTL_S
    payload = f"{user_id}.{exp}"
    sig = hmac.new(_session_secret().encode(), payload.encode(),
                    hashlib.sha256).hexdigest()
    return f"{payload}.{sig}", SESSION_TTL_S


def verify_session_cookie(value: str | None) -> int | None:
    if not value:
        return None
    parts = value.split(".")
    if len(parts) != 3:
        return None
    user_id_s, exp_s, sig = parts
    try:
        user_id = int(user_id_s)
        exp = int(exp_s)
    except ValueError:
        return None
    if exp < time.time():
        return None
    expected = hmac.new(_session_secret().encode(),
                        f"{user_id}.{exp}".encode(),
                        hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected.encode(), sig.encode()):
        return None
    return user_id


# ─── CSRF: unsafe methods must come from our own pages ──────────────────────

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _has_admin_key(request: Request) -> bool:
    admin_hdr = request.headers.get("x-admin-key")
    # Bytes, not str: compare_digest raises TypeError on non-ASCII str (a 500).
    return bool(admin_hdr) and hmac.compare_digest(admin_hdr.encode(),
                                                   get_settings().ADMIN_KEY.encode())


def _is_own_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    own = f"https://{get_settings().PUBLIC_HOST}"       # the one canonical origin
    return f"{parts.scheme}://{parts.netloc}".lower() == own.lower()


def require_same_origin(request: Request) -> None:
    """403 for an unsafe request a browser did not send from https://PUBLIC_HOST.
    The cookie's SameSite=Lax alone lets sibling subdomains post with it. A
    present Origin decides alone, an opaque "null" included; only without the
    header: Sec-Fetch-Site, then Referer. None of them -> refused. X-Admin-Key is
    never attached by a browser on its own: exempt."""
    if request.method in _SAFE_METHODS or _has_admin_key(request):
        return
    _check_origin(request)


def _check_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    fetch_site = request.headers.get("sec-fetch-site")
    if origin is not None:
        ok = _is_own_url(origin)
    elif fetch_site:
        ok = fetch_site == "same-origin"
    else:
        ok = _is_own_url(request.headers.get("referer", ""))
    if not ok:
        log.warning("cross-origin %s refused on %s", request.method, request.url.path)
        raise HTTPException(status_code=403, detail="cross-origin request refused")


# ─── FastAPI dependency ─────────────────────────────────────────────────────


@dataclass
class OwnerSession:
    user_id: int


class StoreUnavailable(HTTPException):
    """503: a cookie session was presented while logouts cannot be checked.
    main.py answers it in plain text."""

    def __init__(self) -> None:
        super().__init__(status_code=503, detail=(
            "The session store (database) is unavailable, so this request was refused: it "
            "cannot be checked that your session has not been logged out. Nothing was "
            "shown or changed. Try again later."))


async def require_owner_session(request: Request) -> OwnerSession:
    """Accept either a live session cookie OR X-Admin-Key (for curl/CI). A cookie
    session may change state only from our own origin (require_same_origin), and is
    accepted only while the session store can be read (StoreUnavailable)."""
    # 1. Admin key fallback — for curl/ops without browser
    if _has_admin_key(request):
        return OwnerSession(user_id=0)  # 0 = admin-key actor
    return await require_named_owner(request)


async def require_named_owner(request: Request) -> OwnerSession:
    """Require a signed, live owner cookie even when the admin key is present."""
    s = get_settings()
    cookie = request.cookies.get(COOKIE_NAME)
    uid = verify_session_cookie(cookie)
    if uid is not None and uid == s.OWNER_TELEGRAM_ID:
        if request.method not in _SAFE_METHODS:
            _check_origin(request)
        cutoff = await session_store.revoked_before()
        if cutoff is None:
            raise StoreUnavailable
        if int(cookie.split(".")[1]) - SESSION_TTL_S > cutoff:
            return OwnerSession(user_id=uid)
    raise HTTPException(status_code=401, detail="login required")
