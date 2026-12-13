"""Login payloads work once and only while fresh; logout ends sessions server-side; with the
store down nothing is issued or changed (fail-closed).

audit_log is made writable on SQLite (writable_audit_log), so every test goes through the
database. Only the simultaneous-claim test is Postgres-only."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import importlib.util
import logging
import os
import time
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from aibroker import auth_session, session_store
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
from aibroker.db.models import ApiKeyRow, AuditLogRow
from aibroker.main import app
from aibroker.routes import dashboard
from tests import dash_seed as ds

ON_SQLITE = "sqlite" in os.environ.get("DATABASE_URL", "")
BOT = "111:test-token"
pytestmark = pytest.mark.usefixtures("writable_audit_log")

client = TestClient(app, headers=ds.same_origin())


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


def _post(headers: dict[str, str]):
    client.cookies.clear()
    return client.post("/dashboard/keys/1/disable", headers=headers, follow_redirects=False)


def _key_active() -> bool:
    async def _q():
        async with get_session() as s:
            return (await s.get(ApiKeyRow, 1)).is_active
    return ds.run(_q())


def _rows(action: str) -> list[AuditLogRow]:
    async def _q():
        async with get_session() as s:
            return list((await s.execute(
                select(AuditLogRow).where(AuditLogRow.action == action))).scalars())
    return ds.run(_q())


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


@pytest.mark.skipif(ON_SQLITE, reason="advisory lock is Postgres-only")
async def test_database_admits_one_of_many_simultaneous_claims():
    got = await asyncio.gather(*(session_store._claim_row("d", "tg:1", None)
                                 for _ in range(5)))
    assert sorted(got) == [False] * 4 + [True]


# ─── Logout revokes server-side ─────────────────────────────────────────────


def test_logout_kills_every_session():
    first, second = _cookie(_payload(2)), _cookie(_payload(1))
    assert _status(first) == _status(second) == 200
    r = _logout(_as(first))
    assert r.headers["location"] == "/login"
    session_store.reset()                                     # a restart remembers nothing
    assert _status(first) == _status(second) == 303
    assert len(_rows("session.revoke")) == 1


def test_login_right_after_logout_works():
    old = _cookie(_payload(1))
    _logout(_as(old))
    new = _cookie(_payload())
    assert _status(new) == 200
    assert _status(old) == 303


def test_revoked_cookie_cannot_post():
    cookie = _cookie()
    _logout(_as(cookie))
    assert _post(_as(cookie)).status_code == 401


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


# ─── Two workers: separate memory, one database ─────────────────────────────


def _load_worker():
    """A second copy of session_store: its own in-memory state, the same database."""
    spec = importlib.util.spec_from_file_location("session_store_copy", session_store.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def workers(monkeypatch):
    """(a, b, on): requests made inside `with on(worker):` are served with that worker's state."""
    @contextmanager
    def on(worker):
        with monkeypatch.context() as m:
            m.setattr(auth_session, "session_store", worker)
            m.setattr(dashboard, "session_store", worker)
            yield

    return _load_worker(), _load_worker(), on


def test_payload_claimed_on_one_worker_is_refused_on_the_other(workers):
    a, b, on = workers
    data = _payload()
    with on(a):
        _cookie(data)
    with on(b):
        r = _login(data)
    assert r.headers["location"].startswith("/login?error=Login+link+already+used")
    assert "set-cookie" not in r.headers
    assert len(_rows("login.success")) == 1


def test_logout_on_one_worker_revokes_the_session_on_the_other(workers):
    a, b, on = workers
    with on(a):
        cookie = _cookie()
    with on(b):
        assert _status(cookie) == 200
    with on(a):
        assert _logout(_as(cookie)).headers["location"] == "/login"
    with on(b):
        assert _status(cookie) == 303
        assert _post(_as(cookie)).status_code == 401
    assert b._revoked_before == a._revoked_before > 0
    assert session_store._revoked_before == 0                 # neither used the app's own copy


# ─── Store down: nothing is issued or changed (fail-closed) ─────────────────


@pytest.fixture(params=["error", "hang"])
def take_down(request, monkeypatch):
    """Call it to make the session store fail or hang; the rest of the database stays up."""
    def _broken():
        if request.param == "error":
            raise OSError("database down")

        class _Hang:
            async def __aenter__(self):
                await asyncio.sleep(3600)

            async def __aexit__(self, *exc):
                return False
        return _Hang()

    real = session_store.get_session, session_store.STORE_TIMEOUT_S

    def _set(get_session, timeout_s):
        monkeypatch.setattr(session_store, "get_session", get_session)
        monkeypatch.setattr(session_store, "STORE_TIMEOUT_S", timeout_s)

    def _take_down():
        _set(_broken, 0.05)

    _take_down.restore = lambda: _set(*real)
    return _take_down


def _refused(r, *said: str) -> None:
    assert r.status_code == 503
    assert r.headers["content-type"].startswith("text/plain")
    assert "database" in r.text and "unavailable" in r.text
    for words in said:
        assert words in r.text


