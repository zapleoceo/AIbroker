"""Console observability over isolated test DB rows."""
from __future__ import annotations

import csv
import hashlib
import io
from datetime import datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.vivix_models import VivixJobRow
from aibroker.main import app
from aibroker.routes.dashboard_queries import AUDIT_PAGE_SIZE
from aibroker.routes.dashboard_requests import REQUEST_PAGE_SIZE
from tests import dash_seed as ds

_PRIVATE = "PRIVATE_TEST_PAYLOAD"
_KEY = "1" * 64


@pytest.fixture
async def observation(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_KEY_SHA256", hashlib.sha256(_KEY.encode()).hexdigest())
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_SCOPES", "observability:read")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test",
                                 headers={"X-Console-Key": _KEY}) as client:
        yield client


async def test_observability_requires_its_own_server_scope(observation, monkeypatch):
    settings = get_settings()
    paths = ("overview", "requests", "requests/123", "requests.csv", "requests/queue", "audit", "holds", "settings")
    observation.headers.pop("X-Console-Key")
    for path in paths:
        assert (await observation.get(f"/management/{path}")).status_code == 401
        assert (await observation.get(f"/management/{path}", headers={"X-Admin-Key": settings.ADMIN_KEY},
                                      cookies=ds.cookies())).status_code == 401
    observation.headers["X-Console-Key"] = _KEY
    assert (await observation.get("/management/projects")).status_code == 403
    assert (await observation.get("/management/queues")).status_code == 403
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_SCOPES", "projects:read,queues:read")
    for path in paths:
        assert (await observation.get(f"/management/{path}")).status_code == 403
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_KEY_SHA256", "")
    assert (await observation.get("/management/requests")).status_code == 503


async def test_requests_detail_csv_and_queue_share_live_db_values(observation):
    async with get_session() as db:
        db.add_all([ds.project(1, "=SUM(1)"), ds.key(1, label="source", token_encrypted=_PRIVATE)])
        await db.flush()
        db.add_all([
            ds.job(10, status="error", minutes_ago=40, started_at=ds.now() - timedelta(minutes=39),
                   completed_at=ds.now(), labels={"run_id": "batch-1"},
                   request={"messages": [{"role": "user", "content": _PRIVATE}]},
                   result_meta={"key_tier": "paid", "raw": _PRIVATE, "route": {
                       "queue": "chat-fast", "version": 0, "chosen": None,
                       "steps": [{"provider": "groq", "model": "model-a", "outcome": "timeout", "ms": 2000,
                                  "key_label": _PRIVATE, "upstream_error": _PRIVATE}],
                       "plan": {"deadline_ms": 10000, "steps": [{"provider": "groq", "model": "model-a",
                                                                 "timeout_ms": 2000, "tier": "free", "raw": _PRIVATE}]},
                       "skipped_steps": [{"provider": "opencode-sub", "model": "opencode-sub/model-b",
                                          "reason": "dispatcher_quick", "timeout_ms": 300000, "raw": _PRIVATE},
                                         {"reason": _PRIVATE}],
                   }}, result_text=_PRIVATE, error_message=_PRIVATE),
            ds.job(11, minutes_ago=50, request={"text": _PRIVATE}),
            ds.usage(101, provider="groq", api_key_id=None, request_id="job-10", status="error", cost=0.1,
                     error_kind="TimeoutError", http_status=429),
            ds.usage(102, request_id="job-10", status="error", cost=0.2, cache_read=10, error_kind=f"response {_PRIVATE}"),
            ds.usage(103, request_id=None),
        ])

    filters = {"range": "all", "type": "job", "provider": "groq", "label": "run_id:batch-1"}
    response = await observation.get("/management/requests", params=filters)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert _PRIVATE not in response.text
    result = response.json()
    assert result["next_page"] is None and len(result["items"]) == 1
    summary = result["items"][0]
    assert (summary["ref"], summary["kind"], summary["state"]) == ("job-10", "job", "failed")
    assert (summary["tries"], summary["cost_usd"], summary["cache_read_tokens"]) == (2, pytest.approx(0.3), 10)
    assert summary["created_at"].endswith("Z")

    reply = await observation.get("/management/requests/job-10")
    assert reply.status_code == 200 and _PRIVATE not in reply.text
    detail = reply.json()
    assert detail["summary"] == summary and detail["job"]["key_tier"] == "paid"
    assert detail["job"]["route"] == {
        "queue": "chat-fast", "version": 0, "chosen": None,
        "steps": [{"provider": "groq", "model": "model-a", "outcome": "timeout", "ms": 2000}],
        "plan": {"deadline_ms": 10000, "steps": [{"provider": "groq", "model": "model-a", "timeout_ms": 2000,
                                                  "tier": "free", "follow_latest": False}]},
        "skipped_steps": [{"provider": "opencode-sub", "model": "opencode-sub/model-b",
                           "reason": "dispatcher_quick", "timeout_ms": 300000}],
    }
    assert (await observation.get("/management/requests/job-11")).json()["job"]["route"] is None
    assert [a["error_kind"] for a in detail["attempts"]] == ["TimeoutError", "provider_error"]
    assert detail["attempts"][0]["http_status"] == 429
    assert detail["attempts"][1]["key_label"] == "source"
    assert (await observation.get("/management/requests/103")).json()["summary"]["request_id"] == "u-103"
    assert (await observation.get("/management/requests/job-99")).status_code == 404
    assert (await observation.get("/management/requests/job-9223372036854775808")).status_code == 422

    export = await observation.get("/management/requests.csv", params=filters)
    assert export.headers["cache-control"] == "no-store" and export.headers["content-type"].startswith("text/csv")
    assert _PRIVATE not in export.text
    (export_row,) = csv.DictReader(io.StringIO(export.text))
    assert set(export_row) == set(summary)
    assert (export_row["ref"], export_row["project"]) == (summary["ref"], "'=SUM(1)")

    queue = (await observation.get("/management/requests/queue")).json()
    assert queue["by_status"] == {"error": 1, "pending": 1}
    assert queue["stuck_pending"] and queue["failed_24h"] == 1
    assert queue["oldest_pending"].endswith("Z") and queue["oldest_running"] is None


