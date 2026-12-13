"""Streaming text-to-speech: providers/gemini_tts_stream.py, services/speech_stream.py
and POST /v1/speech/stream. No real provider is called."""
from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

import aibroker.providers.gemini_tts_stream as stream
import aibroker.routes.speech_stream as route
import aibroker.services.speech_stream as svc
from aibroker.main import app
from aibroker.providers.gemini_tts import tts_body, tts_cost
from aibroker.providers.provider_errors import billed_usage_of, classify_provider_error
from aibroker.routing.cooldown import is_model_scoped_quota
from tests.test_routes_proxy import _make_project

client = TestClient(app)
PROJECT = SimpleNamespace(id=1, name="sim")
MODEL = "gemini/gemini-3.8-flash-lite-tts"
CLONE = "voice_pj4pw8ivyagl"
QUOTA_429 = json.dumps({"error": {
    "code": 429, "status": "RESOURCE_EXHAUSTED",
    "message": "You exceeded your current quota, secret-ish detail " + "x" * 300,
    "details": [
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [{
            "quotaId": "GenerateRequestsPerMinutePerProjectPerModel", "quotaValue": "10"}]},
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "23s"}]}})
BAD_KEY_400 = json.dumps({"error": {
    "code": 400, "status": "INVALID_ARGUMENT", "message": "API key not valid. Please pass…",
    "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo",
                 "reason": "API_KEY_INVALID"}]}})
HALF_S, ONE_S = b"\x01\x00" * 12_000, b"\x02\x00" * 24_000     # 0.5 s and 1 s of PCM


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


async def _collect(sink=None, **kw) -> tuple[list[bytes], dict]:
    got: list[bytes] = []

    async def keep(chunk: bytes) -> None:
        got.append(chunk)
    args = {"model": MODEL, "text": "Привет", "voice": CLONE, "style": None,
            "api_key": "k"} | kw
    _, meta = await stream.stream_via_gemini(sink=sink or keep, **args)
    return got, meta


# ─── provider ────────────────────────────────────────────────────────────


async def test_parts_reach_the_sink_in_order_and_usage_is_booked(monkeypatch):
    seen: dict = {}
    body = _event(HALF_S) + _event(ONE_S, usage={
        "promptTokenCount": 7, "candidatesTokenCount": 40})
    _google(monkeypatch, 200, body, seen)
    got, meta = await _collect()
    assert got == [HALF_S, ONE_S]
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


async def test_a_stopped_stream_returns_what_was_produced(monkeypatch):
    """The caller hung up after the first part: no more parts, the first is billed."""
    _google(monkeypatch, 200, _event(ONE_S) + _event(ONE_S) + _event(ONE_S))
    calls = []

    async def hang_up(chunk: bytes) -> None:
        calls.append(chunk)
        raise stream.StopStream
    _, meta = await _collect(sink=hang_up)
    assert len(calls) == 1
    assert meta["audio_s"] == 1.0 and meta["tokens_out"] == 25 and meta["cost_usd"] > 0


async def test_an_http_error_carries_the_status_but_never_the_body(monkeypatch):
    _google(monkeypatch, 500, "upstream exploded with secret details")
    with pytest.raises(RuntimeError) as err:
        await _collect()
    assert str(err.value) == "gemini-tts error code 500"


async def test_a_429_names_quota_and_retry_delay_but_not_the_message(monkeypatch):
    _google(monkeypatch, 429, QUOTA_429)
    with pytest.raises(RuntimeError) as err:
        await _collect()
    text = str(err.value)
    assert text == ("gemini-tts error code 429: RESOURCE_EXHAUSTED quotaId="
                    "GenerateRequestsPerMinutePerProjectPerModel limit=10 retryDelay=23s")
    assert "exceeded" not in text
    assert classify_provider_error(err.value, "gemini") == "rate_limit"
    assert is_model_scoped_quota("gemini", text)


