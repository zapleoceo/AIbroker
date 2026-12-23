"""Video 1's documented wire contract, durable retry and private CDN boundaries."""
from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from aibroker.db import get_session
from aibroker.db.models import DeepJobRow
from aibroker.main import app
from aibroker.providers import heygen_video as hg
from aibroker.providers.gemini_video import VideoRejected, VideoRequest
from aibroker.providers.provider_specs.heygen import HEYGEN_MODEL
from aibroker.services.media_dispatch import MediaUnknown
from aibroker.services.video_service import video_job_payload, video_request_from_job
from tests.test_routes_proxy import _make_project

MP4 = b"\x00\x00\x00\x18ftypmp42"
REQ = VideoRequest('Speak: "Hello". Quiet room tone.', 5, "9:16", "768p",
                   b"image", "image/jpeg", "heygen")


@pytest.mark.parametrize("recovery", [False, True])
async def test_heygen_clip_reuses_receipt_without_leaking_key(monkeypatch, recovery):
    calls = []

    def wire(req):
        calls.append(req)
        if req.method == "POST":
            assert req.headers["Idempotency-Key"]
            body = json.loads(req.content)
            assert body["mode"] == "reference_to_video"
            assert "<Picture 1>" in body["prompt"]
            assert body["reference_images"] == [
                {"type": "base64", "data": "aW1hZ2U=", "media_type": "image/jpeg"}]
            return httpx.Response(202, json={"data": {"video_id": "clip-1", "status": "pending"}})
        if req.url.host == "api.heygen.com":
            assert req.headers["x-api-key"] == "synthetic"
            assert req.url.path.endswith("/clip-1")
            return httpx.Response(200, json={"data": {"video_id": "clip-1", "status": "completed",
                                                      "video_url": "https://resource2.heygen.ai/v.mp4",
                                                      "duration": 5}})
        assert "x-api-key" not in req.headers
        return httpx.Response(200, content=MP4)

    client = httpx.AsyncClient(transport=httpx.MockTransport(wire))
    monkeypatch.setattr(hg.httpx, "AsyncClient", lambda **_kw: client)
    monkeypatch.setattr(hg, "_POLL_S", 0)
    dispatch = SimpleNamespace(
        job_id=7, load=AsyncMock(return_value={
            "phase": "submitted" if recovery else "prepared", "provider_id": "clip-1",
            "fingerprint": "fixture",
        }), begin=AsyncMock(), receipt=AsyncMock(), authorize_http=AsyncMock(),
    )
    result, meta = await hg.HeyGenVideoTransport().generate_video(
        model=HEYGEN_MODEL, request=REQ, api_key="synthetic", dispatch=dispatch)
    assert result == MP4 and meta["cost_usd"] == pytest.approx(0.30)
    assert [r.method for r in calls] == (["GET", "GET"] if recovery else ["POST", "GET", "GET"])
    assert dispatch.begin.await_count == dispatch.receipt.await_count == (0 if recovery else 1)
    assert dispatch.authorize_http.await_count == 2


@pytest.mark.parametrize("url", ["http://resource2.heygen.ai/v.mp4",
                                  "https://resource2.heygen.ai.invalid/v.mp4",
                                  "https://resource2.heygen.ai@127.0.0.1/video"])
async def test_refuses_untrusted_media_url_without_an_http_request(url):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: pytest.fail("unexpected network download"))
    ) as client:
        with pytest.raises(RuntimeError, match="host rejected"):
            await hg._download(client, url)


async def test_no_post_if_submit_outcome_unknown(monkeypatch):
    client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _: pytest.fail("unexpected retry")))
    monkeypatch.setattr(hg.httpx, "AsyncClient", lambda **_: client)
    dispatch = SimpleNamespace(load=AsyncMock(return_value={"phase": "unknown", "provider_id": None}))
    with pytest.raises(MediaUnknown, match="no resubmit"):
        await hg.HeyGenVideoTransport().generate_video(
            model=HEYGEN_MODEL, request=REQ, api_key="synthetic", dispatch=dispatch)


