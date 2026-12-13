"""Login payloads work once and only while fresh; logout ends sessions server-side."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import time

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from aibroker import session_store
from aibroker.auth_session import (
    COOKIE_NAME,
    SESSION_TTL_S,
    TG_AUTH_FRESHNESS_S,
    TG_AUTH_SKEW_S,
    issue_session_cookie,
    verify_telegram_widget,
)
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AuditLogRow
from aibroker.main import app
from tests import dash_seed as ds

ON_SQLITE = "sqlite" in os.environ.get("DATABASE_URL", "")
BOT = "111:test-token"

client = TestClient(app, headers=ds.same_origin())


@pytest_asyncio.fixture(autouse=True)
async def _writable_audit_log(db):
    """SQLite autoincrements only an INTEGER primary key; audit_log declares BIGINT."""
    if ON_SQLITE:
        async with get_session() as s:
            await s.execute(text("DROP TABLE audit_log"))
            await s.execute(text(
                "CREATE TABLE audit_log (id INTEGER PRIMARY KEY, actor VARCHAR(100) NOT NULL, "
                "action VARCHAR(50) NOT NULL, target VARCHAR(120), metadata JSON NOT NULL, "
                "ip VARCHAR(45), created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP)"))


@pytest.fixture(autouse=True)
def _bot(monkeypatch):
    monkeypatch.setattr(get_settings(), "TELEGRAM_BOT_TOKEN", BOT)
    client.cookies.clear()


def _payload(age_s: int = 0, **extra: str) -> dict[str, str]:
    data = {"id": str(get_settings().OWNER_TELEGRAM_ID), "first_name": "D",
            "auth_date": str(int(time.time()) - age_s), **extra}
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hashlib.sha256(BOT.encode()).digest()
    data["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return data


def _login(data: dict[str, str]):
    client.cookies.clear()
    r = client.get("/api/tg_login", params=data, follow_redirects=False)
    client.cookies.clear()
    return r


def _cookie(data: dict[str, str] | None = None) -> str:
    r = _login(data or _payload())
    assert r.headers["location"] == "/dashboard", r.headers["location"]
    return r.headers["set-cookie"].split(f"{COOKIE_NAME}=")[1].split(";")[0]


def _status(cookie: str) -> int:
    """200 for a live session, 303 to /login for a dead one."""
    r = client.get("/dashboard/settings", headers={"Cookie": f"{COOKIE_NAME}={cookie}"},
                   follow_redirects=False)
    return r.status_code


def _logout(headers: dict[str, str]):
    client.cookies.clear()
    return client.post("/logout", headers=headers, follow_redirects=False)


def _as(cookie: str) -> dict[str, str]:
    return {"Cookie": f"{COOKIE_NAME}={cookie}"}


def _rows(action: str) -> list[AuditLogRow]:
    async def _q():
        async with get_session() as s:
            return list((await s.execute(
                select(AuditLogRow).where(AuditLogRow.action == action))).scalars())
    return ds.run(_q())


def _new_worker() -> None:
    """What another uvicorn worker (or a restart) knows in memory: nothing."""
    session_store.reset()


# ─── A login payload is short-lived and single-use ──────────────────────────


def test_freshness_window_is_minutes():
    assert TG_AUTH_FRESHNESS_S <= 10 * 60


@pytest.mark.parametrize("age_s", [TG_AUTH_FRESHNESS_S + 30, -(TG_AUTH_SKEW_S + 30)])
def test_payload_outside_the_window_is_refused(age_s):
    assert verify_telegram_widget(_payload(age_s)) is None
    r = _login(_payload(age_s))
    assert r.headers["location"].startswith("/login?error=")
    assert "set-cookie" not in r.headers


def test_a_little_clock_skew_is_accepted():
    assert verify_telegram_widget(_payload(-(TG_AUTH_SKEW_S - 10))) is not None


def test_payload_logs_in_once():
    data = _payload()
    _cookie(data)
    r = _login(data)
    assert r.headers["location"].startswith("/login?error=")
    assert "set-cookie" not in r.headers


def test_used_payload_is_refused_by_another_worker():
    data = _payload()
    _cookie(data)
    _new_worker()
    assert "set-cookie" not in _login(data).headers


def test_padding_the_query_does_not_make_a_used_payload_new():
    """Empty params are outside the signature; the identity is the signature."""
    data = _payload()
    _cookie(data)
    assert "set-cookie" not in _login({**data, "junk": ""}).headers


def test_audit_row_keeps_a_digest_not_the_payload_hash():
    data = _payload()
    _cookie(data)
    [row] = _rows("login.success")
    assert row.actor == f"tg:{data['id']}"
    assert row.target == hashlib.sha256(data["hash"].encode()).hexdigest()


def test_an_oversized_forwarded_address_is_cut_to_the_column_width():
    client.get("/api/tg_login", params=_payload(), headers={"X-Forwarded-For": "a" * 200},
               follow_redirects=False)
    [row] = _rows("login.success")
    assert row.ip == "a" * 45


async def test_memory_admits_one_of_two_simultaneous_claims():
    got = await asyncio.gather(*(session_store.claim_login("p", actor="tg:1", ip=None)
                                 for _ in range(2)))
    assert sorted(got) == [False, True]


@pytest.mark.skipif(ON_SQLITE, reason="advisory lock is Postgres-only")
async def test_database_admits_one_of_many_simultaneous_claims():
    got = await asyncio.gather(*(session_store._claim_row("d", "tg:1", None)
                                 for _ in range(5)))
    assert sorted(got) == [False] * 4 + [True]


# ─── Logout revokes server-side ─────────────────────────────────────────────


def test_logout_kills_every_session_on_every_worker():
    first, second = _cookie(_payload(2)), _cookie(_payload(1))
    assert _status(first) == _status(second) == 200
    r = _logout(_as(first))
    assert r.headers["location"] == "/login"
    _new_worker()
    assert _status(first) == _status(second) == 303
    assert len(_rows("session.revoke")) == 1


def test_login_right_after_logout_works():
    old = _cookie(_payload(1))
    _logout(_as(old))
    new = _cookie(_payload())
    _new_worker()
    assert _status(new) == 200
    assert _status(old) == 303


def test_revoked_cookie_cannot_post():
    cookie = _cookie()
    _logout(_as(cookie))
    client.cookies.clear()
    r = client.post("/dashboard/keys/1/disable", headers=_as(cookie), follow_redirects=False)
    assert r.status_code == 401


def test_logout_without_a_live_session_revokes_nothing():
    """A scripted client can forge Origin, and holds no cookie or a dead one."""
    dead = _cookie(_payload(1))
    _logout(_as(dead))
    live = _cookie(_payload())
    for headers in ({}, _as("1.9999999999.bad"), _as(dead)):
        assert _logout(headers).status_code == 303
    assert _status(live) == 200
    assert len(_rows("session.revoke")) == 1


def test_admin_key_logout_revokes():
    cookie = _cookie()
    _logout({"X-Admin-Key": get_settings().ADMIN_KEY})
    assert _status(cookie) == 303


def test_cookie_format_is_unchanged_so_existing_sessions_survive_the_upgrade():
    exp = int(time.time()) - 3600 + SESSION_TTL_S
    payload = f"{get_settings().OWNER_TELEGRAM_ID}.{exp}"
    sig = hmac.new(get_settings().SESSION_SECRET.encode(), payload.encode(),
                   hashlib.sha256).hexdigest()
    assert _status(f"{payload}.{sig}") == 200


# ─── Store outage: the owner stays able to log in ───────────────────────────


@pytest.fixture(params=["error", "hang"])
def outage(request, monkeypatch):
    def _broken():
        if request.param == "error":
            raise OSError("database down")

        class _Hang:
            async def __aenter__(self):
                await asyncio.sleep(3600)

            async def __aexit__(self, *exc):
                return False
        return _Hang()

    monkeypatch.setattr(session_store, "get_session", _broken)
    monkeypatch.setattr(session_store, "STORE_TIMEOUT_S", 0.05)


def test_outage_does_not_block_login_or_a_live_session(outage, caplog):
    with caplog.at_level(logging.WARNING, logger="aibroker.session_store"):
        data = _payload()
        cookie = _cookie(data)
        assert _status(cookie) == 200
        assert "set-cookie" not in _login(data).headers      # this worker still remembers
    assert "session store unavailable" in caplog.text
    assert data["hash"] not in caplog.text


def test_outage_logout_says_it_is_local_only(outage):
    cookie = _cookie()
    r = _logout(_as(cookie))
    assert r.headers["location"].startswith("/login?error=")
    assert "Max-Age=0" in r.headers["set-cookie"]
    assert _status(cookie) == 303                            # revoked on this worker


def test_known_revocation_survives_a_later_outage(monkeypatch):
    cookie = _cookie()
    _logout(_as(cookie))
    _new_worker()
    assert _status(cookie) == 303                            # read from the store, then cached

    def _down():
        raise OSError("database down")

    monkeypatch.setattr(session_store, "get_session", _down)
    assert _status(cookie) == 303


def test_fresh_cookie_has_the_full_lifetime():
    _, ttl = issue_session_cookie(1)
    assert ttl == SESSION_TTL_S