async def test_a_bad_key_is_still_an_auth_failure(monkeypatch):
    """The key is taken out as on every lane (penalize is not switched off)."""
    _google(monkeypatch, 400, BAD_KEY_400)
    with pytest.raises(RuntimeError) as err:
        await _collect()
    assert "API key not valid" not in str(err.value)
    assert classify_provider_error(err.value, "gemini") == "auth"


def test_only_the_paid_per_minute_per_model_quota_is_model_scoped():
    paid = "quotaId=GenerateRequestsPerMinutePerProjectPerModel limit=10"
    free = '"quotaId": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"'
    assert is_model_scoped_quota("gemini", paid)
    assert not is_model_scoped_quota("gemini", free)
    assert not is_model_scoped_quota("groq", paid)


async def test_a_stream_without_audio_raises(monkeypatch):
    _google(monkeypatch, 200, _event(usage={"promptTokenCount": 3}))
    with pytest.raises(RuntimeError, match="no audio"):
        await _collect()


async def test_a_stream_without_audio_carries_the_reported_usage(monkeypatch):
    with monkeypatch.context() as m:
        _google(m, 200, _event(usage={"promptTokenCount": 3, "candidatesTokenCount": 40}))
        with pytest.raises(RuntimeError, match="no audio") as e:
            await _collect()
    billed = billed_usage_of(e.value)
    assert (billed["tokens_in"], billed["tokens_out"]) == (3, 40)
    assert billed["cost_usd"] == pytest.approx(tts_cost(MODEL, 3, 40))
    _google(monkeypatch, 200, _event())
    with pytest.raises(RuntimeError, match="no audio") as e:
        await _collect()
    assert billed_usage_of(e.value) is None

# ─── service ─────────────────────────────────────────────────────────────


def _paid_key(kid=1):
    return SimpleNamespace(id=kid, label=f"paid{kid}", tier="paid",
                           provider="gemini", token_encrypted="x")


def _meta():
    return {"model": MODEL, "model_served": None, "mime_type": stream.PCM_MIME,
            "tokens_in": 7, "tokens_out": 40, "cost_usd": 3e-4, "audio_s": 1.6,
            "latency_ms": 900, "first_audio_ms": 380}


def _wire(monkeypatch, *, picks, call=None, record=None, penalize=None):
    async def fake_pick(provider, scope, **kw):
        return picks.pop(0) if picks else None
    monkeypatch.setattr(svc, "pick_and_reserve", fake_pick)
    if call is not None:
        monkeypatch.setattr(svc, "stream_speech", call)
    monkeypatch.setattr("aibroker.services.attempt.decrypt", lambda t: "plain")
    monkeypatch.setattr("aibroker.services.attempt.reserve_cost", AsyncMock(return_value=None))
    monkeypatch.setattr("aibroker.services.attempt.release_cost", AsyncMock(return_value=None))
    monkeypatch.setattr("aibroker.services.attempt._penalize",
                        penalize or AsyncMock(return_value="error"))
    monkeypatch.setattr("aibroker.services.attempt._record_error", AsyncMock(return_value=None))
    record = record or AsyncMock(return_value=77)
    monkeypatch.setattr("aibroker.services.attempt.record_usage", record)
    return record


async def _run(sink, **kw):
    args = {"project": PROJECT, "text": "Привет", "voice": CLONE, "style": None,
            "model": "gemini-3.8-flash-lite-tts", "workflow": "sim-call"} | kw
    return await svc.run_speech_stream(sink=sink, **args)


async def test_service_streams_and_books_the_cost(monkeypatch):
    got: list[bytes] = []

    async def call(**kw):
        await kw["sink"](b"ab")
        await kw["sink"](b"cd")
        return None, _meta()
    record = _wire(monkeypatch, picks=[_paid_key()], call=call)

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
            raise RuntimeError("gemini-tts error code 503: UNAVAILABLE")
        await kw["sink"](b"ab")
        return None, _meta()
    _wire(monkeypatch, picks=[_paid_key(1), _paid_key(2)], call=call)
    out = await _run(AsyncMock())
    assert out.key_label == "paid2" and len(keys) == 2


