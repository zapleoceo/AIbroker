"""The production switch only retires the browser UI, including HTMX drawers."""
from __future__ import annotations

import pytest
from fastapi import Response
from fastapi.testclient import TestClient

from aibroker.config import get_settings
from aibroker.main import app
from aibroker.routes.dashboard_pages import ONCE_COOKIE, set_once
from tests import dash_seed as ds


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(get_settings(), "CONSOLE_ONLY_HTML", True)
    monkeypatch.setattr(get_settings(), "CONSOLE_MANAGEMENT_KEY_SHA256", "a" * 64)
    monkeypatch.setattr(get_settings(), "CONSOLE_MANAGEMENT_SCOPES", "projects:read")
    return TestClient(app, follow_redirects=False, base_url="https://testserver")


@pytest.mark.parametrize(("page", "section"), [
    ("", "usage"), ("/holds", "usage"), ("/audit", "usage"),
    ("/projects", "broker-admin"), ("/projects/new", "broker-admin"),
    ("/projects/1", "broker-admin"), ("/settings", "broker-admin"),
    ("/requests", "jobs"), ("/requests/queue", "jobs"), ("/requests/example", "jobs"),
    ("/models", "models"), ("/keys", "pool"), ("/jobs", "jobs"),
    ("/keys/new", "pool"), ("/keys/1/edit", "pool"), ("/providers", "pool"),
    ("/subscriptions", "pool"),
])
def test_only_known_destinations(client, page, section):
    path = "/dashboard" + page + "?next=https://example.org&flash=private"
    for response in (client.get(path), ds.get(client, path, headers={"HX-Request": "true"})):
        assert response.status_code == 303
        assert response.headers["location"] == f"https://my.zapleo.com/#{section}"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert "no-store" in response.headers["cache-control"]
        assert not response.content and "set-cookie" not in response.headers


def test_unchanged_clients_and_session(client):
    assert client.get("/").status_code == 200
    assert client.get("/dashboard/static/css/public.css").status_code == 200
    assert client.get("/dashboard/usage").status_code == 401
    assert client.get("/management/projects").status_code == 401
    assert client.get("/dashboard/requests.csv").headers["location"] == "/login"
    assert client.post("/logout", headers={"Origin": "https://example.org"}).status_code == 403
    assert 'action="/logout"' not in client.get("/login").text
    assert 'action="/logout"' in ds.get(client, "/login").text
    assert ds.get(client, "/dashboard/requests.csv").headers["content-type"].startswith("text/csv")
    report = ds.get(client, "/dashboard/usage", headers={"Origin": "https://my.zapleo.com"})
    assert report.status_code == 200 and report.json()["scope"] == "owner"
    assert report.headers["access-control-allow-origin"] == "https://my.zapleo.com"
    assert ds.get(client, "/dashboard/usage", headers={"Origin": "https://example.org"}).status_code == 403


@pytest.mark.parametrize("path", ["/dashboard/projects", "/dashboard/projects/42"])
def test_pending_receipt_needs_auth_and_never_redirects_a_key(client, path):
    resp = Response()
    set_once(resp, "synthetic-example", "Demo", 42)
    client.cookies.set(ONCE_COOKIE, resp.headers["set-cookie"].split(";", 1)[0].split("=", 1)[1].strip('"'),
                       path="/dashboard")
    assert client.get(path).headers["location"] == "/login"
    client.cookies.update(ds.cookies())
    shown = client.get(path)
    assert shown.status_code == 200 and "synthetic-example" in shown.text
    assert "no-store" in shown.headers["cache-control"]
    assert shown.headers["content-type"].startswith("text/plain")
    assert "location" not in shown.headers and "Max-Age=0" in shown.headers["set-cookie"]


def test_bad_receipt_does_not_reopen_pages(client):
    client.cookies.update(ds.cookies())
    client.cookies.set(ONCE_COOKIE, "invalid")
    assert client.get("/dashboard/projects").headers["location"] == "https://my.zapleo.com/#broker-admin"
    assert client.get("/dashboard/projects/new").status_code == 303