async def test_live_video_detail_returns_only_safe_completion_fields(observation):
    media = {"end_reason": "caller_error", "audio_bytes_in": 80, "audio_bytes_out": 0,
             "video_frames_in": 1, "usage_finalized": False, "failed_command": "audio",
             "video_frames_rejected": 1, "video_stop_timeouts": 1, "last_camera_issue": "video_stop_timeout"}
    async with get_session() as db:
        db.add(ds.project(1))
        await db.flush()
        db.add_all([
            ds.usage(210, provider="openai", model="openai/gpt-live-1.2", capability="live", api_key_id=None),
            ds.usage(211, provider="openai", model="openai/gpt-live-1.2", capability="live", api_key_id=None),
            ds.audit_row(1, action="live_video_ended", target="usage:210",
                         metadata={**media, "upstream_error": _PRIVATE}),
            ds.audit_row(2, action="another_action", target="usage:211", metadata=media),
        ])
    result = await observation.get("/management/requests/210")
    assert result.status_code == 200 and _PRIVATE not in result.text
    assert result.json()["live_media"] == media
    assert "live_media" not in (await observation.get("/management/requests/211")).json()


async def test_request_filters_and_pagination(observation):
    async with get_session() as db:
        db.add_all([ds.project(), ds.key()])
        await db.flush()
        db.add_all([ds.usage(n, request_id=f"req-{n}", at=datetime(2026, 12, 19, 20, 0))
                    for n in range(1, REQUEST_PAGE_SIZE + 2)])

    params = {"from": "2026-12-20", "to": "2026-12-20", "tz": "Asia/Ho_Chi_Minh"}
    first = (await observation.get("/management/requests", params=params)).json()
    assert len(first["items"]) == REQUEST_PAGE_SIZE and first["next_page"] == 1
    second = (await observation.get("/management/requests", params={**params, "page": first["next_page"]})).json()
    assert len(second["items"]) == 1 and second["next_page"] is None
    assert second["items"][0]["ref"] not in {row["ref"] for row in first["items"]}
    assert (await observation.get("/management/requests", params={**params, "tz": "UTC"})).json()["items"] == []
    for bad in ({"from": "invalid"}, {"to": "9999-12-31"}, {"q": "9223372036854775808"},
                {"project": "9223372036854775808"}):
        assert (await observation.get("/management/requests", params=bad)).status_code == 422


