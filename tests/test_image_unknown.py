"""A paid image call that timed out: one POST, the job ends as outcome unknown, the budget
hold stays until an operator releases or settles it. Real SQLite accounting; only the HTTP
post and the key decryption are faked."""
from __future__ import annotations

import asyncio
from datetime import datetime

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

import aibroker.providers.gemini_image as gi
import aibroker.services.image_service as svc
from aibroker.config import get_settings
from aibroker.db.budget_models import BudgetReservationRow
from aibroker.db.engine import get_session
from aibroker.db.media_models import MediaDispatchRow
from aibroker.db.models import ApiKeyRow, DeepJobRow, ProjectRow, UsageLogRow
from aibroker.routes.admin import router
from aibroker.services import job_queue
from aibroker.services.image_unknown import IMAGE_UNKNOWN, resolve_unknown_billed
from aibroker.services.media_dispatch import MediaUnknown, resolve_unknown_without_submission

STARTED = datetime(2026, 1, 1, 12, 0, 0)


@pytest.fixture
async def image_job(monkeypatch):
    """A claimed image job, two paid keys, and a provider that never answers."""
    monkeypatch.setattr(get_settings(), "GLOBAL_DAILY_CAP_USD", 100)
    monkeypatch.setattr("aibroker.services.attempt.decrypt", lambda _: "FAKE")
    request = {"image": svc.image_job_payload(gi.ImageRequest(prompt="p")), "workflow": "w"}
    async with get_session() as s:
        s.add(ProjectRow(id=1, name="image-fixture", project_key_hash="h", project_key_prefix="p",
                         allowed_scopes=["llm:image"], daily_cost_cap_usd=10,
                         monthly_cost_cap_usd=10))
        await s.flush()
        for kid in (1, 2):
            s.add(ApiKeyRow(id=kid, provider="gemini", label=f"k{kid}", tier="paid",
                            token_encrypted="FAKE", scopes=["llm:image"], daily_cost_cap_usd=10,
                            monthly_cost_cap_usd=10, is_active=True, is_alive=True))
        s.add(DeepJobRow(id=1, project_id=1, capability="image", status="running",
                         started_at=STARTED, request=request, retry_count=0))
    async with get_session() as s:
        keys = [await s.get(ApiKeyRow, 1), await s.get(ApiKeyRow, 2)]

    async def pick(*_a, **_kw):
        return keys.pop(0) if keys else None

    posts: list[str] = []

    async def never_answers(url, api_key, body, timeout):
        posts.append(url)
        raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(svc, "pick_and_reserve", pick)
    monkeypatch.setattr(gi, "_post_gemini_image", never_answers)
    claimed = DeepJobRow(id=1, project_id=1, capability="image", retry_count=0,
                         started_at=STARTED, cancel_requested=False, request=request)
    return claimed, posts


async def _state():
    async with get_session() as s:
        job = await s.get(DeepJobRow, 1)
        receipt = await s.get(MediaDispatchRow, 1)
        hold = (await s.get(BudgetReservationRow, receipt.reservation_id)
                if receipt else None)
        key = await s.get(ApiKeyRow, 1)
        usage = (await s.scalars(select(UsageLogRow).order_by(UsageLogRow.id))).all()
    return job, receipt, hold, key, usage


async def test_a_paid_timeout_ends_the_job_unknown_and_keeps_the_hold(image_job):
    claimed, posts = image_job
    await job_queue._execute(claimed)

    job, receipt, hold, key, usage = await _state()
    assert len(posts) == 1                                  # one POST: no other key, no re-run
    assert (job.status, job.error_message) == ("error", IMAGE_UNKNOWN)
    assert "outcome unknown" in job.error_message and job.completed_at is not None
    assert (job.retry_count, job.worker_deaths, job.run_after) == (0, 0, None)
    assert "image" not in job.request                       # references are dead weight now
    assert (receipt.phase, receipt.key_id) == ("unknown", 1)
    assert hold.state == "held" and float(hold.amount) > 0
    assert key.daily_cost_used_usd == pytest.approx(float(hold.amount))
    assert key.is_alive and key.cooldown_until is None      # no key penalty
    assert [(u.cost_usd, u.error_kind) for u in usage] == [(0.0, "ImageTimedOut")]


async def test_the_hold_survives_a_failed_usage_row(image_job, monkeypatch):
    async def broken(**_kw):
        raise RuntimeError("usage_log unavailable")

    monkeypatch.setattr("aibroker.services.attempt.record_usage", broken)
    claimed, posts = image_job
    await job_queue._execute(claimed)

    job, receipt, hold, _key, _usage = await _state()
    assert (len(posts), job.error_message, hold.state) == (1, IMAGE_UNKNOWN, "held")
    assert receipt.phase == "unknown"


async def test_a_shutdown_during_the_closing_write_still_ends_the_job(image_job, monkeypatch):
    real = job_queue.end_unknown_image
    reached, go = asyncio.Event(), asyncio.Event()

    async def slow(*a):
        reached.set()
        await go.wait()
        await real(*a)

    monkeypatch.setattr(job_queue, "end_unknown_image", slow)
    task = asyncio.create_task(job_queue._execute(image_job[0]))
    await asyncio.wait_for(reached.wait(), timeout=5)
    task.cancel()
    await asyncio.sleep(0)
    go.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    job, _receipt, hold, _key, _usage = await _state()
    assert (job.status, hold.state) == ("error", "held")


