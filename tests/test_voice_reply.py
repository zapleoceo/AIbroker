"""The spoken reply of a live call: providers/gemini_voice_reply.py,
services/voice_reply.py and POST /v1/voice/reply. No real provider is called."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

import aibroker.providers.gemini_voice_reply as gv
import aibroker.services.voice_reply as svc
from aibroker.config import get_settings
from aibroker.main import app
from aibroker.providers.provider_errors import classify_provider_error
from tests.test_routes_proxy import _make_project


@pytest.fixture(autouse=True)
def _voice_reply_on(monkeypatch):
    """The route is off by default (VOICE_REPLY_ENABLED); these tests are about it on."""
    monkeypatch.setattr(get_settings(), "VOICE_REPLY_ENABLED", True)

client = TestClient(app)
PROJECT = SimpleNamespace(id=1, name="sim")
MODEL = "gemini/gemini-3.5-flash-lite"
TURNS = [gv.Turn("user", "Привет! Как дела?")]


def _google(monkeypatch, status: int, body: dict | str, seen: dict | None = None) -> None:
    real = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.update(url=str(request.url), key=request.headers.get("x-goog-api-key"),
                        body=json.loads(request.content))
        text = body if isinstance(body, str) else json.dumps(body)
        return httpx.Response(status, text=text)

    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


def _answer(text: str = "Да нормально, вот завтракаю.") -> dict:
    return {"candidates": [{"content": {"parts": [
        {"text": "внутренние мысли", "thought": True}, {"text": text}]}}],
        "usageMetadata": {"promptTokenCount": 7000, "candidatesTokenCount": 12,
                          "thoughtsTokenCount": 3},
        "modelVersion": "gemini-3.5-flash-lite"}


async def _reply(**kw):
    args = {"model": MODEL, "system": "Ты Дима.", "turns": TURNS, "max_tokens": 200,
            "api_key": "k", "timeout": 4.0} | kw
    return await gv.reply_via_gemini(**args)


# ─── provider ────────────────────────────────────────────────────────────


async def test_the_reply_is_the_spoken_text_with_its_usage(monkeypatch):
    seen: dict = {}
    _google(monkeypatch, 200, _answer(), seen)
    text, meta = await _reply()
    assert text == "Да нормально, вот завтракаю."           # the thought is not spoken
    assert seen["url"].endswith("gemini-3.5-flash-lite:generateContent")
    assert seen["key"] == "k"
    assert seen["body"]["systemInstruction"] == {"parts": [{"text": "Ты Дима."}]}
    assert seen["body"]["contents"] == [{"role": "user", "parts": [{"text": "Привет! Как дела?"}]}]
    assert seen["body"]["generationConfig"] == {"maxOutputTokens": 200,
                                                "thinkingConfig": {"thinkingLevel": "minimal"}}
    assert (meta["tokens_in"], meta["tokens_out"]) == (7000, 15)


@pytest.mark.parametrize("model, level", [
    ("gemini/gemini-3.5-flash-lite", "minimal"), ("gemini/gemini-3.6-flash", "minimal"),
    ("gemini/gemini-3.8-flash", "low"), ("gemini/gemini-4-neon", "low")])
def test_the_least_thinking_each_model_accepts(model, level):
    assert gv.thinking_level(model) == level


def test_model_turns_keep_their_role():
    body = gv.reply_body(MODEL, "s", [gv.Turn("user", "a"), gv.Turn("model", "b")], 100)
    assert [c["role"] for c in body["contents"]] == ["user", "model"]


async def test_an_error_carries_identifiers_only(monkeypatch):
    _google(monkeypatch, 429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED",
                                         "message": "secret-ish provider text", "details": [
        {"violations": [{"quotaId": "GenerateRequestsPerMinutePerProjectPerModel",
                         "quotaValue": "4000"}]}]}})
    with pytest.raises(RuntimeError) as err:
        await _reply()
    text = str(err.value)
    assert text.startswith("gemini-voice error code 429: RESOURCE_EXHAUSTED quotaId=")
    assert "secret-ish" not in text
    assert classify_provider_error(err.value, "gemini") == "rate_limit"


async def test_an_empty_reply_raises(monkeypatch):
    _google(monkeypatch, 200, _answer(text=""))
    with pytest.raises(RuntimeError, match="no text"):
        await _reply()


# ─── service ─────────────────────────────────────────────────────────────


def _paid_key(kid=1):
    return SimpleNamespace(id=kid, label=f"paid{kid}", tier="paid",
                           provider="gemini", token_encrypted="x")


def _wire(monkeypatch, *, picks, call, record=None):
    seen = []

    async def fake_pick(provider, scope, **kw):
        seen.append({"provider": provider, "scope": scope, **kw})
        return picks.pop(0) if picks else None
    monkeypatch.setattr(svc, "pick_and_reserve", fake_pick)
    monkeypatch.setattr(svc, "reply_via_gemini", call)
    monkeypatch.setattr("aibroker.services.attempt.decrypt", lambda t: "plain")
    monkeypatch.setattr("aibroker.services.attempt.reserve_cost", AsyncMock(return_value=None))
    monkeypatch.setattr("aibroker.services.attempt.release_cost", AsyncMock(return_value=None))
    monkeypatch.setattr("aibroker.services.attempt._penalize", AsyncMock(return_value="error"))
    monkeypatch.setattr("aibroker.services.attempt._record_error", AsyncMock(return_value=None))
    monkeypatch.setattr("aibroker.services.attempt.record_usage",
                        record or AsyncMock(return_value=77))
    return seen


async def _run(**kw):
    args = {"project": PROJECT, "system": "Ты Дима.", "turns": TURNS, "model": None,
            "max_tokens": 200, "workflow": "sim-call-reply"} | kw
    return await svc.run_voice_reply(**args)


async def test_service_asks_paid_gemini_keys_and_books_the_reply(monkeypatch):
    record = AsyncMock(return_value=77)
    call = AsyncMock(return_value=("Да нормально.", {
        "model": MODEL, "tokens_in": 7000, "tokens_out": 12, "cost_usd": 7e-4,
        "latency_ms": 480}))
    seen = _wire(monkeypatch, picks=[_paid_key()], call=call, record=record)
    out = await _run()
    assert (out.text, out.model, out.request_id) == ("Да нормально.", MODEL, 77)
    assert seen[0]["provider"] == "gemini" and seen[0]["require_tier"] == "paid"
    assert seen[0]["scope"] == "llm:chat" and seen[0]["models"] == [MODEL]
    assert call.await_args.kwargs["timeout"] == svc.VOICE_REPLY_TIMEOUT_S
    assert record.await_args.kwargs["status"] == "ok"


async def test_service_without_a_paid_key_returns_none(monkeypatch):
    _wire(monkeypatch, picks=[], call=AsyncMock())
    assert await _run() is None


async def test_service_reports_only_the_category(monkeypatch):
    call = AsyncMock(side_effect=RuntimeError("gemini-voice error code 429: RESOURCE_EXHAUSTED"))
    _wire(monkeypatch, picks=[_paid_key()], call=call)
    with pytest.raises(svc.VoiceReplyFailed) as err:
        await _run()
    assert err.value.reason == svc.RATE_LIMITED


async def test_the_whole_walk_has_one_deadline(monkeypatch):
    """Dot #8942: the walk over the keys is bounded as a whole, not 4 s per key."""
    now = [0.0]
    timeouts = []

    async def slow_failure(**kw):
        timeouts.append(kw["timeout"])
        now[0] += 3.0                                  # each attempt burns 3 s and fails
        raise RuntimeError("gemini-voice error code 503: UNAVAILABLE")
    _wire(monkeypatch, picks=[_paid_key(i) for i in range(1, 6)], call=slow_failure)
    with pytest.raises(svc.VoiceReplyFailed):
        await _run(monotonic=lambda: now[0])
    # 5 s in all: a 4 s attempt, then one with the 2 s left, then no time for a third.
    assert timeouts == [svc.VOICE_REPLY_TIMEOUT_S, 2.0]