async def test_service_never_changes_the_key_after_audio_went_out(monkeypatch):
    calls = []

    async def call(**kw):
        calls.append(1)
        await kw["sink"](b"ab")
        raise RuntimeError("gemini-tts unreachable (ReadError)")
    _wire(monkeypatch, picks=[_paid_key(1), _paid_key(2)], call=call)
    with pytest.raises(svc.SpeechStreamFailed) as err:
        await _run(AsyncMock())
    assert err.value.reason == svc.CUT and len(calls) == 1


async def test_service_penalizes_failures_and_reports_only_the_category(monkeypatch):
    async def call(**kw):
        raise RuntimeError("gemini-tts error code 429: RESOURCE_EXHAUSTED quotaId="
                           "GenerateRequestsPerMinutePerProjectPerModel limit=10")
    penalize = AsyncMock(return_value="rate_limit")
    _wire(monkeypatch, picks=[_paid_key()], call=call, penalize=penalize)
    with pytest.raises(svc.SpeechStreamFailed) as err:
        await _run(AsyncMock())
    assert err.value.reason == svc.RATE_LIMITED and str(err.value) == svc.RATE_LIMITED
    penalize.assert_awaited_once()


async def test_service_without_a_paid_key_returns_none(monkeypatch):
    _wire(monkeypatch, picks=[], call=AsyncMock())
    assert await _run(AsyncMock()) is None


@pytest.mark.parametrize("leave_after", [0, 1])
async def test_a_hang_up_before_or_after_the_first_part_stops_and_books_once(
        monkeypatch, leave_after):
    """Through the real transport on a substituted Google: the caller leaves before the
    first part (0) or after it (1); synthesis stops and the attempt is booked once."""
    _google(monkeypatch, 200, "".join(_event(ONE_S) for _ in range(5)))
    record = _wire(monkeypatch, picks=[_paid_key()])
    relay = route.Relay(size=8)
    if leave_after == 0:
        relay.leave()
    delivered = []

    async def sink(chunk: bytes) -> None:
        await relay.sink(chunk)
        delivered.append(chunk)
        if len(delivered) >= leave_after:
            relay.leave()
    out = await _run(sink)
    assert len(delivered) == leave_after
    assert out.audio_s == float(leave_after + 1)      # every produced part is billed
    record.assert_awaited_once()
    assert record.await_args.kwargs["status"] == "ok"


# ─── relay ───────────────────────────────────────────────────────────────


async def test_the_relay_is_bounded_and_leaving_frees_a_waiting_synthesis():
    relay = route.Relay(size=2)
    await relay.sink(b"1")
    await relay.sink(b"2")
    waiting = asyncio.ensure_future(relay.sink(b"3"))
    await asyncio.sleep(0)
    assert not waiting.done() and relay.queue.qsize() == 2      # back-pressure, no growth
    relay.leave()
    with pytest.raises(stream.StopStream):
        await waiting
    with pytest.raises(stream.StopStream):
        await relay.sink(b"4")


async def test_a_slow_reader_gets_every_part_and_then_the_end():
    """The end is not an item of the bounded queue: a full buffer cannot swallow it."""
    relay = route.Relay(size=2)
    parts = [b"1", b"2", b"3", b"4", b"5"]

    async def synthesis():
        for part in parts:
            await relay.sink(part)
        relay.finish(route._End(outcome=None))
    producer = asyncio.ensure_future(synthesis())
    got = []
    while True:
        item = await asyncio.wait_for(relay.next(), 2)
        if isinstance(item, route._End):
            break
        got.append(item)
        await asyncio.sleep(0.01)                     # a slow, well-behaved reader
    await producer
    assert got == parts


async def test_cancelling_a_waiting_reader_leaves_no_task_behind():
    relay = route.Relay(size=2)
    before = asyncio.all_tasks()
    reader = asyncio.ensure_future(relay.next())
    await asyncio.sleep(0.01)                         # it waits on a part and on the end
    reader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reader
    await asyncio.sleep(0)
    assert asyncio.all_tasks() - before == set()