def test_store_down_login_is_refused_and_the_payload_is_not_spent(take_down, caplog):
    data = _payload()
    with caplog.at_level(logging.WARNING, logger="aibroker.session_store"):
        take_down()
        r = _login(data)
    _refused(r, "no session was issued")
    assert "set-cookie" not in r.headers
    assert "session store unavailable" in caplog.text
    assert data["hash"] not in caplog.text
    take_down.restore()
    _cookie(data)


def test_login_is_refused_when_only_the_claim_cannot_be_written(monkeypatch):
    async def _broken(*args):
        raise OSError("read-only database")

    monkeypatch.setattr(session_store, "_claim_row", _broken)
    r = _login(_payload())
    _refused(r, "no session was issued")
    assert "set-cookie" not in r.headers


def test_store_down_cookie_post_is_refused_and_changes_nothing(take_down):
    ds.seed(ds.key(1, "gemini", "k"))
    cookie = _cookie()
    take_down()
    _refused(_post(_as(cookie)), "Nothing was shown or changed")
    assert _key_active()


def test_store_down_does_not_change_the_same_origin_rule(take_down):
    ds.seed(ds.key(1, "gemini", "k"))
    cookie = _cookie()
    take_down()
    assert _post({**_as(cookie), "Origin": "https://evil.example"}).status_code == 403
    assert _key_active()


PRIVATE = "very-private-key-label"
PRIVATE_PAGES = ["/dashboard", "/dashboard/providers", "/dashboard/projects",
                 "/dashboard/requests", "/dashboard/requests.csv", "/dashboard/audit",
                 "/dashboard/settings", "/dashboard/keys/1/edit", "/dashboard/subscriptions"]


@pytest.mark.parametrize("path", PRIVATE_PAGES)
def test_store_down_a_fresh_worker_shows_nothing_private_to_a_revoked_cookie(
        workers, take_down, monkeypatch, path):
    """The worker never saw the logout: it must not guess that the cookie is still good."""
    a, _, on = workers
    ds.seed(ds.key(1, "gemini", PRIVATE))
    with on(a):
        revoked = _cookie()
        _logout(_as(revoked))
    fresh = _load_worker()
    real = session_store.get_session

    def _broken():
        raise OSError("database down")

    monkeypatch.setattr(fresh, "get_session", _broken)
    with on(fresh):
        for headers in (_as(revoked), {**_as(revoked), "HX-Request": "true"}):
            r = client.get(path, headers=headers, follow_redirects=False)
            assert r.status_code == 503, path
            assert PRIVATE not in r.text and "set-cookie" not in r.headers
    assert session_store.get_session is real


def test_store_down_refuses_reads_of_a_live_session_too(take_down):
    cookie = _cookie()
    assert _status(cookie) == 200
    take_down()
    r = client.get("/dashboard", headers=_as(cookie), follow_redirects=False)
    _refused(r, "refused")


def test_store_down_admin_key_and_public_health_keep_working(take_down):
    ds.seed(ds.key(1, "gemini", PRIVATE))
    cookie = _cookie()
    take_down()
    admin = {"X-Admin-Key": get_settings().ADMIN_KEY}
    assert client.get("/dashboard/providers", headers=admin).status_code == 200
    r = client.get("/health", headers=_as(cookie))
    assert r.status_code == client.get("/health").status_code
    assert PRIVATE not in r.text


def test_store_down_logout_reports_failure_and_revokes_nothing(take_down):
    cookie = _cookie()
    take_down()
    r = _logout(_as(cookie))
    _refused(r, "NOT revoked")
    assert "Max-Age=0" in r.headers["set-cookie"]
    take_down.restore()
    assert _status(cookie) == 200                             # any copy of it is still live
    assert not _rows("session.revoke")


def test_logout_that_cannot_be_written_reports_failure(monkeypatch):
    cookie = _cookie()

    async def _broken(*args):
        raise OSError("read-only database")

    monkeypatch.setattr(session_store, "_write_cutoff", _broken)
    r = _logout(_as(cookie))
    _refused(r, "NOT revoked")
    assert "Max-Age=0" in r.headers["set-cookie"]
    assert _status(cookie) == 200


def test_store_down_logout_without_a_session_only_clears_the_cookie(take_down):
    take_down()
    assert _logout({}).headers["location"] == "/login"


def test_store_down_admin_key_is_unaffected(take_down):
    ds.seed(ds.key(1, "gemini", "k"))
    admin = {"X-Admin-Key": get_settings().ADMIN_KEY}
    take_down()
    assert client.get("/dashboard/settings", headers=admin, follow_redirects=False).status_code == 200
    assert _post(admin).status_code == 303
    assert not _key_active()
    _refused(_logout(admin), "NOT revoked")                   # but it cannot claim a revocation


def test_fresh_cookie_has_the_full_lifetime():
    _, ttl = issue_session_cookie(1)
    assert ttl == SESSION_TTL_S