# ─── route ───────────────────────────────────────────────────────────────


BODY = {"system": "Ты Дима.", "turns": [{"role": "user", "text": "Привет!"}]}


def _outcome():
    return svc.VoiceReplyOutcome(text="Привет!", model=MODEL, tokens_in=10, tokens_out=3,
                                 cost_usd=1e-5, latency_ms=480, key_label="paid1",
                                 request_id=77)


async def test_route_answers_the_reply():
    plain, _ = await _make_project(["llm:chat"])
    with patch("aibroker.routes.voice_reply.run_voice_reply",
               AsyncMock(return_value=_outcome())) as run:
        r = client.post("/v1/voice/reply", headers={"X-Project-Key": plain}, json=BODY)
    assert r.status_code == 200
    assert r.json()["text"] == "Привет!" and r.json()["request_id"] == 77
    assert run.await_args.kwargs["turns"] == [gv.Turn("user", "Привет!")]


async def test_route_requires_the_chat_scope():
    plain, _ = await _make_project(["llm:speech"])
    r = client.post("/v1/voice/reply", headers={"X-Project-Key": plain}, json=BODY)
    assert r.status_code == 403


@pytest.mark.parametrize("body", [
    {"system": "", "turns": BODY["turns"]}, {"system": "x", "turns": []},
    {"system": "x", "turns": [{"role": "system", "text": "a"}]},
    {"system": "x" * 60_001, "turns": BODY["turns"]},
    BODY | {"max_tokens": 1000}])
async def test_route_rejects_bad_bodies(body):
    plain, _ = await _make_project(["llm:chat"])
    with patch("aibroker.routes.voice_reply.run_voice_reply", AsyncMock()) as run:
        r = client.post("/v1/voice/reply", headers={"X-Project-Key": plain}, json=body)
    assert r.status_code == 422
    run.assert_not_awaited()


