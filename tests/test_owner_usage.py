"""Owner reporting is independent of the project key and never returns job payloads."""
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AgentRunRow, DeepJobRow, UsageLogRow
from aibroker.main import app
from tests import dash_seed
from tests.test_routes_proxy import _make_project

_PATH = "/dashboard/usage"
_WINDOW = {"from": "2026-11-01", "to": "2026-11-03"}
_CONSOLE = "https://my.zapleo.com"


def _client(**kwargs):
    return httpx.AsyncClient(base_url="https://test", transport=httpx.ASGITransport(app=app), **kwargs)


def _call(pid, rid, day, cost=0.0, status="ok"):
    return UsageLogRow(project_id=pid, provider="vendor", capability="image", model="private-model",
                       workflow="private-flow", cost_usd=cost, status=status, tokens_in=10,
                       tokens_out=2, cache_read_tokens=4, request_id=rid, created_at=day)


def _job(pid, job_id, day, capability, status):
    return DeepJobRow(id=job_id, project_id=pid, capability=capability, status=status,
                      request={"prompt": "private-body"}, created_at=day, result_text="private-result")


async def test_report_requires_owner_and_never_widens_a_project_key():
    key, _ = await _make_project(["llm:chat"])
    async with _client() as client:
        assert (await client.get(_PATH)).status_code == 401
        for headers in ({"X-Project-Key": key}, {"Origin": _CONSOLE}):
            assert (await client.get(_PATH, headers=headers)).status_code == 401
        client.cookies.update(dash_seed.cookies())
        for origin in ("https://my.zapleo.com.evil.invalid", "null", "http://my.zapleo.com"):
            denied = await client.get(_PATH, headers={"Origin": origin})
            assert denied.status_code == 403 and "access-control-allow-origin" not in denied.headers
        result = await client.get(_PATH, headers={"Origin": _CONSOLE})
        assert result.status_code == 200
        assert result.headers["access-control-allow-origin"] == _CONSOLE
        assert result.headers["access-control-allow-credentials"] == "true"
        assert "no-store" in result.headers["cache-control"] and "Origin" in result.headers["vary"]
        body = result.json()
        today = datetime.now(UTC).date()
        assert body["from"] == today.replace(day=1).isoformat()
        assert body["to"] == (today + timedelta(days=1)).isoformat()
        assert body["total"]["requests"] == 0 and body["by_project"] == []
        assert body["coverage"]["api"] == {"first": None, "last": None}
        assert body["subscription_cost_usd"] is None
        assert (await client.post(_PATH)).status_code == 405
        assert (await client.get("/v1/usage")).status_code in (401, 403)
        for end in ("2026-11-01", "2028-01-01", "invalid"):
            assert (await client.get(_PATH, params={**_WINDOW, "to": end})).status_code == 422


async def test_combined_requests_keep_attempt_dates_and_count_a_fallback_once():
    key, pid = await _make_project(["llm:chat"])
    _, other = await _make_project(["llm:chat"])
    start = datetime(2026, 11, 1)
    later = start + timedelta(days=1)
    async with get_session() as s:
        s.add_all([
            _call(pid, "job-1", start, 0.1, "error"), _call(pid, "job-1", later, 0.2),
            _call(pid, "job-2", start, 0, "rate_limit"),
            _call(pid, "shared-id", later, 1), _call(other, "shared-id", later, 3),
            _call(None, None, later, 0.3), _call(None, None, later, 0.4),
            _call(other, "old", start - timedelta(seconds=1), 9),
            _call(other, "outside", later + timedelta(days=1), 11),
            _job(pid, 1, start, "image", "done"), _job(pid, 2, start, "agent:codex", "done"),
            _job(other, 3, later, "agent:claude", "error"), _job(other, 4, later, "image", "pending"),
            _job(other, 5, later + timedelta(days=1), "agent:codex", "done"),
        ])
        await s.flush()
        # A failed subscription followed by a successful API job is not a subscription success.
        s.add(AgentRunRow(run_id=1, project_id=pid, capability="agent:codex", outcome="timed_out",
                          task_id="private-task", account_id="private-account"))
    async with _client(headers={"X-Admin-Key": get_settings().ADMIN_KEY}) as client:
        response = await client.get(_PATH, params=_WINDOW)
        project = (await client.get("/v1/usage", params=_WINDOW, headers={"X-Project-Key": key})).json()
    assert response.status_code == 200 and "access-control-allow-origin" not in response.headers
    data = response.json()
    assert data["scope"] == "owner" and data["currency"] == "USD"
    assert data["total"] == {"requests": 8, "calls": 7, "cost_usd": 5, "jobs": 4, "jobs_done": 2,
                             "subscription_runs": 3, "subscription_done": 1, "tokens_in": 70,
                             "tokens_out": 14, "cache_read_tokens": 28, "cache_hit_ratio": 0.4}
    for group in ("by_project", "by_capability", "by_day"):
        for field, value in data["total"].items():
            if field != "cache_hit_ratio":
                assert sum(r[field] for r in data[group]) == pytest.approx(value)
    assert [d["cost_usd"] for d in data["by_day"]] == [0.1, 4.9]
    assert [d["requests"] for d in data["by_day"]] == [2, 6]
    assert {p["project"] for p in data["by_project"]} == {
        f"proxy_test_{pid}", f"proxy_test_{other}", "(unattributed)"}
    assert data["coverage"]["api"]["first"] == "2026-10-31T23:59:59Z"
    assert data["coverage"]["subscriptions"]["first"] == "2026-11-01T00:00:00Z"
    assert "private-" not in response.text and "job-1" not in response.text and key not in response.text
    assert project["total"]["cost_usd"] == 1.3 and "by_project" not in project