async def test_request_detail_resolves_an_opaque_numeric_request_id(observation):
    async with get_session() as db:
        db.add_all([ds.project(), ds.key()])
        await db.flush()
        db.add_all([
            ds.usage(501, request_id="123456789", status="error"),
            ds.usage(502, request_id="123456789"),
            ds.job(123456789),
        ])

    reply = await observation.get("/management/requests/501")
    assert reply.status_code == 200
    detail = reply.json()
    assert detail["summary"]["request_id"] == "123456789" and detail["summary"]["ref"] == "501"
    assert [attempt["id"] for attempt in detail["attempts"]] == [501, 502]
    assert detail["job"] is None


async def test_request_table_filters_sort_the_visible_values_and_include_live_jobs(observation):
    at = ds.now() - timedelta(minutes=3)
    async with get_session() as db:
        db.add_all([ds.project(1, "Beta"), ds.project(2, "Alpha_%"), ds.key()])
        await db.flush()
        db.add_all([
            ds.usage(1, request_id="Req-Z", provider="groq", model="requested-z",
                     model_served="Actual-A", tokens_in=30, tokens_out=20,
                     cost=0.5, latency_ms=300, at=at),
            ds.usage(2, request_id="req-a", provider="gemini", model="fallback",
                     project_id=2, latency_ms=100, tokens_in=2, tokens_out=3, cost=0.25,
                     status="error", at=at - timedelta(minutes=1)),
            ds.job(10, project_id=2, minutes_ago=2),
            ds.job(11, "running", project_id=1, minutes_ago=1, capability="agent:codex"),
        ])

    expected = {
        "time": ["req-a", "Req-Z", "job-10", "job-11"],
        "id": ["job-10", "job-11", "req-a", "Req-Z"],
        "project": ["job-10", "req-a", "job-11", "Req-Z"],
        "type": ["job-11", "Req-Z", "req-a", "job-10"],
        "status": ["req-a", "Req-Z", "job-10", "job-11"],
        "provider": ["job-11", "req-a", "Req-Z", "job-10"],
        "model": ["Req-Z", "req-a", "job-11", "job-10"],
        "latency": ["job-11", "job-10", "req-a", "Req-Z"],
        "tokens": ["job-11", "job-10", "req-a", "Req-Z"],
        "cost": ["job-11", "job-10", "req-a", "Req-Z"],
    }
    table = "/management/requests"
    for key, order in expected.items():
        response = await observation.get(table, params={"range": "all", "sort": key, "dir": "asc"})
        assert response.status_code == 200, response.text
        assert [row["request_id"] for row in response.json()["items"]] == order
    descending = await observation.get(table, params={"range": "all", "sort": "model"})
    assert [row["request_id"] for row in descending.json()["items"]] == ["req-a", "Req-Z", "job-11", "job-10"]
    displayed_kind = await observation.get(table, params={"range": "all", "request_kind": "job"})
    assert [row["request_id"] for row in displayed_kind.json()["items"]] == ["job-10"]
    legacy_jobs = await observation.get(table, params={"range": "all", "type": "job"})
    assert [row["request_id"] for row in legacy_jobs.json()["items"]] == ["job-11", "job-10"]

    filters = {
        "range": "all", "project_name": "ALPHa_%", "provider_name": "GEM",
        "model_name": "BACK", "latency_min": 100, "latency_max": 100,
        "tokens_min": 5, "tokens_max": 5, "cost_min": 0.25, "cost_max": 0.25,
    }
    response = await observation.get(table, params=filters)
    (matching,) = response.json()["items"]
    assert matching["request_id"] == "req-a"
    # Match the served model on the main table while retaining the old attempt filter.
    for filter_name, value in (("request_id", "REQ-z"), ("model_name", "actual-a"), ("model", "requested-z")):
        response = await observation.get(table, params={"range": "all", filter_name: value})
        assert [row["request_id"] for row in response.json()["items"]] == ["Req-Z"]
    for literal in ("beta%", "alpha!"):
        response = await observation.get(table, params={"range": "all", "project_name": literal})
        assert response.json()["items"] == []
    exported = await observation.get(table + ".csv", params=filters)
    assert [row["request_id"] for row in csv.DictReader(io.StringIO(exported.text))] == ["req-a"]
    for bad in ({"latency_min": -1}, {"tokens_max": "1.2"}, {"cost_min": "NaN"},
                {"cost_max": "1e999"}, {"tokens_min": 3, "tokens_max": 2},
                {"latency_max": "9223372036854775808"}):
        assert (await observation.get(table, params=bad)).status_code == 422


