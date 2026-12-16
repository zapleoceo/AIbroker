"""/v1/voice/reply when the caller leaves (Astra #9303; her synthetic tests, taken over):
a local server and a synthetic Gemini — no real account, key or provider.

- A cancel while the SECOND key is being picked or reserved: the provider is not asked
  again (the call checks `gone` right before it goes out).
- A real TCP disconnect under Uvicorn while the first attempt runs: the handler is not
  cancelled there, so the route watches for http.disconnect; no second attempt.
- A key pick that outlived the walk's deadline: the provider is not asked at all."""
from __future__ import annotations

import asyncio
import json
import socket
from types import SimpleNamespace

import pytest
import uvicorn
from uvicorn.protocols.http.h11_impl import H11Protocol

import aibroker.routes.voice_reply as route
import aibroker.services.attempt as attempt
from aibroker.config import get_settings
from tests.test_voice_reply import BODY, _paid_key, _run, _wire, app, svc


@pytest.fixture(autouse=True)
def _voice_reply_on(monkeypatch):
    """The route is off by default (VOICE_REPLY_ENABLED); these tests are about it on."""
    monkeypatch.setattr(get_settings(), "VOICE_REPLY_ENABLED", True)


def principal() -> SimpleNamespace:
    return SimpleNamespace(has_scope=lambda scope: True,
                           project=SimpleNamespace(id=1, total_request_cap=None))


def failure() -> RuntimeError:
    return RuntimeError("gemini-voice error code 503: UNAVAILABLE")


@pytest.mark.parametrize("window", ["pick", "reserve"])
async def test_a_cancel_during_the_second_keys_admission_asks_no_provider(window, monkeypatch):
    gate, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def provider(**kw):
        calls.append(kw["timeout"])
        raise failure()
    _wire(monkeypatch, picks=[_paid_key(1), _paid_key(2)], call=provider)
    owner, name = (svc, "pick_and_reserve") if window == "pick" else (attempt, "reserve_cost")
    original = getattr(owner, name)
    count = 0

    async def stalled(*args, **kw):
        nonlocal count
        count += 1
        if count == 2:
            gate.set()
            await release.wait()
        return await original(*args, **kw)
    monkeypatch.setattr(owner, name, stalled)
    request = asyncio.create_task(
        route.voice_reply_endpoint(route.VoiceReplyRequest(**BODY), principal()))
    await asyncio.wait_for(gate.wait(), 3)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    [walk] = list(route._running)
    release.set()
    with pytest.raises(svc.VoiceReplyFailed) as err:
        await asyncio.wait_for(walk, 3)
    assert len(calls) == 1 and err.value.reason == svc.GONE


async def test_a_real_tcp_disconnect_while_the_attempt_runs_starts_no_second(monkeypatch):
    started, release, lost, done = (asyncio.Event() for _ in range(4))
    calls = []

    async def provider(**kw):
        calls.append(kw["timeout"])
        if len(calls) == 1:
            started.set()
            await release.wait()
        raise failure()
    _wire(monkeypatch, picks=[_paid_key(1), _paid_key(2)], call=provider)
    monkeypatch.setitem(app.dependency_overrides, route.require_project, principal)

    class Connection(H11Protocol):
        def connection_lost(self, exc):
            super().connection_lost(exc)
            lost.set()

    async def wrapper(scope, receive, send):
        try:
            await app(scope, receive, send)
        finally:
            done.set()
    server = uvicorn.Server(uvicorn.Config(
        wrapper, host="127.0.0.1", port=0, http=Connection, loop="asyncio", lifespan="off",
        ws="none", log_level="critical"))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(4)
        sock.setblocking(False)
        serve = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(6):
                while not server.started:
                    if serve.done():
                        await serve
                    await asyncio.sleep(0.01)
                _, writer = await asyncio.open_connection("127.0.0.1", sock.getsockname()[1])
                payload = json.dumps(BODY).encode()
                writer.write(b"POST /v1/voice/reply HTTP/1.1\r\nHost: localhost\r\n"
                             b"Content-Type: application/json\r\nContent-Length: "
                             + str(len(payload)).encode() + b"\r\n\r\n" + payload)
                await writer.drain()
                await started.wait()
                writer.close()
                await writer.wait_closed()
                await lost.wait()
                await asyncio.sleep(0.1)
                release.set()
                await done.wait()
        finally:
            release.set()
            server.should_exit = True
            await asyncio.wait_for(serve, 4)
    assert len(calls) == 1


async def test_a_key_pick_past_the_deadline_asks_no_provider(monkeypatch):
    now = [0.0]
    calls = []

    async def provider(**kw):
        calls.append((now[0], kw["timeout"]))
        raise failure()
    _wire(monkeypatch, picks=[_paid_key(1)], call=provider)
    pick = svc.pick_and_reserve

    async def stalled(*args, **kw):
        now[0] = svc.VOICE_REPLY_TOTAL_S + 0.01
        return await pick(*args, **kw)
    monkeypatch.setattr(svc, "pick_and_reserve", stalled)
    with pytest.raises(svc.VoiceReplyFailed) as err:
        await _run(monotonic=lambda: now[0])
    assert calls == [] and err.value.reason == svc.TIMED_OUT