async def test_a_hang_up_at_the_same_moment_as_the_first_part_stops_the_synthesis():
    """Both are already done when the race is looked at: the hang-up wins."""
    relay = route.Relay(size=4)
    await relay.sink(b"first part")

    async def already_gone() -> None:
        return None
    gone = asyncio.ensure_future(already_gone())
    await gone
    before = asyncio.all_tasks()
    assert await route.first_part(relay, gone) is None
    assert relay.gone
    with pytest.raises(stream.StopStream):
        await relay.sink(b"next part")               # the synthesis stops here
    await asyncio.sleep(0)
    assert asyncio.all_tasks() - before == set()


async def test_the_first_part_without_a_hang_up_is_handed_on():
    relay = route.Relay(size=4)
    await relay.sink(b"first part")
    never = asyncio.get_running_loop().create_future()
    assert await route.first_part(relay, never) == b"first part"
    assert not relay.gone and never.cancelled()


async def test_the_handler_notices_a_hang_up_before_the_first_chunk():
    """At the ASGI level: the client disconnects while the synthesis has no audio yet.
    The handler itself sees `http.disconnect`, answers nothing to read and stops the
    synthesis (its next part raises StopStream) — not only a cancelled coroutine."""
    plain, _ = await _make_project(["llm:speech"])
    stopped = asyncio.Event()

    async def slow_synthesis(*, sink, **kw):
        await asyncio.sleep(0.3)                      # no audio yet when he hangs up
        try:
            await sink(b"\x00\x00")
        except stream.StopStream:
            stopped.set()
            raise
        return _outcome()

    body = json.dumps({"text": "Привет", "voice": CLONE}).encode()
    messages = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        if messages:
            return messages.pop(0)
        await asyncio.sleep(0.05)
        return {"type": "http.disconnect"}
    sent = []

    async def send(message):
        sent.append(message)
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
             "method": "POST", "scheme": "http", "path": "/v1/speech/stream",
             "raw_path": b"/v1/speech/stream", "query_string": b"", "root_path": "",
             "headers": [(b"x-project-key", plain.encode()),
                         (b"content-type", b"application/json"),
                         (b"content-length", str(len(body)).encode())],
             "client": ("127.0.0.1", 1234), "server": ("test", 80)}
    with patch("aibroker.routes.speech_stream.run_speech_stream", slow_synthesis):
        await asyncio.wait_for(app(scope, receive, send), 5)
        await asyncio.wait_for(stopped.wait(), 5)
    start = next(m for m in sent if m["type"] == "http.response.start")
    assert start["status"] == route.CLIENT_GONE
    assert not any(m.get("body") for m in sent if m["type"] == "http.response.body")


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


@pytest.mark.parametrize("error, code, detail", [
    (None, 503, None),
    (svc.SpeechStreamFailed(svc.RATE_LIMITED), 502, "speech failed: rate_limited"),
    (svc.SpeechStreamFailed(svc.BUDGET), 502, "speech failed: budget"),
    (RuntimeError("raw provider text with details"), 502, "speech failed: provider_error"),
])
async def test_route_answers_errors_before_audio_with_fixed_texts(error, code, detail):
    plain, _ = await _make_project(["llm:speech"])
    fake = AsyncMock(side_effect=error) if error else AsyncMock(return_value=None)
    with patch("aibroker.routes.speech_stream.run_speech_stream", fake):
        r = client.post("/v1/speech/stream", headers={"X-Project-Key": plain},
                        json={"text": "hi"})
    assert r.status_code == code
    assert "raw provider text" not in r.text
    if detail:
        assert r.json()["detail"] == detail


async def test_route_cuts_the_stream_when_it_breaks_after_audio():
    plain, _ = await _make_project(["llm:speech"])

    async def fake(*, sink, **kw):
        await sink(b"\x01\x02")
        raise svc.SpeechStreamFailed(svc.CUT)
    with patch("aibroker.routes.speech_stream.run_speech_stream", fake):
        r = client.post("/v1/speech/stream", headers={"X-Project-Key": plain},
                        json={"text": "hi"})
    assert r.status_code == 200 and r.content == b"\x01\x02"