def test_provider_survives_job_serialization_without_invalidating_older_jobs():
    assert video_request_from_job(video_job_payload(REQ)) == REQ
    old = VideoRequest("hello", 5, "9:16", "720p")
    assert "provider" not in video_job_payload(old)


@pytest.mark.parametrize("end", [False, True])
async def test_first_frame_uses_image_to_video(monkeypatch, end):
    request = replace(REQ, duration_s=15, image_role="first_frame", end_on_image=end)
    sent = []

    def wire(req):
        if req.method == "POST":
            sent.append(json.loads(req.content))
            return httpx.Response(202, json={"data": {"video_id": "clip-1", "status": "pending"}})
        if req.url.host == "api.heygen.com":
            return httpx.Response(200, json={"data": {
                "video_id": "clip-1", "status": "completed", "duration": 15,
                "video_url": "https://resource2.heygen.ai/v.mp4"}})
        return httpx.Response(200, content=MP4)

    client = httpx.AsyncClient(transport=httpx.MockTransport(wire))
    monkeypatch.setattr(hg.httpx, "AsyncClient", lambda **_kw: client)
    monkeypatch.setattr(hg, "_POLL_S", 0)
    _, meta = await hg.HeyGenVideoTransport().generate_video(
        model=HEYGEN_MODEL, request=request, api_key="synthetic", dispatch=_submit_dispatch())
    image = {"type": "base64", "data": "aW1hZ2U=", "media_type": "image/jpeg"}
    assert sent == [{
        "model": "heygen-video-1", "mode": "image_to_video", "prompt": REQ.prompt, "duration": 15,
        "resolution": "768p", "prompt_enhancement": "disabled", "image": image,
        **({"end_image": image} if end else {})}]
    assert meta["cost_usd"] == pytest.approx(0.525)


@pytest.mark.parametrize("change", [{"image": None}, {"image_role": "reference", "end_on_image": True}])
def test_a_frame_without_its_image_is_never_sent(change):
    with pytest.raises(VideoRejected, match="needs an image"):
        hg._body(replace(REQ, **{"image_role": "first_frame", **change}))


@pytest.mark.parametrize(("resolution", "plain", "reference"), [("480p", 0.02, 0.025),
                                                                ("768p", 0.035, 0.05)])
def test_the_reserve_is_never_below_the_published_price(resolution, plain, reference):
    """https://help.heygen.com/en/articles/17272995, checked 2026-12-23."""
    base = replace(REQ, resolution=resolution)
    for request, price in ((replace(base, image=None), plain), (base, reference),
                           (replace(base, image_role="first_frame"), plain),
                           (replace(base, image_role="first_frame", end_on_image=True), plain)):
        assert hg.estimate_heygen_cost(request) >= price * base.duration_s


def test_frame_fields_are_stored_only_when_set():
    framed = replace(REQ, image_role="first_frame", end_on_image=True)
    payload = video_job_payload(framed)
    assert (payload["image_role"], payload["end_on_image"]) == ("first_frame", True)
    assert video_request_from_job(payload) == framed
    assert not {"image_role", "end_on_image"} & video_job_payload(REQ).keys()


async def test_http_first_frame_admission_and_idempotency():
    key, _ = await _make_project(["llm:video", "llm:video:heygen"])
    client = TestClient(app)
    body = {"provider": "heygen", "prompt": "She turns.", "duration_s": 15,
            "image_base64": "aW1hZ2U=", "image_role": "first_frame", "end_on_image": True}

    def post(changes=None, idem="frame-1"):
        return client.post("/v1/video/jobs", json={**body, **(changes or {})},
                           headers={"X-Project-Key": key, "Idempotency-Key": idem})

    for changes, words in (({"provider": "gemini"}, "provider=heygen"),
                           ({"image_base64": None}, "image_base64"),
                           ({"image_role": "reference"}, "image_role=first_frame")):
        refused = post(changes, "frame-bad")
        assert refused.status_code == 422 and words in refused.json()["detail"], refused.text
    assert post({"image_role": "last_frame"}).status_code == 422
    first = post()
    assert first.status_code == 202, first.text
    job_id = first.json()["job_id"]
    assert post().json()["job_id"] == job_id
    assert post({"end_on_image": False}).status_code == 409
    assert post({"image_role": "reference", "end_on_image": False}).status_code == 409
    async with get_session() as s:
        stored = (await s.get(DeepJobRow, job_id)).request["video"]
    assert (stored["image_role"], stored["end_on_image"]) == ("first_frame", True)