@pytest.mark.parametrize("chars, code", [(2000, 200), (2001, 422)])
async def test_a_turn_up_to_the_limit_is_taken_and_one_more_character_is_refused(chars, code):
    """Dot #9419, the contract SIM keeps (it cuts each turn to its newest 2000 characters):
    exactly the limit is accepted, one more is a 422."""
    plain, _ = await _make_project(["llm:chat"])
    body = {"system": "s", "turns": [{"role": "user", "text": "а" * chars}]}
    with patch("aibroker.routes.voice_reply.run_voice_reply",
               AsyncMock(return_value=_outcome())) as run:
        r = client.post("/v1/voice/reply", headers={"X-Project-Key": plain}, json=body)
    assert r.status_code == code
    assert run.await_count == (1 if code == 200 else 0)


async def test_route_rejects_a_model_gemini_does_not_serve():
    plain, _ = await _make_project(["llm:chat"])
    with patch("aibroker.routes.voice_reply.run_voice_reply", AsyncMock()) as run:
        r = client.post("/v1/voice/reply", headers={"X-Project-Key": plain},
                        json=BODY | {"model": "groq/openai/gpt-oss-120b"})
    assert r.status_code == 400
    run.assert_not_awaited()


@pytest.mark.parametrize("error, code, detail", [
    (None, 503, None),
    (svc.VoiceReplyFailed(svc.RATE_LIMITED), 502, "voice reply failed: rate_limited"),
    (svc.VoiceReplyFailed(svc.FAILED), 502, "voice reply failed: provider_error"),
])
async def test_route_answers_failures_with_fixed_texts(error, code, detail):
    plain, _ = await _make_project(["llm:chat"])
    fake = AsyncMock(side_effect=error) if error else AsyncMock(return_value=None)
    with patch("aibroker.routes.voice_reply.run_voice_reply", fake):
        r = client.post("/v1/voice/reply", headers={"X-Project-Key": plain}, json=BODY)
    assert r.status_code == code
    if detail:
        assert r.json()["detail"] == detail


async def test_a_caller_who_hangs_up_does_not_cancel_the_attempt(monkeypatch):
    """Dot #8942: the request is cancelled (he hung up), the attempt still ends on its own
    and books what Google answered — once, by the attempt."""
    import aibroker.routes.voice_reply as route

    started, release, finished = asyncio.Event(), asyncio.Event(), []

    async def reply(**kw):
        started.set()
        await release.wait()
        finished.append(1)
        return _outcome()
    monkeypatch.setattr(route, "run_voice_reply", reply)
    ctx = SimpleNamespace(has_scope=lambda scope: True,
                          project=SimpleNamespace(id=1, total_request_cap=None))
    body = route.VoiceReplyRequest(**BODY)
    request = asyncio.ensure_future(route.voice_reply_endpoint(body, ctx))
    await asyncio.wait_for(started.wait(), 2)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    [attempt] = list(route._running)
    release.set()
    assert await asyncio.wait_for(attempt, 2) == _outcome()
    assert finished == [1]


async def test_after_he_hangs_up_a_failed_attempt_is_booked_and_no_other_key_is_tried(
        monkeypatch):
    """Astra #9259: the request is cancelled, the first attempt fails LATER; that failure is
    booked by the attempt itself, and the walk does not go on to a second key."""
    import aibroker.routes.voice_reply as route

    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def failing_later(**kw):
        calls.append(kw["api_key"])
        started.set()
        await release.wait()
        raise RuntimeError("gemini-voice error code 503: UNAVAILABLE")
    seen = _wire(monkeypatch, picks=[_paid_key(1), _paid_key(2), _paid_key(3)],
                 call=failing_later)
    booked = AsyncMock(return_value=None)
    monkeypatch.setattr("aibroker.services.attempt._record_error", booked)
    monkeypatch.setattr(route, "run_voice_reply", svc.run_voice_reply)
    ctx = SimpleNamespace(has_scope=lambda scope: True,
                          project=SimpleNamespace(id=1, total_request_cap=None))
    request = asyncio.ensure_future(
        route.voice_reply_endpoint(route.VoiceReplyRequest(**BODY), ctx))
    await asyncio.wait_for(started.wait(), 2)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    [walk] = list(route._running)
    release.set()
    with pytest.raises(svc.VoiceReplyFailed):
        await asyncio.wait_for(walk, 2)
    assert len(calls) == 1 and len(seen) == 1         # one key picked, one attempt, no second
    booked.assert_awaited_once()                      # the failed attempt is booked once


async def test_the_route_is_off_unless_enabled(monkeypatch):
    """Dot #9631: released on purpose only — off, it answers 404 and spends nothing."""
    monkeypatch.setattr(get_settings(), "VOICE_REPLY_ENABLED", False)
    plain, _ = await _make_project(["llm:chat"])
    with patch("aibroker.routes.voice_reply.run_voice_reply", AsyncMock()) as run:
        r = client.post("/v1/voice/reply", headers={"X-Project-Key": plain}, json=BODY)
    assert r.status_code == 404 and r.json()["detail"] == "voice reply is not enabled"
    run.assert_not_awaited()
