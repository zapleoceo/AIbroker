"""Native GPT-Live primary WebSocket (not the earlier Realtime API).

Only direct audio and client-owned delegation are enabled here; no hidden
Responses/Decisions backend. The provider's usage is cumulative wall time.
See https://developers.openai.com/api/reference/resources/live/primary-websocket.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import math
import time
from collections.abc import AsyncIterator
from typing import Any

import websockets

from aibroker.providers.gemini_live import LiveEvent, LiveUsage, WebSocketLike
from aibroker.providers.provider_errors import with_billed_usage

MODEL = "openai/gpt-live-1.2"
URL = "wss://api.openai.com/v1/live/sessions"
RATE_HZ = 24_000
VOICE = "marin"
VOICES = frozenset(["aabha", "alloy", "ash", "bailin", "ballad", "beacon", "bossa", "brise", "calandria", "cedar", "cinder", "compas", "coral", "delta", "destello", "echo", "flitz", "gleam", "halo", "harema", "hornero", "juni", "lino", "luciernaga", "marin", "meridian", "nader", "nira", "noeul", "nuri", "orkun", "pearl", "quartz", "ripple", "sage", "sandeul", "senda", "shida", "shimmer", "sillage", "stone", "tanyang", "tempo", "verse", "vesper", "willow", "yaz", "yomna"])
AUDIO_PER_MINUTE = 0.05
PAUSED_PER_MINUTE = 0.02
CLOSE_TIMEOUT = 15.0
STARTUP_SECONDS = 15


def reserve_cost(seconds: float, connect_timeout: float, *, video: bool = False) -> float:
    # Reserve startup, the full active duration and the graceful close window.
    rate = 0.07 if video else AUDIO_PER_MINUTE
    return (math.ceil(seconds + connect_timeout + CLOSE_TIMEOUT) + STARTUP_SECONDS) * rate / 60


def setup_message(*, voice: str, system: str, language: str | None) -> dict[str, Any]:
    instructions = system.strip()
    if language:
        instructions += f"\nRespond in {language}."
    return {"type": "session.start", "session": {
        "model": MODEL.split("/", 1)[1],
        "audio": {"format": {"type": "audio/pcm", "rate": RATE_HZ}, "output": {"voice": voice}},
        "instructions": instructions.strip(), "delegation": {"type": "client"}, "store": False,
    }}


class OpenAILiveSession:
    """An owned, paid, audio-only session. A lost final receipt is estimated high."""

    def __init__(self, ws: WebSocketLike) -> None:
        self.ws = ws
        self.model_served: str | None = None
        self.started_at = time.monotonic()
        self.usage: dict[str, Any] = {}
        self.finalized = False
        self.closed = False
        self._pending = b""
        self._delegations: set[str] = set()

    async def _send(self, event: dict[str, Any]) -> None:
        await self.ws.send(json.dumps(event))

    async def _recv(self) -> dict[str, Any]:
        data = json.loads(await self.ws.recv())
        if not isinstance(data, dict):
            raise ValueError("OpenAI Live returned a non-object event")
        return data

    def _meter(self, event: dict[str, Any]) -> None:
        if event.get("type") in ("session.usage.updated", "session.closed"):
            usage = event.get("usage")
            valid = (isinstance(usage, dict) and type(usage.get("seconds")) in (int, float)
                     and math.isfinite(usage["seconds"]) and usage["seconds"] >= self.usage.get("seconds", 0)
                     and all(type(usage[k]) in (int, float) and math.isfinite(usage[k]) and usage[k] >= 0
                             for k in ("active_seconds", "paused_seconds", "video_seconds")
                             if k in usage and usage[k] is not None))
            if valid:
                self.usage = usage
            if event.get("type") == "session.closed":
                self.finalized = valid

    async def setup(self, *, voice: str, system: str, language: str | None) -> None:
        await self._send(setup_message(voice=voice, system=system, language=language))
        while True:
            message = await self._recv()
            self._meter(message)
            if message.get("type") == "session.started":
                break
            if message.get("type") in ("error", "session.closed"):
                raise RuntimeError("OpenAI Live did not confirm session startup")
        served = (message.get("session") or {}).get("model")
        if served != MODEL.split("/", 1)[1]:
            raise RuntimeError("OpenAI Live resolved an unexpected model")
        self.model_served = str(served)

    async def send_audio(self, pcm: bytes) -> None:
        data = self._pending + pcm
        complete = len(data) - len(data) % 2
        self._pending = data[complete:]
        if complete:
            await self._send({"type": "session.input_audio.append",
                              "audio": base64.b64encode(data[:complete]).decode("ascii")})

    async def send_text(self, text: str) -> None:
        # Live does not provide the Gemini typed-user-turn event. Do not silently
        # treat untrusted caller text as developer instructions.
        raise ValueError("OpenAI Live audio lane does not support typed user turns")

    async def send_tool_result(self, tool_id: str, result: str) -> bool:
        if tool_id not in self._delegations:
            return False
        self._delegations.remove(tool_id)
        await self._send({"type": "session.commentary.append", "delegation_id": tool_id,
                          "content": result})
        return True

    async def events(self) -> AsyncIterator[LiveEvent]:
        while not self.finalized:
            try:
                event = await self._recv()
            except websockets.ConnectionClosed:
                return
            self._meter(event)
            kind = event.get("type")
            if kind == "session.closed":
                return
            if kind == "error":
                raise RuntimeError("OpenAI Live upstream reported an error")
            if kind == "session.output_audio.delta":
                yield LiveEvent("audio", audio=base64.b64decode(event["delta"], validate=True))
            elif kind in ("session.input_transcript.delta", "session.output_transcript.delta"):
                yield LiveEvent("input_text" if kind == "session.input_transcript.delta" else "output_text",
                                text=str(event["delta"]))
            elif kind == "session.delegation.created":
                delegation = event.get("delegation") or {}
                identifier = delegation.get("id")
                if delegation.get("target") == "client" and isinstance(identifier, str):
                    self._delegations.add(identifier)
                    yield LiveEvent("delegation_required", tool_id=identifier)

    def billed_usage(self) -> LiveUsage:
        # Duration-based billing, not fake tokens.
        return LiveUsage()

    def billed_cost(self) -> float:
        seconds = max(float(self.usage.get("seconds", 0)), 0)
        paused = min(max(float(self.usage.get("paused_seconds", 0) or 0), 0), seconds)
        if not self.finalized:
            seconds = max(seconds, math.ceil(time.monotonic() - self.started_at) + STARTUP_SECONDS)
        return ((seconds - paused) * AUDIO_PER_MINUTE + paused * PAUSED_PER_MINUTE) / 60

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            if not self.finalized:
                async with asyncio.timeout(CLOSE_TIMEOUT):
                    await self._send({"type": "session.close"})
                    while not self.finalized:
                        self._meter(await self._recv())
        except (TimeoutError, websockets.ConnectionClosed, OSError, ValueError):
            pass
        finally:
            with contextlib.suppress(OSError, websockets.ConnectionClosed):
                await self.ws.close()


class OpenAILiveTransport:
    async def open_live(self, *, model: str, voice: str, system: str, language: str | None,
                        api_key: str, timeout: float,
                        tools: list[dict[str, Any]] | None = None) -> OpenAILiveSession:
        if model != MODEL or voice not in VOICES or tools:
            raise ValueError("Unsupported OpenAI Live model, voice or function tools")
        started = time.monotonic()
        ws = await websockets.connect(URL, additional_headers={"Authorization": f"Bearer {api_key}"},
                                      open_timeout=timeout, close_timeout=2, max_size=2**20)
        session = OpenAILiveSession(ws)
        try:
            async with asyncio.timeout(max(0.001, timeout - (time.monotonic() - started))):
                await session.setup(voice=voice, system=system, language=language)
        except Exception as exc:
            # Once start was sent, account conservatively even without a receipt.
            await session.close()
            raise with_billed_usage(RuntimeError("OpenAI Live startup not confirmed"), {
                "model": model, "tokens_in": 0, "tokens_out": 0,
                "cost_usd": session.billed_cost(),
            }) from exc
        except asyncio.CancelledError as exc:
            # A cancelled paid startup cannot authorize release of its hold.
            exc.may_still_bill = True  # type: ignore[attr-defined]
            await session.close()
            raise
        return session