async def test_display_column_sort_runs_before_pagination(observation):
    async with get_session() as db:
        db.add_all([ds.project(1, "Beta"), ds.project(2, "Alpha"), ds.key()])
        await db.flush()
        at = ds.now()
        db.add_all([ds.usage(n, request_id=f"req-{n:03}", at=at) for n in range(1, REQUEST_PAGE_SIZE + 1)])
        db.add(ds.usage(901, request_id="req-oldest", project_id=2, at=at - timedelta(days=2)))
    params = {"range": "all", "sort": "project", "dir": "asc"}
    first = (await observation.get("/management/requests", params=params)).json()
    second = (await observation.get("/management/requests", params={**params, "page": first["next_page"]})).json()
    assert len(first["items"]) == REQUEST_PAGE_SIZE and first["items"][0]["request_id"] == "req-oldest"
    assert [row["request_id"] for row in second["items"]] == ["req-001"]


async def test_audit_holds_and_settings_have_explicit_safe_projections(observation):
    async with get_session() as db:
        db.add_all([ds.project(), ds.key()])
        await db.flush()
        key_echo = "sk-" + "consoleDashboard" + str(123456)
        db.add_all([ds.audit_row(n, action="key.edit", target=f"gemini/{key_echo}",
                                 metadata={"private": _PRIVATE}) for n in range(1, AUDIT_PAGE_SIZE + 2)])
        db.add(ds.audit_row(AUDIT_PAGE_SIZE + 5, actor="other"))
        db.add(VivixJobRow(id="42", project_id="1", account_id="test", api_key_id=1, version=1,
                           reserved_usd=Decimal("1.2345"), settled_usd=Decimal("0"),
                           body={"state": "unknown", "task_id": _PRIVATE, "model": "vivix/video"}))

    params = {"action": "key.", "actor": "dashboard"}
    response = await observation.get("/management/audit", params=params)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    first = response.json()
    assert len(first["items"]) == AUDIT_PAGE_SIZE and first["next_before"] == 2
    assert set(first["items"][0]) == {"id", "actor", "action", "target", "created_at"}
    assert key_echo not in response.text and "sk-consoleDashboard" not in response.text and _PRIVATE not in response.text
    second = (await observation.get("/management/audit", params={**params, "before": first["next_before"]})).json()
    assert [row["id"] for row in second["items"]] == [1] and second["next_before"] is None

    response = await observation.get("/management/holds", params={"project": 1, "kind": "vivix", "aged": True})
    assert response.status_code == 200 and _PRIVATE not in response.text
    page = response.json()
    (hold,) = page["items"]
    assert hold["ref"] == "vivix-42" and hold["undetermined"] and hold["aged"]
    assert "provider_ref" not in hold and Decimal(hold["amount"]) == Decimal(page["total_amount"]) == Decimal("1.2345")
    assert (await observation.get("/management/holds", params={"project": 2})).json()["items"] == []

    settings = (await observation.get("/management/settings", params={"tz": "Asia/Ho_Chi_Minh"})).json()
    assert settings["time_zone"] == "Asia/Ho_Chi_Minh"
    assert set(settings) == {"version", "global_daily_cap_usd", "usage_retention_days",
                             "public_host", "time_zone", "scopes"}



