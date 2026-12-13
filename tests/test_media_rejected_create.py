"""A refused video create: released only where the provider documents it as unbilled.

Real SQLite ledger and queue, mock HTTP. Google bills nothing for an HTTP 4xx answer
(https://aistudio.google.com/docs/billing); HeyGen documents no such rule, so its hold stays."""
import base64
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from aibroker.db.budget_models import BudgetReservationRow
from aibroker.db.engine import get_session
from aibroker.db.media_models import MediaDispatchRow
from aibroker.db.models import ApiKeyRow, DeepJobRow, ProjectRow, UsageLogRow
from aibroker.providers import gemini_video, heygen_video
from aibroker.providers.gemini_video import VideoRejected, VideoRequest
from aibroker.services import job_queue, video_service
from aibroker.services.media_dispatch import MediaUnknown
from tests.test_media_dispatch import media_job as _media_job_fixture
from tests.test_media_dispatch import new_claim, run_media
from tests.test_media_resubmit_risk import mock_transport
from tests.test_video_service import MP4

media_job = _media_job_fixture


def script(monkeypatch, *replies):
    """Answer the scripted (status, body) replies in order, then succeed."""
    calls: list[str] = []
    queue = list(replies)
    mock_transport(monkeypatch, "none")
    succeed = gemini_video._send

    async def send(method, url, api_key, body, timeout):
        if not queue:
            calls.append(method)
            return await succeed(method, url, api_key, body, timeout)
        calls.append(method)
        status, payload = queue.pop(0)
        return httpx.Response(status, json=payload, request=httpx.Request(method, url))

    monkeypatch.setattr(gemini_video, "_send", send)
    return calls


def one_key_then_none(media_job, monkeypatch):
    monkeypatch.setattr(video_service, "pick_and_reserve",
                        AsyncMock(side_effect=[media_job[1], None]))


async def state():
    async with get_session() as session:
        return (await session.get(MediaDispatchRow, 1),
                (await session.scalars(select(BudgetReservationRow))).all(),
                (await session.scalars(select(UsageLogRow))).all(),
                await session.get(ApiKeyRow, 1))


@pytest.mark.parametrize("status, raised", [
    (400, VideoRejected), (401, video_service.VideoFailed), (403, video_service.VideoFailed),
    (404, video_service.VideoFailed), (429, video_service.VideoFailed),
])
async def test_refused_create_releases_the_hold_and_penalises_the_key(
        media_job, monkeypatch, status, raised):
    one_key_then_none(media_job, monkeypatch)
    calls = script(monkeypatch, (status, {"error": {"message": "refused"}}))
    with pytest.raises(raised):
        await run_media(media_job)
    assert calls == ["POST"]
    row, holds, usage, key = await state()
    assert row.phase == "prepared" and row.provider_id is None
    assert [h.state for h in holds] == ["settled"]
    assert [(u.cost_usd, u.http_status) for u in usage] == [(0.0, status)]
    assert key.daily_cost_used_usd == 0 and key.monthly_cost_used_usd == 0
    assert key.is_alive is (status not in (401, 403))
    assert (key.cooldown_until is not None) is (status == 429)


async def test_rate_limited_create_moves_to_the_next_key(media_job, monkeypatch):
    async with get_session() as session:
        session.add(ApiKeyRow(id=2, provider="gemini", label="media-second", tier="paid",
                              token_encrypted="FAKE2", account_id="fixture-2", scopes=["llm:video"],
                              daily_cost_cap_usd=10, monthly_cost_cap_usd=10,
                              is_active=True, is_alive=True))
    async with get_session() as session:
        second = await session.get(ApiKeyRow, 2)
    monkeypatch.setattr(video_service, "pick_and_reserve",
                        AsyncMock(side_effect=[media_job[1], second]))
    calls = script(monkeypatch, (429, {"error": {"message": "slow down"}}))
    result = await run_media(media_job)
    assert result.key_label == "media-second" and calls == ["POST", "POST"]
    row, holds, usage, _ = await state()
    assert row.phase == "settled" and row.key_id == 2
    assert [h.state for h in holds] == ["settled", "settled"]
    assert sorted(u.cost_usd > 0 for u in usage) == [False, True]


@pytest.mark.parametrize("status", [408, 409, 499, 500, 502, 503, 504])
async def test_create_that_may_have_reached_generation_stays_held(media_job, monkeypatch, status):
    calls = script(monkeypatch, (status, {"error": {"message": "upstream"}}))
    with pytest.raises(MediaUnknown):
        await run_media(media_job)
    assert calls == ["POST"]
    row, holds, usage, key = await state()
    assert row.phase == "unknown" and [h.state for h in holds] == ["held"] and usage == []
    assert key.is_alive and key.cooldown_until is None


