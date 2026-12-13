"""Streaming text-to-speech: providers/gemini_tts_stream.py, services/speech_stream.py
and POST /v1/speech/stream. No real provider is called."""
from __future__ import annotations

import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

import aibroker.providers.gemini_tts_stream as stream
import aibroker.services.speech_stream as svc
from aibroker.main import app
from aibroker.providers.gemini_tts import tts_body
from aibroker.services.speech_service import SpeechFailed
from tests.test_routes_proxy import _make_project

client = TestClient(app)
PROJECT = SimpleNamespace(id=1, name="sim")
MODEL = "gemini/gemini-3.8-flash-lite-tts"
CLONE = "voice_pj4pw8ivyagl"


def _event(*chunks: bytes, usage: dict | None = None) -> str:
    parts = [{"inlineData": {"mimeType": "audio/l16;rate=24000",
                             "data": base64.b64encode(c).decode()}} for c in chunks]
    event: dict = {"candidates": [{"content": {"parts": parts}}],
                   "modelVersion": "gemini-3.8-flash-lite-tts"}
    if usage:
        event["usageMetadata"] = usage
    return "data: " + json.dumps(event) + "\r\n\r\n"


def _google(monkeypatch, status: int, body: str, seen: dict | None = None) -> None:
    real = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.update(url=str(request.url), key=request.headers.get("x-goog-api-key"),
                        body=json.loads(request.content))
        return httpx.Response(status, text=body)

    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


async def _collect(**kw) -> tuple[list[bytes], dict]:
    got: list[bytes] = []

    async def sink(chunk: bytes) -> None:
        got.append(chunk)
    args = {"model": MODEL, "text": "Привет", "voice": CLONE, "style": None,
            "api_key": "k"} | kw
    _, meta = await stream.stream_via_gemini(sink=sink, **args)
    return got, meta


# ─── provider ────────────────────────────────────────────────────────────


async def test_parts_reach_the_sink_in_order_and_usage_is_booked(monkeypatch):
    seen: dict = {}
    first, second = b"\x01\x00" * 12_000, b"\x02\x00" * 24_000      # 0.5 s + 1 s of PCM
    body = _event(first) + _event(second, usage={
        "promptTokenCount": 7, "candidatesTokenCount": 40})
    _google(monkeypatch, 200, body, seen)
    got, meta = await _collect()
    assert got == [first, second]
    assert seen["url"].endswith("gemini-3.8-flash-lite-tts:streamGenerateContent?alt=sse")
    assert seen["key"] == "k"
    assert seen["body"] == tts_body("Привет", CLONE, None)
    assert seen["body"]["generationConfig"]["speechConfig"]["voiceConfig"] == {"voice": CLONE}
    assert (meta["tokens_in"], meta["tokens_out"]) == (7, 40)
    assert meta["mime_type"] == stream.PCM_MIME and meta["cost_usd"] > 0
    assert meta["first_audio_ms"] is not None and meta["audio_s"] == 1.5


async def test_a_stream_without_usage_is_billed_by_its_audio(monkeypatch):
    _google(monkeypatch, 200, _event(b"\x00" * 48000))      # one second of PCM
    _, meta = await _collect()
    assert meta["tokens_out"] == 25 and meta["cost_usd"] > 0


async def test_an_http_error_carries_status_and_body(monkeypatch):
    _google(monkeypatch, 500, "upstream exploded")
    with pytest.raises(RuntimeError, match="gemini-tts 500: upstream exploded"):
        await _collect()


async def test_a_429_names_the_quota_and_the_retry_delay(monkeypatch):
    body = json.dumps({"error": {"code": 429, "status": "RESOURCE_EXHAUSTED",
                                 "message": "You exceeded your current quota " + "x" * 300,
                                 "details": [
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [{
            "quotaId": "GenerateRequestsPerMinutePerProjectPerModel", "quotaValue": "10"}]},
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "23s"}]}})
    _google(monkeypatch, 429, body)
    with pytest.raises(RuntimeError) as err:
        await _collect()
    text = str(err.value)
    assert text.startswith("gemini-tts 429: RESOURCE_EXHAUSTED quotaId=GenerateRequests")
    assert "limit=10" in text and "retryDelay=23s" in text


async def test_a_stream_without_audio_raises(monkeypatch):
    _google(monkeypatch, 200, _event(usage={"promptTokenCount": 3}))
    with pytest.raises(RuntimeError, match="no audio"):
        await _collect()


# ─── service ─────────────────────────────────────────────────────────────


def _paid_key(kid=1):
    return SimpleNamespace(id=kid, label=f"paid{kid}", tier="paid",
                           provider="gemini", token_encrypted="x")


def _meta():
    return {"model": MODEL, "model_served": None, "mime_type": stream.PCM_MIME,
            "tokens_in": 7, "tokens_out": 40, "cost_usd": 3e-4, "audio_s": 1.6,
            "latency_ms": 900, "first_audio_ms": 380}


def _wire(monkeypatch, *, picks, call, record=None):
    async def fake_pick(provider, scope, **kw):
        return picks.pop(0) if picks else None
    monkeypatch.setattr(svc, "pick_and_reserve", fake_pick)
    monkeypatch.setattr(svc, "stream_speech", call)
    monkeypatch.setattr("aibroker.services.attempt.decrypt", lambda t: "plain")
    monkeypatch.setattr("aibroker.services.attempt.reserve_cost", AsyncMock(return_value=None))
    monkeypatch.setattr("aibroker.services.attempt.release_cost", AsyncMock(return_value=None))
    monkeypatch.setattr("aibroker.services.attempt._penalize", AsyncMock(return_value="error"))
    monkeypatch.setattr("aibroker.services.attempt._record_error", AsyncMock(return_value=None))
    monkeypatch.setattr("aibroker.services.attempt.record_usage",
                        record or AsyncMock(return_value=77))


