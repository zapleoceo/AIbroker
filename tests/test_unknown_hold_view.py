"""Read-only hold overview and reconciliation guidance on an isolated database."""
from __future__ import annotations

import httpx

from aibroker.main import app
from tests import dash_seed as ds


async def test_empty_list_and_unauthenticated_redirect():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test") as client:
        login = await client.get("/dashboard/holds")
        assert login.status_code == 303 and login.headers["location"] == "/login"
        client.cookies.update(ds.cookies())
        response = await client.get("/dashboard/holds")
        assert "No unknown holds" in response.text
        assert "no-store" in response.headers["cache-control"]
        assert "/dashboard/holds/" not in response.text
