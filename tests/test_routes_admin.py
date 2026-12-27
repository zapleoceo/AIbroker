"""routes/admin — X-Admin-Key gated CRUD."""
from __future__ import annotations

import asyncio
import os

import pytest
from fastapi.testclient import TestClient

from aibroker.auth import hash_project_key
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import ApiKeyRow, ProjectRow
from aibroker.main import app

client = TestClient(app)
ON_SQLITE = "sqlite" in os.environ.get("DATABASE_URL", "")
ADMIN = "admin_test_key_for_ci_only"


def _admin_headers():
    return {"X-Admin-Key": get_settings().ADMIN_KEY}


def _store(row) -> None:
    """Put a row in the test DB directly (explicit id: works on SQLite too)."""
    async def _add() -> None:
        async with get_session() as s:
            s.add(row)

    asyncio.run(_add())


# ─── Auth ───────────────────────────────────────────────────────────────────


def test_admin_routes_require_key():
    for path, _body in [
        ("/admin/projects", {}),
        ("/admin/keys", {}),
    ]:
        r = client.get(path)
        assert r.status_code == 401, f"GET {path} should require X-Admin-Key"


def test_admin_routes_reject_wrong_key():
    r = client.get("/admin/projects", headers={"X-Admin-Key": "totally wrong"})
    assert r.status_code == 401


def test_list_projects_empty():
    r = client.get("/admin/projects", headers=_admin_headers())
    assert r.status_code == 200
    assert r.json() == []


def test_list_keys_empty():
    r = client.get("/admin/keys", headers=_admin_headers())
    assert r.status_code == 200
    assert r.json() == []


# ─── Projects CRUD (needs DB writes) ────────────────────────────────────────


@pytest.mark.skipif(ON_SQLITE, reason="BIGSERIAL needs Postgres for SQLite autoincrement")
def test_create_project_returns_one_time_key():
    payload = {
        "name": "test_project",
        "owner_email": "x@y",
        "allowed_scopes": ["llm:chat", "llm:embed"],
        "daily_cost_cap_usd": 5.0,
    }
    r = client.post("/admin/projects", headers=_admin_headers(), json=payload)
    assert r.status_code == 200
    data = r.json()
    assert data["name"] == "test_project"
    assert "project_key" in data
    assert data["project_key"].startswith("aib_prj_")
    assert data["allowed_scopes"] == ["llm:chat", "llm:embed"]


def test_create_project_validates_name():
    """Lowercase + [a-z0-9_-]* only."""
    bad = {"name": "Invalid Caps", "allowed_scopes": ["llm:chat"]}
    r = client.post("/admin/projects", headers=_admin_headers(), json=bad)
    assert r.status_code == 422   # Pydantic validation


def test_create_project_rejects_too_short_name():
    bad = {"name": "x", "allowed_scopes": ["llm:chat"]}
    r = client.post("/admin/projects", headers=_admin_headers(), json=bad)
    assert r.status_code == 422


# ─── Keys CRUD ──────────────────────────────────────────────────────────────


@pytest.mark.skipif(ON_SQLITE, reason="BIGSERIAL needs Postgres")
def test_create_key_via_admin():
    payload = {
        "provider": "cerebras",
        "label": "test_key",
        "token": f"fake-test-token-{1234561}",
        "tier": "free",
        "scopes": ["llm:chat"],
    }
    r = client.post("/admin/keys", headers=_admin_headers(), json=payload)
    assert r.status_code == 200
    data = r.json()
    assert data["provider"] == "cerebras"
    assert data["tier"] == "free"
    assert data["is_active"] is True


@pytest.mark.skipif(ON_SQLITE, reason="BIGSERIAL needs Postgres")
def test_create_key_with_reserve_lane():
    """A reserved edit-lane key round-trips is_reserve + multi-scope via admin API."""
    payload = {
        "provider": "gemini", "label": "coach_reserve",
        "token": f"fake-test-token-{1234562}",
        "tier": "free", "scopes": ["llm:edit"], "is_reserve": True,
    }
    r = client.post("/admin/keys", headers=_admin_headers(), json=payload)
    assert r.status_code == 200
    data = r.json()
    assert data["is_reserve"] is True
    assert data["scopes"] == ["llm:edit"]


@pytest.mark.skipif(ON_SQLITE, reason="BIGSERIAL needs Postgres")
def test_create_key_defaults_is_reserve_false():
    payload = {"provider": "cerebras", "label": "plain", "token": f"fake-test-token-{1234563}"}
    r = client.post("/admin/keys", headers=_admin_headers(), json=payload)
    assert r.json()["is_reserve"] is False


def test_create_key_validates_tier():
    bad = {
        "provider": "x", "label": "y",
        "token": "long-enough-token-here",
        "tier": "lifetime",   # not in {free, paid, trial}
    }
    r = client.post("/admin/keys", headers=_admin_headers(), json=bad)
    assert r.status_code == 422


def test_create_key_token_min_length():
    bad = {"provider": "x", "label": "y", "token": "tiny"}
    r = client.post("/admin/keys", headers=_admin_headers(), json=bad)
    assert r.status_code == 422


def test_disable_nonexistent_key_404():
    r = client.post("/admin/keys/99999/disable", headers=_admin_headers())
    assert r.status_code == 404


def test_delete_nonexistent_key_404():
    r = client.delete("/admin/keys/99999", headers=_admin_headers())
    assert r.status_code == 404


def test_create_key_rejects_unknown_provider():
    """S16: any 2-50 char string used to become a provider name (then rendered
    into the dashboard). Validated against DEFAULT_MODEL, before any DB work."""
    bad = {"provider": '"><script>x</script>', "label": "y",
           "token": "long-enough-token-here"}
    r = client.post("/admin/keys", headers=_admin_headers(), json=bad)
    assert r.status_code == 400
    assert "unknown provider" in r.json()["detail"]
    assert "cerebras" in r.json()["detail"]


