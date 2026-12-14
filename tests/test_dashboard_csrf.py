"""CSRF: an unsafe request authenticated by the session cookie must come from the
broker's own origin. SameSite=Lax does not stop sibling subdomains (same site)."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from aibroker.auth_session import COOKIE_NAME
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import ApiKeyRow
from aibroker.main import app
from tests import dash_seed as ds

client = TestClient(app)  # no default Origin: every case states its own headers
HOST = get_settings().PUBLIC_HOST
OWN = f"https://{HOST}"

UNSAFE_PATHS = [
    "/logout",
    "/dashboard/keys/create",
    "/dashboard/keys/1/disable",
    "/dashboard/keys/1/delete",
    "/dashboard/keys/1/edit",
    "/dashboard/keys/1/test",
    "/dashboard/projects/create",
    "/dashboard/projects/1/edit",
    "/dashboard/projects/1/agent",
    "/dashboard/projects/1/delete",
    "/dashboard/projects/1/rotate-token",
    "/dashboard/subscriptions/claude-sub/claude-2/login",
    "/dashboard/subscriptions/login/1/code",
    "/dashboard/subscriptions/login/1/cancel",
    "/dashboard/holds/x/charge",
    "/dashboard/holds/x/refund",
]

FOREIGN = [
    {},
    {"Origin": "https://evil.example"},
    {"Origin": "https://evil.zapleo.com"},
    {"Origin": f"https://{HOST}.evil.example"},
    {"Origin": "null"},
    {"Origin": "null", "Sec-Fetch-Site": "same-origin"},
    {"Origin": "null", "Referer": f"{OWN}/dashboard"},
    {"Origin": "", "Sec-Fetch-Site": "same-origin"},
    {"Origin": f"http://{HOST}"},
    {"Origin": f"http://{HOST}", "Sec-Fetch-Site": "same-origin"},
    {"Referer": f"http://{HOST}/dashboard"},
    {"Origin": "https://evil.example", "Sec-Fetch-Site": "same-origin"},
    {"Referer": f"https://{HOST}.evil.example/dashboard"},
    {"Referer": f"https://evil.example/?u={OWN}/dashboard"},
    {"Sec-Fetch-Site": "same-site"},
    {"Sec-Fetch-Site": "cross-site", "Referer": f"{OWN}/dashboard"},
    {"Sec-Fetch-Site": "none"},
    {"Origin": "https://[broken"},
]

OWN_SITE = [
    {"Origin": OWN},
    {"Origin": OWN.upper()},
    {"Sec-Fetch-Site": "same-origin"},
    {"Referer": f"{OWN}/dashboard/providers?tab=keys"},
]


def _toggle(headers: dict[str, str], cookies: dict[str, str] | None = None):
    return client.post("/dashboard/keys/1/disable", cookies=cookies, headers=headers,
                       follow_redirects=False)


def _key_active() -> bool:
    async def _go() -> bool:
        async with get_session() as s:
            return (await s.get(ApiKeyRow, 1)).is_active
    return ds.run(_go())


@pytest.mark.parametrize("headers", FOREIGN)
def test_cookie_post_from_elsewhere_is_refused_and_changes_nothing(headers):
    ds.seed(ds.key(1, "gemini", "k"))
    assert _toggle(headers, ds.cookies()).status_code == 403
    assert _key_active()


@pytest.mark.parametrize("headers", OWN_SITE)
def test_cookie_post_from_own_origin_works(headers):
    ds.seed(ds.key(1, "gemini", "k"))
    assert _toggle(headers, ds.cookies()).status_code == 303
    assert not _key_active()


@pytest.mark.parametrize("headers", [{}, {"Origin": "https://evil.example"}])
def test_admin_key_scripts_need_no_origin(headers):
    ds.seed(ds.key(1, "gemini", "k"))
    r = _toggle({**headers, "X-Admin-Key": get_settings().ADMIN_KEY})
    assert r.status_code == 303
    assert not _key_active()


def test_wrong_admin_key_does_not_skip_the_check():
    assert _toggle({"X-Admin-Key": "nope"}, ds.cookies()).status_code == 403


@pytest.mark.parametrize("path", UNSAFE_PATHS)
def test_every_unsafe_dashboard_route_is_guarded(path):
    r = client.post(path, cookies=ds.cookies(), headers={"Origin": "https://evil.example"},
                    follow_redirects=False)
    assert r.status_code == 403
    assert "set-cookie" not in r.headers


def test_reading_pages_needs_no_origin():
    assert ds.get(client, "/dashboard").status_code == 200


def test_logout_from_own_origin_works_and_from_elsewhere_without_cookie_does_not():
    """A cross-site POST carries no Lax cookie, yet its response could still delete it."""
    r = client.post("/logout", headers={"Origin": "https://evil.example"}, follow_redirects=False)
    assert r.status_code == 403 and "set-cookie" not in r.headers
    r = client.post("/logout", headers={"Origin": OWN}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


@pytest.mark.parametrize("path", ["/logout", "/dashboard/keys/1/disable"])
@pytest.mark.parametrize("headers", [
    {"X-Admin-Key": "k\u00e9y", "Origin": "https://evil.example"},
    {"Origin": "https://\u00e9vil.example"},
    {"Referer": "https://\u00e9vil.example/x"},
    {"Cookie": f"{COOKIE_NAME}=1.9999999999.s\u00edg", "Origin": "https://evil.example"},
])
def test_non_ascii_headers_and_cookies_are_refused_never_a_500(path, headers):
    ds.seed(ds.key(1, "gemini", "k"))
    raw = {k: v.encode("latin-1") for k, v in headers.items()}
    r = TestClient(app, raise_server_exceptions=False).post(path, headers=raw, follow_redirects=False)
    assert r.status_code in (401, 403)
    assert _key_active()


@pytest.mark.parametrize("path", ["/dashboard", "/admin/projects"])
@pytest.mark.parametrize("headers", [
    {"X-Admin-Key": "k\u00e9y"},
    {"Cookie": f"{COOKIE_NAME}=1.9999999999.s\u00edg"},
])
def test_non_ascii_credentials_on_reads_are_never_a_500(path, headers):
    raw = {k: v.encode("latin-1") for k, v in headers.items()}
    r = TestClient(app, raise_server_exceptions=False).get(path, headers=raw, follow_redirects=False)
    assert r.status_code < 500