async def test_a_job_claimed_elsewhere_is_left_alone(image_job):
    async with get_session() as s:
        (await s.get(DeepJobRow, 1)).started_at = datetime(2026, 1, 1, 13, 0, 0)
    await job_queue._execute(image_job[0])
    async with get_session() as s:
        assert (await s.get(DeepJobRow, 1)).status == "running"
        assert await s.get(MediaDispatchRow, 1) is None


async def test_an_unknown_image_not_billed_releases_the_hold(image_job):
    await job_queue._execute(image_job[0])
    result = await resolve_unknown_without_submission(1, 1, "not on the Google invoice")

    assert result["reservation_state"] == "released"
    _job, _receipt, hold, key, _usage = await _state()
    assert hold.state == "released" and key.daily_cost_used_usd == pytest.approx(0)
    with pytest.raises(MediaUnknown):
        await resolve_unknown_billed(1, 1, "changed my mind")


async def test_an_unknown_image_billed_settles_the_hold_as_spend(image_job):
    await job_queue._execute(image_job[0])
    with pytest.raises(MediaUnknown):                        # another project's job
        await resolve_unknown_billed(1, 2, "x")
    result = await resolve_unknown_billed(1, 1, "on the Google invoice")

    job, receipt, hold, key, usage = await _state()
    amount = float(hold.amount)
    assert (result["reservation_state"], hold.state) == ("settled", "settled")
    assert result["cost_usd"] == pytest.approx(amount)
    assert (receipt.phase, receipt.usage_id) == ("settled", usage[-1].id)
    assert usage[-1].cost_usd == pytest.approx(amount)
    assert key.total_cost_usd == pytest.approx(amount)
    assert key.daily_cost_used_usd == pytest.approx(amount)  # counted once, not twice
    assert job.error_message == "image outcome resolved: billed"
    for again in (resolve_unknown_billed, resolve_unknown_without_submission):
        with pytest.raises(MediaUnknown):
            await again(1, 1, "twice")


async def test_the_admin_route_settles_a_billed_image(image_job, writable_audit_log):
    from tests import dash_seed as ds

    await job_queue._execute(image_job[0])
    app = FastAPI()
    app.include_router(router, prefix="/admin")
    url, body = "/admin/media/jobs/1/resolve-billed", {"project_id": 1, "evidence": "invoice"}
    admin = {"X-Admin-Key": get_settings().ADMIN_KEY, "Origin": f"https://{get_settings().PUBLIC_HOST}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://test") as client:
        assert (await client.post(url, json=body)).status_code in (401, 403, 422)
        assert (await client.post(url, json=body, headers=admin)).status_code == 401
        client.cookies.update(ds.cookies())
        assert (await client.post(url, json=body, headers=admin)).status_code == 422
        body = {"project_id": 1, "amount": "0.25", "currency": "USD", "reference": "Inv-2"}
        ok = await client.post(url, json=body, headers=admin)
        again = await client.post(url, json=body, headers=admin)
    assert (ok.status_code, ok.json()["reservation_state"]) == (200, "settled")
    assert ok.json()["cost_usd"] == 0.25
    assert again.status_code == 409


# ─── retention may delete the job row: the receipt and the hold are enough ───


async def _drop_job() -> None:
    async with get_session() as s:
        await s.delete(await s.get(DeepJobRow, 1))


async def test_without_the_job_row_the_hold_can_still_be_released(image_job):
    await job_queue._execute(image_job[0])
    await _drop_job()
    with pytest.raises(MediaUnknown):                        # another project
        await resolve_unknown_without_submission(1, 2, "x")
    result = await resolve_unknown_without_submission(1, 1, "not on the Google invoice")

    assert result["reservation_state"] == "released"
    _job, _receipt, hold, key, _usage = await _state()
    assert hold.state == "released" and key.daily_cost_used_usd == pytest.approx(0)
    with pytest.raises(MediaUnknown):
        await resolve_unknown_billed(1, 1, "changed my mind")


async def test_without_the_job_row_the_hold_can_still_be_settled(image_job):
    await job_queue._execute(image_job[0])
    await _drop_job()
    with pytest.raises(MediaUnknown):                        # another project
        await resolve_unknown_billed(1, 2, "x")
    result = await resolve_unknown_billed(1, 1, "on the Google invoice")

    job, receipt, hold, key, usage = await _state()
    assert job is None
    assert (result["reservation_state"], hold.state, receipt.phase) == ("settled", "settled",
                                                                        "settled")
    assert usage[-1].cost_usd == pytest.approx(float(hold.amount))
    assert key.total_cost_usd == pytest.approx(float(hold.amount))
    for again in (resolve_unknown_billed, resolve_unknown_without_submission):
        with pytest.raises(MediaUnknown):
            await again(1, 1, "twice")


@pytest.mark.parametrize(("model", "resolve"), [
    ("gemini/gemini-3.8-flash-tts", resolve_unknown_without_submission),   # speech: never
    ("gemini/gemini-3.8-flash-tts", resolve_unknown_billed),
    (None, resolve_unknown_without_submission),                            # nothing to tell
])
async def test_without_the_job_row_the_model_says_what_the_receipt_was(image_job, model,
                                                                       resolve):
    await job_queue._execute(image_job[0])
    await _drop_job()
    async with get_session() as s:
        (await s.get(MediaDispatchRow, 1)).model = model
    with pytest.raises(MediaUnknown):
        await resolve(1, 1, "x")
    assert (await _state())[2].state == "held"