# ─── Non-ASCII admin key ────────────────────────────────────────────────────


def test_admin_route_non_ascii_key_is_401_not_500():
    r = client.get("/admin/projects", headers={"X-Admin-Key": "ключ".encode()})
    assert r.status_code == 401


# ─── Scope and cost-cap validation (same rules as the dashboard) ────────────

# Raw JSON literals: NaN / Infinity are not standard JSON, but the server's
# parser accepts them, so the client can send them.
BAD_CAPS = ["NaN", "Infinity", "-Infinity", "1e400", '"nan"', '"inf"', "-0.01", "-1"]
CAP_FIELDS = ["daily_cost_cap_usd", "monthly_cost_cap_usd"]


def _post_raw(path: str, body: str):
    return client.post(path, headers={**_admin_headers(), "Content-Type": "application/json"},
                       content=body)


@pytest.mark.parametrize("field", CAP_FIELDS)
@pytest.mark.parametrize("value", BAD_CAPS)
def test_create_project_rejects_bad_cost_cap(field, value):
    r = _post_raw("/admin/projects", f'{{"name": "capped", "{field}": {value}}}')
    assert r.status_code == 422
    assert field in r.json()["detail"]
    assert client.get("/admin/projects", headers=_admin_headers()).json() == []


@pytest.mark.parametrize("field", CAP_FIELDS)
@pytest.mark.parametrize("value", BAD_CAPS)
def test_create_key_rejects_bad_cost_cap(field, value):
    sample = f"fake-test-token-{1234564}"
    r = _post_raw("/admin/keys",
                  '{"provider": "cerebras", "label": "capped", '
                  f'"token": "{sample}", "{field}": {value}}}')
    assert r.status_code == 422
    assert field in r.json()["detail"]
    assert client.get("/admin/keys", headers=_admin_headers()).json() == []


@pytest.mark.parametrize("scope", ["llm:nope", "admin:read", "", " llm:chat"])
def test_create_project_rejects_unknown_scope(scope):
    r = client.post("/admin/projects", headers=_admin_headers(),
                    json={"name": "scoped", "allowed_scopes": ["llm:chat", scope]})
    assert r.status_code == 422
    assert "scope" in r.json()["detail"]
    assert client.get("/admin/projects", headers=_admin_headers()).json() == []


@pytest.mark.parametrize("scope", ["llm:nope", "llm:agent", "llm:video:heygen"])
def test_create_key_rejects_unknown_scope(scope):
    """The project-only scopes are unknown to a provider key, as in the dashboard."""
    r = client.post("/admin/keys", headers=_admin_headers(), json={
        "provider": "cerebras", "label": "scoped", "token": f"fake-test-token-{1234565}",
        "scopes": [scope]})
    assert r.status_code == 422
    assert "scope" in r.json()["detail"]
    assert client.get("/admin/keys", headers=_admin_headers()).json() == []


def test_rejected_upsert_leaves_stored_key_untouched():
    _store(ApiKeyRow(id=1, provider="cerebras", label="kept", tier="free",
                     scopes=["llm:chat"], token_encrypted="x", daily_cost_cap_usd=3.0))
    r = client.post("/admin/keys", headers=_admin_headers(), json={
        "provider": "cerebras", "label": "kept", "token": f"fake-test-token-{1234566}",
        "scopes": ["llm:nope"]})
    assert r.status_code == 422
    stored = client.get("/admin/keys", headers=_admin_headers()).json()[0]
    assert stored["scopes"] == ["llm:chat"]
    assert stored["daily_cost_cap_usd"] == 3.0


def test_upsert_accepts_zero_cap_and_known_scopes(monkeypatch):
    async def _no_probe(*_a):
        return None

    monkeypatch.setattr("aibroker.providers.auto_discover.discover_and_store", _no_probe)
    _store(ApiKeyRow(id=1, provider="gemini", label="ok", tier="paid",
                     scopes=["llm:chat"], token_encrypted="x"))
    r = client.post("/admin/keys", headers=_admin_headers(), json={
        "provider": "gemini", "label": "ok", "token": f"fake-test-token-{1234567}",
        "scopes": ["llm:speech", "llm:video"],
        "daily_cost_cap_usd": 0, "monthly_cost_cap_usd": 12.5})
    assert r.status_code == 200
    assert r.json()["scopes"] == ["llm:speech", "llm:video"]
    assert r.json()["daily_cost_cap_usd"] == 0


def test_stored_project_with_unknown_scope_still_listed_and_authenticates():
    """Validation applies to new writes only; old rows keep working."""
    plain = "aib_prj_legacy_test_key"
    _store(ProjectRow(id=1, name="legacy", project_key_hash=hash_project_key(plain),
                      project_key_prefix=plain[:12], allowed_scopes=["admin:read"],
                      is_active=True, notes=""))
    listed = client.get("/admin/projects", headers=_admin_headers())
    assert listed.status_code == 200
    assert listed.json()[0]["allowed_scopes"] == ["admin:read"]
    assert client.get("/v1/usage", headers={"X-Project-Key": plain}).status_code == 200


@pytest.mark.skipif(ON_SQLITE, reason="BIGSERIAL needs Postgres")
def test_create_project_accepts_project_only_scopes_and_zero_cap():
    r = client.post("/admin/projects", headers=_admin_headers(), json={
        "name": "agentic", "allowed_scopes": ["llm:agent", "llm:video:heygen"],
        "daily_cost_cap_usd": 0})
    assert r.status_code == 200
    assert r.json()["daily_cost_cap_usd"] == 0
