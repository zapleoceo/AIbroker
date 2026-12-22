"""Named paid video uses the existing media worker, with a synthetic transport."""
from __future__ import annotations

import asyncio
import base64
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import func, select

from aibroker.config import get_settings
from aibroker.crypto import encrypt
from aibroker.db import get_session
from aibroker.db.budget_models import BudgetReservationRow
from aibroker.db.media_models import MediaDispatchRow
from aibroker.db.models import ApiKeyRow, DeepJobRow, ProjectRow, UsageLogRow
from aibroker.providers import gemini_video
from aibroker.services import job_queue, video_service
from aibroker.services.deep_jobs import VIDEO_ROUTE_FIELD
from tests.test_queue_admin import console as _console_fixture
from tests.test_routes_proxy import _make_project
from tests.test_video_service import MODEL, MP4

console = _console_fixture

QUEUE = "/management/queues/video.generate"
SUBMIT = "/v1/video/jobs?queue=video.generate"
CLIP = {"prompt": "Synthetic paper boat", "resolution": "360p", "confirm_paid_generation": True}


def draft(timeout_ms=420_000, **overrides):
    return {"capability": "video", "kind": "request_type", "deadline_ms": timeout_ms,
            "steps": [{"provider": "gemini", "model": MODEL, "tier": "paid", "timeout_ms": timeout_ms}],
            **overrides}


async def activate(console, version, **options):
    made = await console.post(f"{QUEUE}/versions", json=draft(**options))
    assert made.status_code == 200, made.text
    check = await console.post(f"{QUEUE}/versions/{version}/check")
    assert check.json()["ok"] is True and check.json()["live"] is False
    active = await console.post(f"{QUEUE}/versions/{version}/activate")
    assert active.json()["active_version"] == version


@pytest.fixture
async def video_project(console, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "ROUTE_QUEUES_ENABLED", True)
    monkeypatch.setattr(settings, "GLOBAL_DAILY_CAP_USD", 100)
    key, project_id = await _make_project(["llm:video"])
    return {"X-Project-Key": key, "Idempotency-Key": "synthetic-clip-1"}, project_id


@pytest.mark.parametrize("invalid", [
    {"steps": [{"provider": "vivix", "model": "vivix/synthetic", "tier": "paid"}]},
    {"steps": [{"provider": "gemini", "tier": "paid"}]},
    {"steps": [{"provider": "gemini", "model": MODEL, "tier": "free"}]},
    {"steps": [{"provider": "gemini", "model": "gemini/gemini-2.5-flash", "tier": "paid"}]},
    {"steps": draft()["steps"] * 2},
    {"budget_usd_day": 3.0},
    {"max_concurrency": 2},
    {"data_policy": "no_personal"},
    {"json_required": True},
    {"steps": [{"provider": "gemini", "model": MODEL, "tier": "paid", "timeout_ms": 420_001}]},
])
async def test_drafts_refuse_unsupported_paid_video_options(console, invalid):
    saved = await console.post(f"{QUEUE}/versions", json=draft(**invalid))
    assert saved.status_code == 422
    assert saved.json()["detail"]["problems"]
    assert (await console.get(QUEUE)).status_code == 404


async def test_named_video_requires_confirmation_and_the_video_scope(console, video_project, monkeypatch):
    await activate(console, 1)
    headers, _ = video_project
    monkeypatch.setattr(get_settings(), "CONSOLE_MANAGEMENT_SCOPES",
                        "queues:read,queues:write,providers:manage")
    inventory = await console.get("/management/providers")
    assert inventory.status_code == 200, inventory.text
    providers = inventory.json()["catalogue"]
    gemini = next(item for item in providers if item["provider"] == "gemini")
    assert gemini["models"]["video"] == MODEL and "llm:video" in gemini["scopes"]
    assert (await console.get("/v1/queues/video.generate/readiness", headers=headers)).json()["ready"]
    foreign_key, _ = await _make_project(["llm:chat"])
    assert (await console.post(SUBMIT, json=CLIP, headers={
        **headers, "X-Project-Key": foreign_key,
    })).status_code == 403
    for confirmation in ({}, {"confirm_paid_generation": False}, {"confirm_paid_generation": "true"}):
        response = await console.post(SUBMIT, headers=headers, json=(
            {"prompt": CLIP["prompt"]} | confirmation))
        assert response.status_code == 422
    response = await console.post(SUBMIT, headers={"X-Project-Key": headers["X-Project-Key"]}, json=CLIP)
    assert response.status_code == 400
    response = await console.post(SUBMIT, headers=headers, json=CLIP | {"model": MODEL})
    assert response.status_code == 400
    response = await console.post(
        "/v1/jobs?queue=video.generate", headers=headers,
        json={"messages": [{"role": "user", "content": "not a clip"}]},
    )
    assert response.status_code == 400 and "/v1/video/jobs" in response.json()["detail"]
    async with get_session() as db:
        assert await db.scalar(select(func.count()).select_from(DeepJobRow)) == 0
        assert await db.scalar(select(func.count()).select_from(BudgetReservationRow)) == 0


