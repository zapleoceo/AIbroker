"""GPT-Live protocol contract; no real provider calls."""
from __future__ import annotations

import base64
import json
from collections import deque
from unittest.mock import AsyncMock

import pytest

from aibroker.providers import openai_live as live
from aibroker.providers.catalog import resolve_pin
from aibroker.providers.registry import model_spec
from aibroker.routes.live import LiveStart
from aibroker.routing.chains import (
    CAPABILITY_CHAINS,
    live_pin_providers,
    usable_scopes_for_provider,
)


class FakeSocket:
    def __init__(self, messages=()):
        self.incoming = deque(messages)
        self.sent = []
        self.closed = False

    async def send(self, event):
        self.sent.append(json.loads(event))

    async def recv(self):
        return json.dumps(self.incoming.popleft())

    async def close(self):
        self.closed = True


def test_openai_is_explicit_pin_only():
    assert CAPABILITY_CHAINS["live"] == ["gemini"]
    target = resolve_pin("gpt-live-1.2", "live", live_pin_providers())[0]
    assert (target.provider, target.model) == ("openai", live.MODEL)
    assert "llm:live" in usable_scopes_for_provider("openai")
    assert "llm:live" not in usable_scopes_for_provider("openai", default_only=True)
    spec = model_spec(live.MODEL)
    assert spec and spec.usd_per_minute == 0.05 and spec.transport == "openai_live"
    assert LiveStart(type="start", model=live.MODEL).voice == "marin"
    assert LiveStart(type="start").voice == "Kore"
    with pytest.raises(ValueError, match="unknown OpenAI Live voice"):
        LiveStart(type="start", model=live.MODEL, voice="Kore")
    with pytest.raises(ValueError, match="typed greeting"):
        LiveStart(type="start", model=live.MODEL, greeting="Hello")


async def test_startup_audio_transcript_and_final_meter():
    sock = FakeSocket([
        {"type": "session.started", "session": {"model": "gpt-live-1.2"}},
        {"type": "session.output_audio.delta", "delta": "AQI="},
        {"type": "session.input_transcript.delta", "delta": "Hello"},
        {"type": "session.output_transcript.delta", "delta": "Hi"},
        {"type": "session.usage.updated", "usage": {"seconds": 15}},
        {"type": "session.usage.updated", "usage": {"seconds": 25}},
        {"type": "session.closed", "usage": {"seconds": 60, "active_seconds": 40, "paused_seconds": 20}},
    ])
    session = live.OpenAILiveSession(sock)
    await session.setup(voice="marin", system="Speak briefly", language="ru-RU")
    assert sock.sent[0]["type"] == "session.start"
    assert sock.sent[0]["session"]["audio"]["format"]["rate"] == 24000
    assert sock.sent[0]["session"]["store"] is False
    assert sock.sent[0]["session"]["delegation"] == {"type": "client"}
    await session.send_audio(b"\x00")
    await session.send_audio(b"\x01\x02\x03")
    assert base64.b64decode(sock.sent[1]["audio"]) == b"\x00\x01\x02\x03"
    events = [e async for e in session.events()]
    assert [e.kind for e in events] == ["audio", "input_text", "output_text"]
    assert session.finalized
    assert session.billed_usage().tokens_in == 0
    assert session.billed_cost() == pytest.approx((40 * 0.05 + 20 * 0.02) / 60)
    await session.close()
    assert sock.closed
    assert len(sock.sent) == 2  # no duplicate close after a final receipt


async def test_graceful_close_and_conservative_reservation():
    sock = FakeSocket([{"type": "session.closed", "usage": {"seconds": 15}}])
    session = live.OpenAILiveSession(sock)
    await session.close()
    assert sock.sent == [{"type": "session.close"}]
    assert session.billed_cost() == pytest.approx(0.0125)
    assert live.reserve_cost(60, 15) >= (60 + 15) / 60 * 0.05