async def _run(sink, **kw):
    args = {"project": PROJECT, "text": "Привет", "voice": CLONE, "style": None,
            "model": "gemini-3.8-flash-lite-tts", "workflow": "sim-call"} | kw
    return await svc.run_speech_stream(sink=sink, **args)


async def test_service_streams_and_books_the_cost(monkeypatch):
    got: list[bytes] = []
    record = AsyncMock(return_value=77)

    async def call(**kw):
        await kw["sink"](b"ab")
        await kw["sink"](b"cd")
        return None, _meta()
    _wire(monkeypatch, picks=[_paid_key()], call=call, record=record)

    async def sink(chunk):
        got.append(chunk)
    out = await _run(sink)
    assert got == [b"ab", b"cd"]
    assert (out.request_id, out.first_audio_ms, out.model) == (77, 380, MODEL)
    kw = record.await_args.kwargs
    assert (kw["capability"], kw["status"], kw["tokens_out"]) == ("speech", "ok", 40)


async def test_service_rotates_keys_before_any_audio(monkeypatch):
    keys = []

    async def call(**kw):
        keys.append(kw["api_key"])
        if len(keys) == 1:
            raise RuntimeError("gemini-tts 503: overloaded")
        await kw["sink"](b"ab")
        return None, _meta()
    _wire(monkeypatch, picks=[_paid_key(1), _paid_key(2)], call=call)
    out = await _run(AsyncMock())
    assert out.key_label == "paid2" and len(keys) == 2


async def test_service_does_not_restart_a_phrase_after_audio_went_out(monkeypatch):
    calls = []

    async def call(**kw):
        calls.append(1)
        await kw["sink"](b"ab")
        raise RuntimeError("gemini-tts unreachable: reset")
    _wire(monkeypatch, picks=[_paid_key(1), _paid_key(2)], call=call)
    with pytest.raises(SpeechFailed, match="after audio"):
        await _run(AsyncMock())
    assert len(calls) == 1


async def test_service_never_parks_the_key(monkeypatch):
    """A per-minute TTS 429 must not cool the paid key that also carries live calls."""
    async def call(**kw):
        raise RuntimeError("gemini-tts 429: RESOURCE_EXHAUSTED quotaId=GenerateRequests"
                           "PerMinutePerProjectPerModel limit=10 retryDelay=23s")
    _wire(monkeypatch, picks=[_paid_key()], call=call)
    penalize = AsyncMock(return_value="rate_limit")
    monkeypatch.setattr("aibroker.services.attempt._penalize", penalize)
    with pytest.raises(SpeechFailed, match="429"):
        await _run(AsyncMock())
    penalize.assert_not_awaited()


async def test_service_without_a_paid_key_returns_none(monkeypatch):
    _wire(monkeypatch, picks=[], call=AsyncMock())
    assert await _run(AsyncMock()) is None


# ─── route ───────────────────────────────────────────────────────────────


def _outcome():
    return svc.SpeechStreamOutcome(
        provider="gemini", model=MODEL, voice=CLONE, audio_s=1.6, tokens_in=7, tokens_out=40,
        cost_usd=3e-4, latency_ms=900, first_audio_ms=380, key_label="paid1", request_id=77)


async def test_route_streams_raw_pcm():
    plain, _ = await _make_project(["llm:speech"])

    async def fake(*, sink, **kw):
        assert (kw["voice"], kw["model"]) == (CLONE, "gemini-3.8-flash-lite-tts")
        await sink(b"\x01\x02")
        await sink(b"\x03\x04")
        return _outcome()
    with patch("aibroker.routes.speech_stream.run_speech_stream", fake):
        r = client.post("/v1/speech/stream", headers={"X-Project-Key": plain},
                        json={"text": "Привет", "voice": CLONE,
                              "model": "gemini-3.8-flash-lite-tts"})
    assert r.status_code == 200
    assert r.content == b"\x01\x02\x03\x04"
    assert r.headers["content-type"].startswith("audio/l16")
    assert r.headers["x-audio-rate"] == "24000"


async def test_route_requires_the_speech_scope():
    plain, _ = await _make_project(["llm:chat"])
    r = client.post("/v1/speech/stream", headers={"X-Project-Key": plain}, json={"text": "hi"})
    assert r.status_code == 403


@pytest.mark.parametrize("error, code", [(None, 503), (SpeechFailed("boom"), 502)])
async def test_route_answers_errors_before_audio(error, code):
    plain, _ = await _make_project(["llm:speech"])
    fake = AsyncMock(side_effect=error) if error else AsyncMock(return_value=None)
    with patch("aibroker.routes.speech_stream.run_speech_stream", fake):
        r = client.post("/v1/speech/stream", headers={"X-Project-Key": plain},
                        json={"text": "hi"})
    assert r.status_code == code


async def test_route_cuts_the_stream_when_it_breaks_after_audio():
    plain, _ = await _make_project(["llm:speech"])

    async def fake(*, sink, **kw):
        await sink(b"\x01\x02")
        raise SpeechFailed("stream broke after audio was sent")
    with patch("aibroker.routes.speech_stream.run_speech_stream", fake):
        r = client.post("/v1/speech/stream", headers={"X-Project-Key": plain},
                        json={"text": "hi"})
    assert r.status_code == 200 and r.content == b"\x01\x02"
