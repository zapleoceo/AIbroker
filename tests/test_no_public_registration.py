"""Public self-registration is gone: no routes, no advertising, stale env vars are harmless."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from aibroker.config import Settings
from aibroker.db import get_session
from aibroker.db.models import ProjectRow
from aibroker.main import app

client = TestClient(app)


@pytest.mark.parametrize("method,path", [
    ("POST", "/v1/signup"),
    ("GET", "/v1/signup/challenge"),
    ("POST", "/v1/signup/verify"),
    ("GET", "/signup"),
])
async def test_registration_routes_are_gone(method, path):
    r = client.request(method, path, json={"name": "intruder"} if method == "POST" else None)
    assert r.status_code == 404
    async with get_session() as s:
        assert (await s.execute(select(ProjectRow))).first() is None


def test_nothing_public_advertises_registration():
    spec = client.get("/openapi.json").json()
    assert not [p for p in spec["paths"] if "signup" in p]
    for url in ("/", "/llms.txt", "/openapi.json"):
        text = client.get(url).text.lower()
        for word in ("signup", "sign-up", "регистрац"):
            assert word not in text, (url, word)


def test_settings_ignore_leftover_signup_variables(monkeypatch, tmp_path):
    """A server .env (or process env) may still carry SIGNUP_*: start-up must not fail."""
    env = tmp_path / ".env"
    env.write_text("SIGNUP_ENABLED=true\nSIGNUP_PER_DAY=50\nSIGNUP_POW_BITS=not-a-number\n",
                   encoding="utf-8")
    monkeypatch.setenv("SIGNUP_REQUEST_CAP", "100")
    s = Settings(_env_file=env)
    assert not [n for n in type(s).model_fields if n.startswith("SIGNUP")]
    assert not hasattr(s, "SIGNUP_ENABLED")