async def test_overview_counts_final_requests_and_attempts_separately(observation, monkeypatch):
    assert (await observation.get("/management/overview")).status_code == 403
    monkeypatch.setattr(get_settings(), "CONSOLE_MANAGEMENT_SCOPES", "usage:read,observability:read")
    assert (await observation.get("/management/overview?period=all")).status_code == 422
    async with get_session() as db:
        db.add_all([ds.project(1, "Sample"), ds.key(1, label=_PRIVATE, token_encrypted=_PRIVATE)])
        await db.flush()
        db.add_all([ds.job(20, status="error", request={"text": _PRIVATE}), ds.job(21),
                    ds.usage(1, request_id="retry", status="error", latency_ms=5000),
                    ds.usage(2, request_id="retry", cost=0.15, latency_ms=30),
                    ds.usage(3, request_id=None, status="error", latency_ms=50),
                    ds.usage(4, minutes_ago=1500)])
    response = await observation.get("/management/overview")
    assert response.status_code == 200 and _PRIVATE not in response.text
    data = response.json()
    assert data["attempts"]["calls"] == 3 and data["attempts"]["err_n"] == 2
    assert data["previous_attempts"]["calls"] == 1 and data["attempts"]["p95_ms"] == 30
    assert sum(p["requests"] for p in data["series"]) == 4
    assert sum(p["errors"] for p in data["series"]) == 2
    assert sum(p["succeeded"] for p in data["series"]) == 1
    assert data["providers"][0]["alive"] == 1 and data["queue"]["by_status"]["pending"] == 1
    assert data["projects"][0]["calls"] == 3
    assert data["models"]["buckets"] == [p["ts"] for p in data["series"]]
    for period in ("7d", "30d"):
        daily = (await observation.get(f"/management/overview?period={period}")).json()
        assert daily["bucket"] == "day" and daily["attempts"]["calls"] == 4

async def test_activity_keeps_all_chains_and_attempt_errors(observation, monkeypatch):
    monkeypatch.setattr(get_settings(), "CONSOLE_MANAGEMENT_SCOPES", "usage:read,observability:read")
    async with get_session() as db:
        db.add_all([ds.project(1, "Sample"), ds.key(1)])
        await db.flush()
        db.add_all([
            ds.job(1, status="done", request={"queue": "agent.office.pm", "text": _PRIVATE}),
            ds.job(2, status="error", request={"queue": "agent.office.pm"}),
            ds.job(3, request={"queue": "agent.office.qa"}),
            ds.job(4, status="error", capability="video", request={"video_route": {"queue": "video-test"}}),
            ds.usage(1, request_id="job-1", status="error", model="retry"),
            ds.usage(2, request_id="job-1", model="winner"),
            ds.usage(3, model=None, provider="fallback", status="error", minutes_ago=1500),
            *(ds.usage(i, model=f"model-{i}", status="error") for i in range(4, 12)),
        ])
    for period in ("24h", "7d", "30d"):
        response = await observation.get(f"/management/overview?period={period}")
        assert response.status_code == 200 and _PRIVATE not in response.text
        data = response.json()
        for group, calls, errors in (("chains", "requests", "errors"), ("models", "calls", "err")):
            rows = data["activity"][group]
            for row in rows:
                assert len(row["calls"]) == len(row["errors"]) == len(data["series"])
                assert all(type(n) is int and n >= 0 for n in row["calls"] + row["errors"])
            for i, point in enumerate(data["series"]):
                assert sum(row["calls"][i] for row in rows) == point[calls]
                assert sum(row["errors"][i] for row in rows) == point[errors]
        chains = {r["name"]: r for r in data["activity"]["chains"]}
        models = {r["name"]: r for r in data["activity"]["models"]}
        assert sum(chains["agent.office.pm"]["calls"]) == 2
        assert sum(chains["agent.office.pm"]["errors"]) == 1
        assert sum(chains["agent.office.qa"]["errors"]) == 0
        assert sum(chains["video-test"]["errors"]) == 1
        assert sum(chains["chat-fast"]["errors"]) == (8 if period == "24h" else 9)
        assert sum(models["retry"]["errors"]) == 1
        assert sum(models["winner"]["errors"]) == 0
        assert len(models) == (10 if period == "24h" else 11)
        assert ("fallback" in models) == (period != "24h")