async def test_client_delegation_does_not_launch_hidden_backend():
    sock = FakeSocket([{"type": "session.delegation.created", "delegation": {"id": "d1", "target": "client"}},
                       {"type": "session.closed", "usage": {"seconds": 15}}])
    session = live.OpenAILiveSession(sock)
    stream = session.events()
    first = await anext(stream)
    assert (first.kind, first.tool_id) == ("delegation_required", "d1")
    assert await session.send_tool_result("bad", "not accepted") is False
    assert await session.send_tool_result("d1", "I checked") is True
    assert sock.sent[-1] == {"type": "session.commentary.append", "delegation_id": "d1", "content": "I checked"}
    assert not await session.send_tool_result("d1", "duplicate")
    await stream.aclose()


async def test_connector_uses_native_url_and_bearer(monkeypatch):
    sock = FakeSocket([{"type": "session.started", "session": {"model": "gpt-live-1.2"}}])
    connect = AsyncMock(return_value=sock)
    monkeypatch.setattr(live.websockets, "connect", connect)
    result = await live.OpenAILiveTransport().open_live(model=live.MODEL, voice="marin", system="", language=None,
                                                         api_key="synthetic-test-token", timeout=1)
    assert result.model_served == "gpt-live-1.2"
    assert connect.call_args.args == (live.URL,)
    assert connect.call_args.kwargs["additional_headers"] == {"Authorization": "Bearer synthetic-test-token"}


async def test_broker_pins_openai_and_books_duration(monkeypatch):
    from aibroker.services import live_service as svc
    from tests.test_live import PROJECT, FakeCaller, _paid_key, _req, _wire

    sock = FakeSocket([{"type": "session.closed", "usage": {"seconds": 60, "paused_seconds": 20}}])
    session = live.OpenAILiveSession(sock)
    session.model_served = "gpt-live-1.2"
    key = _paid_key()
    key.provider = "openai"
    record = AsyncMock(return_value=91)
    reserve = AsyncMock(return_value=None)
    calls = _wire(monkeypatch, picks=[key], opener=AsyncMock(return_value=session), record=record,
                  reserve=reserve)
    caller = FakeCaller()
    out = await svc.run_live(project=PROJECT, req=_req(model=live.MODEL, voice="marin", max_seconds=2),
                             client=caller)
    assert calls["pick"][0]["provider"] == "openai"
    assert calls["pick"][0]["models"] == [live.MODEL]
    assert calls["pick"][0]["scope"] == "llm:live" and calls["pick"][0]["require_tier"] == "paid"
    assert caller.events[0]["input_rate_hz"] == 24000
    assert out and out.usage_finalized is True
    assert out.tokens_in == out.tokens_out == 0
    assert record.await_args.kwargs["cost_usd"] == pytest.approx((40 * 0.05 + 20 * 0.02) / 60)
    assert reserve.await_args.kwargs["estimated_cost"] > 0


async def test_openai_failure_never_rotates_or_switches_provider(monkeypatch):
    from aibroker.services import live_service as svc
    from tests.test_live import PROJECT, FakeCaller, _paid_key, _req, _wire

    opener = AsyncMock(side_effect=RuntimeError("startup uncertain"))
    calls = _wire(monkeypatch, picks=[_paid_key(), _paid_key(2)], opener=opener)
    with pytest.raises(svc.LiveFailed):
        await svc.run_live(project=PROJECT, req=_req(model=live.MODEL, voice="marin"), client=FakeCaller())
    assert opener.await_count == 1
    assert len(calls["pick"]) == 1


async def test_openai_cap_prevents_connection(monkeypatch):
    from aibroker.routing.cost_guard import CostGuardError
    from aibroker.services import live_service as svc
    from tests.test_live import PROJECT, FakeCaller, _paid_key, _req, _wire

    opener = AsyncMock()
    reserve = AsyncMock(side_effect=CostGuardError("project", 1.0, 1.0, 0.1))
    _wire(monkeypatch, picks=[_paid_key()], opener=opener, reserve=reserve)
    with pytest.raises(svc.LiveFailed, match="budget"):
        await svc.run_live(project=PROJECT, req=_req(model=live.MODEL, voice="marin"), client=FakeCaller())
    opener.assert_not_awaited()