def _submit_dispatch():
    return SimpleNamespace(job_id=9, load=AsyncMock(return_value={
        "phase": "prepared", "provider_id": None, "fingerprint": "fixture"}),
        begin=AsyncMock(), receipt=AsyncMock(), authorize_http=AsyncMock())


@pytest.mark.parametrize(("response", "error"), [
    (httpx.Response(403, text='{"error": "insufficient wallet balance"}'), RuntimeError),
    (httpx.Response(200, text="<html>maintenance</html>"), RuntimeError),
    (httpx.Response(202, json={"data": {"status": "pending"}}), MediaUnknown),
])
async def test_failed_or_unexpected_submit_answers_are_kept_without_the_key(
        monkeypatch, response, error):
    noted = AsyncMock()
    monkeypatch.setattr("aibroker.services.media_dispatch.note_provider_response", noted)
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _req: response))
    monkeypatch.setattr(hg.httpx, "AsyncClient", lambda **_kw: client)
    with pytest.raises(error):
        await hg.HeyGenVideoTransport().generate_video(
            model=HEYGEN_MODEL, request=REQ, api_key="synthetic-secret",
            dispatch=_submit_dispatch())
    kw = noted.await_args.kwargs
    assert noted.await_args.args == (9,)
    assert kw["method"] == "POST" and kw["path"] == "/v3/models/videos"
    assert kw["status"] == (None if error is MediaUnknown else response.status_code)
    assert "synthetic-secret" not in kw["body"]
    assert kw.get("secret") in (None, "synthetic-secret")   # only to cut it out verbatim
    assert kw["body"]


async def test_a_failed_poll_answer_is_kept(monkeypatch):
    noted = AsyncMock()
    monkeypatch.setattr("aibroker.services.media_dispatch.note_provider_response", noted)
    monkeypatch.setattr(hg, "_POLL_S", 0)

    def wire(req):
        if req.method == "POST":
            return httpx.Response(202, json={"data": {"video_id": "clip-2", "status": "pending"}})
        return httpx.Response(500, text="upstream exploded")

    client = httpx.AsyncClient(transport=httpx.MockTransport(wire))
    monkeypatch.setattr(hg.httpx, "AsyncClient", lambda **_kw: client)
    with pytest.raises(RuntimeError):
        await hg.HeyGenVideoTransport().generate_video(
            model=HEYGEN_MODEL, request=REQ, api_key="synthetic", dispatch=_submit_dispatch())
    kw = noted.await_args.kwargs
    assert (kw["method"], kw["path"], kw["status"]) == ("GET", "/v3/models/videos/clip-2", 500)
    assert kw["body"] == "upstream exploded"


async def test_an_accepted_video_id_is_kept_when_storing_the_receipt_fails(monkeypatch):
    noted = AsyncMock()
    monkeypatch.setattr("aibroker.services.media_dispatch.note_provider_response", noted)
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _req: httpx.Response(
        202, json={"data": {"video_id": "clip-3", "status": "pending"}})))
    monkeypatch.setattr(hg.httpx, "AsyncClient", lambda **_kw: client)
    dispatch = _submit_dispatch()
    dispatch.receipt = AsyncMock(side_effect=MediaUnknown("stale claim"))
    with pytest.raises(MediaUnknown):
        await hg.HeyGenVideoTransport().generate_video(
            model=HEYGEN_MODEL, request=REQ, api_key="synthetic", dispatch=dispatch)
    assert "video_id=clip-3" in noted.await_args.kwargs["body"]