async def test_replay_and_concurrent_admission_pin_one_version(console, video_project, monkeypatch):
    await activate(console, 1)
    headers, project_id = video_project
    async with get_session() as db:
        project = await db.get(ProjectRow, project_id)
        project.total_request_cap = 1
    results = await asyncio.gather(*(console.post(SUBMIT, headers=headers, json=CLIP) for _ in range(2)))
    assert all(r.status_code == 202 for r in results), [r.text for r in results]
    ids = {r.json()["job_id"] for r in results}
    assert len(ids) == 1
    job_id = ids.pop()
    assert sum(r.headers.get("Idempotent-Replay") == "true" for r in results) == 1
    await activate(console, 2, timeout_ms=370_000)
    replay = await console.post(SUBMIT, headers=headers, json=CLIP)
    assert replay.json()["job_id"] == job_id
    assert replay.headers["Idempotent-Replay"] == "true"
    pending = (await console.get(f"/v1/jobs/{job_id}", headers=headers)).json()
    assert pending["route"] == {"queue": "video.generate", "version": 1, "steps": [], "chosen": None}
    assert pending["requested_model"] == MODEL
    conflict = await console.post(SUBMIT, headers=headers, json=CLIP | {"prompt": "other clip"})
    assert conflict.status_code == 409
    exhausted = await console.post(SUBMIT, headers=headers | {"Idempotency-Key": "synthetic-clip-2"}, json=CLIP)
    assert exhausted.status_code == 429
    monkeypatch.setattr(get_settings(), "ROUTE_QUEUES_ENABLED", False)
    assert (await console.post(SUBMIT, headers=headers, json=CLIP)).json()["job_id"] == job_id
    disabled = await console.post(SUBMIT, headers=headers | {"Idempotency-Key": "synthetic-clip-3"}, json=CLIP)
    assert disabled.status_code == 503
    async with get_session() as db:
        row = await db.get(DeepJobRow, job_id)
        assert row.request[VIDEO_ROUTE_FIELD] == {
            "queue": "video.generate", "version": 1, "timeout_ms": 420_000}
        assert row.request["model"] == MODEL
        assert await db.scalar(select(func.count()).select_from(DeepJobRow)) == 1