async def test_refused_answer_after_a_redirect_stays_held(media_job, monkeypatch):
    async def send(method, url, api_key, body, timeout):
        request = httpx.Request(method, url)
        return httpx.Response(404, request=request,
                              history=[httpx.Response(303, request=request)])

    monkeypatch.setattr(gemini_video, "_send", send)
    with pytest.raises(MediaUnknown):
        await run_media(media_job)
    _, holds, usage, _ = await state()
    assert [h.state for h in holds] == ["held"] and usage == []


@pytest.mark.parametrize("status", [400, 429])
async def test_refused_poll_of_an_accepted_clip_stays_held(media_job, monkeypatch, status):
    calls = script(monkeypatch, (200, {"id": "receipt-a", "status": "in_progress"}),
                   (status, {"error": {"message": "poll refused"}}))
    with pytest.raises(MediaUnknown):
        await run_media(media_job)
    assert calls == ["POST", "GET"]
    row, holds, usage, _ = await state()
    assert row.phase == "submitted" and [h.state for h in holds] == ["held"] and usage == []


async def run_queued():
    async with get_session() as session:
        row = await session.get(DeepJobRow, 1)
    await job_queue._execute_guarded(row)
    async with get_session() as session:
        return await session.get(DeepJobRow, 1)


async def test_queued_job_refused_with_400_ends_with_the_reason(media_job, monkeypatch):
    script(monkeypatch, (400, {"error": {"message": "prompt refused"}}))
    job = await run_queued()
    assert job.status == "error" and "HTTP 400" in job.error_message
    _, holds, _, _ = await state()
    assert [h.state for h in holds] == ["settled"]


async def test_queued_job_retries_after_a_rate_limited_create(media_job, monkeypatch):
    one_key_then_none(media_job, monkeypatch)
    calls = script(monkeypatch, (429, {"error": {"message": "slow down"}}))
    requeue = AsyncMock()   # its SQL is PostgreSQL-only
    monkeypatch.setattr(job_queue, "_requeue_or_fail", requeue)
    await run_queued()
    assert "429" in requeue.await_args.args[2]
    assert requeue.await_args.kwargs["max_retries"] == video_service.VIDEO_MAX_RETRIES
    monkeypatch.setattr(video_service, "pick_and_reserve", AsyncMock(return_value=media_job[1]))
    await new_claim()
    job = await run_queued()
    assert job.status == "done" and calls == ["POST", "POST"]


@pytest.mark.parametrize("status", [400, 401, 403, 429])
async def test_heygen_refused_create_stays_held(media_job, monkeypatch, status):
    """HeyGen documents no billing rule for a refused POST /v3/models/videos."""
    request = VideoRequest("a quiet street", 5, "9:16", "768p", provider="heygen")
    async with get_session() as session:
        (await session.get(ProjectRow, 1)).allowed_scopes = ["llm:video", "llm:video:heygen"]
        (await session.get(ApiKeyRow, 1)).provider = "heygen"
        (await session.get(DeepJobRow, 1)).request = {
            "video": video_service.video_job_payload(request)}
    async with get_session() as session:
        project, key = await session.get(ProjectRow, 1), await session.get(ApiKeyRow, 1)
    monkeypatch.setattr(video_service, "pick_and_reserve", AsyncMock(return_value=key))
    client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _: httpx.Response(status, json={"error": {"message": "refused"}})))
    monkeypatch.setattr(heygen_video.httpx, "AsyncClient", lambda **_: client)
    with pytest.raises(MediaUnknown):
        await video_service.run_video(project=project, request=request, model=None,
                                      workflow=None, dispatch=media_job[2])
    row, holds, usage, key = await state()
    assert row.phase == "unknown" and [h.state for h in holds] == ["held"] and usage == []
    assert key.is_alive and key.cooldown_until is None


@pytest.mark.parametrize("mode", ["id_only", "id_and_fake_result", "location"])
async def test_a_redirected_create_is_neither_a_receipt_nor_followed(media_job, monkeypatch, mode):
    """A 307 to the create POST is not an answer: no provider id, no usage, one POST, hold kept."""
    calls: list[str] = []

    def transport(request):
        calls.append(request.method)
        if len(calls) > 1:
            raise httpx.ReadError("follow-up refused by the fake transport", request=request)
        payload = {"id": "synthetic-307", "status": "completed"}
        if mode == "id_and_fake_result":
            payload["outputs"] = [{"type": "video", "mime_type": "video/mp4",
                                   "data": base64.b64encode(MP4).decode("ascii")}]
        return httpx.Response(307, json=payload,
                              headers={"location": "/synthetic"} if mode == "location" else {})

    client = httpx.AsyncClient
    monkeypatch.setattr(gemini_video.httpx, "AsyncClient",
                        lambda **kw: client(transport=httpx.MockTransport(transport), **kw))
    one_key_then_none(media_job, monkeypatch)
    with pytest.raises(MediaUnknown):
        await run_media(media_job)
    row, holds, usage, _ = await state()
    assert calls == ["POST"]
    assert row.provider_id is None and row.phase == "unknown"
    assert [h.state for h in holds] == ["held"] and usage == []