@pytest.mark.parametrize(("budget_available", "native_ceiling"), [(False, 420), (True, 28), (True, 420)])
async def test_named_video_worker_preserves_media_hold_and_timeout(
    console, video_project, monkeypatch, budget_available, native_ceiling,
):
    await activate(console, 1, timeout_ms=45_000)
    monkeypatch.setattr(get_settings(), "GEMINI_VIDEO_TIMEOUT_S", native_ceiling)
    monkeypatch.setattr(job_queue, "alert", AsyncMock())
    headers, project_id = video_project
    async with get_session() as db:
        project = await db.get(ProjectRow, project_id)
        project.daily_cost_cap_usd = 10 if budget_available else 0.01
        db.add(ApiKeyRow(id=11, provider="gemini", label="synthetic", tier="paid",
                         account_id="synthetic-video", token_encrypted=encrypt("synthetic-upstream"),
                         scopes=["llm:video"], daily_cost_cap_usd=10, monthly_cost_cap_usd=10,
                         is_active=True, is_alive=True))
    async with get_session() as db:
        key = await db.get(ApiKeyRow, 11)
    monkeypatch.setattr(video_service, "pick_and_reserve", AsyncMock(return_value=key))
    started = await console.post(SUBMIT, headers=headers, json=CLIP)
    assert started.status_code == 202, started.text
    job_id = started.json()["job_id"]
    await activate(console, 2, timeout_ms=20_000)
    upstream = AsyncMock(return_value=httpx.Response(200, json={
        "id": "synthetic-receipt", "status": "completed",
        "outputs": [{"type": "video", "mime_type": "video/mp4",
                     "data": base64.b64encode(MP4).decode()}],
    }))
    monkeypatch.setattr(gemini_video, "_send", upstream)
    async with get_session() as db:
        row = await db.get(DeepJobRow, job_id)
        row.status, row.started_at = "running", datetime.now(UTC).replace(tzinfo=None)
    await job_queue._execute_guarded(row)
    result = (await console.get(f"/v1/jobs/{job_id}", headers=headers)).json()
    assert result["route"]["version"] == 1
    if budget_available:
        upstream.assert_awaited_once()
        method, _, _, body, timeout = upstream.await_args.args
        assert method == "POST" and body["model"] == MODEL.split("/", 1)[1]
        assert 20 < timeout <= min(45, native_ceiling)
        assert result["status"] == "done" and base64.b64decode(result["video_base64"]) == MP4
        assert result["route"]["chosen"]["model"] == MODEL
        assert result["cost_usd"] > 0
        async with get_session() as db:
            receipt = await db.get(MediaDispatchRow, job_id)
            hold = await db.get(BudgetReservationRow, receipt.reservation_id)
            assert hold.state == "settled"
            assert receipt.usage_id == hold.usage_id == result["request_id"]
            assert await db.scalar(select(func.count()).select_from(UsageLogRow)) == 1
        stats = (await console.get(f"{QUEUE}/stats")).json()
        assert stats["jobs"] == 1 and stats["spend_usd"] == pytest.approx(result["cost_usd"], abs=1e-6)
        assert stats["answered"] == [{"step": MODEL, "count": 1, "share": 1.0}]
    else:
        upstream.assert_not_awaited()
        assert result["status"] == "error" and result["error_code"] == "budget_exhausted"
        async with get_session() as db:
            assert await db.scalar(select(func.count()).select_from(BudgetReservationRow)) == 0


async def test_catalog_and_configurable_vivix_require_real_runtime(console, video_project):
    headers, _ = video_project
    models = (await console.get("/v1/models", headers=headers)).json()["data"]
    by_id = {model["id"]: model for model in models}
    assert by_id[MODEL]["video_queue_active"] and by_id[MODEL]["video_queue_eligible"]
    item = by_id["vivix/vivix-w1"]
    assert item["video_queue_eligible"] and not item["video_queue_active"]
    steps = [{"provider": "vivix", "model": "vivix/" + model, "tier": "paid", "timeout_ms": 90000}
             for model in ("vivix-a1", "vivix-w1")]
    await activate(console, 1, steps=steps)
    assert not (await console.get("/v1/queues/video.generate/readiness", headers=headers)).json()["ready"]
    body = {"provider": "vivix", "inputs": {"jobs": [{"prompt": "demo", "duration": 5}]},
            "confirm_paid_generation": True}
    for bad in ({"confirm_paid_generation": False}, {"confirm_paid_generation": 1}, {"inputs": {}}):
        assert (await console.post(SUBMIT, headers=headers, json={**body, **bad})).status_code == 422
    assert (await console.post(SUBMIT, headers=headers, json=body)).status_code == 503
    assert (await console.post(SUBMIT, headers=headers, json=CLIP)).status_code == 422
    async with get_session() as db:
        assert await db.scalar(select(func.count()).select_from(DeepJobRow)) == 0
    steps.append({"provider": "gemini", "tier": "paid", "model": MODEL, "timeout_ms": 90000})
    await activate(console, 2, steps=steps)
    accepted = await console.post(SUBMIT, headers=headers, json=CLIP)
    assert accepted.status_code == 202, accepted.text
    async with get_session() as db:
        row = await db.get(DeepJobRow, accepted.json()["job_id"])
        assert row.request["model"] == MODEL and row.request[VIDEO_ROUTE_FIELD]["version"] == 2
