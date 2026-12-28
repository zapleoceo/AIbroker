"""WebSocket /v1/live — a real-time voice call through Gemini Live.

Protocol (one socket = one call; `X-Project-Key` header on the handshake):

  client → {"type": "start", "voice": "Kore", "system": "...", "language": "ru-RU",
            "greeting": "...", "model": null, "workflow": "call", "max_seconds": 300,
            "tools": [{"name", "description", "parameters"}]}  (tools optional, max 16)
  broker → {"type": "ready", "model", "voice", "input_rate_hz": 16000,
            "output_rate_hz": 24000, "max_seconds"}
  client → binary frames: caller audio, 16 kHz mono 16-bit little-endian PCM
           {"type": "text", "text": "..."}  (optional typed turn)
           {"type": "end"}                  (hang up; closing the socket does too)
           {"type": "tool_result", "id", "result": "..."}  (answer to a tool_call)
  broker → binary frames: model audio, 24 kHz mono 16-bit little-endian PCM
           {"type": "transcript", "role": "user" | "assistant", "text": "..."}
           {"type": "interrupted"}    (caller talked over: drop the audio you buffered)
           {"type": "turn_complete"}
           {"type": "tool_call", "id", "name", "args"}  (model asks for a tool)
           {"type": "tool_cancel", "id"}                (pending call cancelled; ignore it)
  broker → {"type": "done", "transcript": [...], "duration_s", "tokens_in", "tokens_out",
            "cost_usd", "request_id", "end_reason"}, then close 1000.

Errors: {"type": "error", "code": ..., "detail": "..."} then close with 4000 + the HTTP
status the same failure has on the REST routes (4401, 4403, 4422, 4429, 4502, 4503).
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from aibroker.auth import project_by_key
from aibroker.config import get_settings
from aibroker.providers.catalog import UnknownModel, resolve_pin
from aibroker.providers.gemini_tts import is_replicated_voice
from aibroker.providers.openai_live import MODEL as OPENAI_LIVE_MODEL
from aibroker.providers.openai_live import VOICE as OPENAI_LIVE_VOICE
from aibroker.providers.openai_live import VOICES as OPENAI_LIVE_VOICES
from aibroker.routes.proxy import SPEECH_VOICES
from aibroker.routing import scope_for
from aibroker.routing.chains import live_pin_providers
from aibroker.routing.key_tier import KeyTier, paid_lane
from aibroker.services.agent_attribution import observe_live
from aibroker.services.live_service import LiveFailed, LiveRequest, run_live
from aibroker.services.request_cap import RequestCapExhausted, admit_request

log = logging.getLogger(__name__)

router = APIRouter(tags=["live"])

LIVE_SYSTEM_MAX_CHARS = 60_000
LIVE_MAX_TOOLS = 16


class LiveTool(BaseModel):
    """One function the model may call during the call (Gemini functionDeclarations)."""
    name: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")
    description: str = Field("", max_length=1000)
    parameters: dict[str, Any] = Field(default_factory=lambda: {"type": "object",
                                                                 "properties": {}})


class LiveStart(BaseModel):
    type: str = Field(pattern="^start$")
    voice: str = "Kore"
    system: str = Field("", max_length=LIVE_SYSTEM_MAX_CHARS)
    language: str | None = Field(None, max_length=16, description="BCP-47, e.g. ru-RU")
    greeting: str | None = Field(None, max_length=2000)
    model: str | None = None
    workflow: str | None = Field(None, max_length=120)
    max_seconds: float | None = Field(None, gt=0)
    # docs/api.md "Key tier": live runs on paid keys only, so "free" is refused (422).
    key_tier: KeyTier = "auto"
    tools: list[LiveTool] = Field(default_factory=list, max_length=LIVE_MAX_TOOLS)
    video: bool = False

    @field_validator("tools")
    @classmethod
    def _unique_tool_names(_cls, v: list[LiveTool]) -> list[LiveTool]:
        names = [t.name for t in v]
        if len(set(names)) != len(names):
            raise ValueError("tool names must be unique")
        return v

    @field_validator("key_tier")
    @classmethod
    def _paid_lane_tier(_cls, v: str) -> str:
        return paid_lane(v, "live")

    @model_validator(mode="after")
    def _known_voice(self) -> LiveStart:
        v = self.voice
        if self.model in (OPENAI_LIVE_MODEL, OPENAI_LIVE_MODEL.split("/", 1)[1]):
            if "voice" not in self.model_fields_set:
                self.voice = OPENAI_LIVE_VOICE
            if self.voice not in OPENAI_LIVE_VOICES:
                raise ValueError(f"unknown OpenAI Live voice {self.voice!r}")
            if self.tools or self.greeting:
                raise ValueError("OpenAI Live audio does not support Gemini function tools or typed greeting")
            return self
        if self.video:
            raise ValueError("video input requires an explicit OpenAI GPT-Live-1.2 model")
        if is_replicated_voice(v):     # Google: replicated voices on Live need paid tier 3
            raise ValueError(f"replicated voice {v!r} is not served on live; use a prebuilt one")
        if v not in SPEECH_VOICES:
            raise ValueError(f"unknown voice {v!r}")
        return self


class _Refused(Exception):
    def __init__(self, code: int, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


class SocketClient:
    """LiveClient over a Starlette WebSocket."""

    def __init__(self, ws: WebSocket) -> None:
        self.ws = ws

    async def receive(self) -> bytes | dict[str, Any] | None:
        try:
            message = await self.ws.receive()
        except (WebSocketDisconnect, RuntimeError):
            return None
        if message.get("type") == "websocket.disconnect":
            return None
        if message.get("bytes") is not None:
            return message["bytes"]
        try:
            data = json.loads(message.get("text") or "")
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    async def send_audio(self, pcm: bytes) -> None:
        await self.ws.send_bytes(pcm)

    async def send_event(self, event: dict[str, Any]) -> None:
        await self.ws.send_text(json.dumps(event, ensure_ascii=False))


async def _read_start(client: SocketClient) -> LiveStart:
    try:
        first = await asyncio.wait_for(client.receive(), get_settings().LIVE_START_TIMEOUT_S)
    except TimeoutError as e:
        raise _Refused(408, "no start message") from e
    if not isinstance(first, dict):
        raise _Refused(422, "the first message must be a JSON start message")
    try:
        start = LiveStart.model_validate(first)
    except ValidationError as e:
        raise _Refused(422, e.errors(include_url=False, include_context=False)[0]["msg"]) from e
    if start.model:
        try:
            resolve_pin(start.model, "live", live_pin_providers())
        except UnknownModel as e:
            raise _Refused(400, str(e)) from e
    return start


@router.websocket("/live")
async def live_endpoint(ws: WebSocket) -> None:
    await ws.accept()
    client = SocketClient(ws)
    try:
        key = ws.headers.get("x-project-key")
        project = await project_by_key(key) if key else None
        if project is None:
            raise _Refused(401, "X-Project-Key required" if not key else "Invalid project key")
        if scope_for("live") not in (project.allowed_scopes or []):
            raise _Refused(403, "project lacks scope: llm:live")
        start = await _read_start(client)
        observe_live(project, ws.headers, start.workflow)
        try:
            await admit_request(project)
        except RequestCapExhausted as e:
            raise _Refused(429, str(e)) from e
        try:
            outcome = await run_live(project=project, client=client, req=LiveRequest(
                voice=start.voice, system=start.system, language=start.language,
                model=start.model, workflow=start.workflow, greeting=start.greeting,
                max_seconds=start.max_seconds,
                tools=[t.model_dump() for t in start.tools] or None, video=start.video))
        except LiveFailed as e:
            raise _Refused(502, f"live failed: {e}") from e
        if outcome is None:
            raise _Refused(503, "no paid key carries llm:live for the selected model"
                           if start.model in (OPENAI_LIVE_MODEL, OPENAI_LIVE_MODEL.split("/", 1)[1])
                           else "no paid gemini key carries llm:live")
    except _Refused as r:
        await _close(ws, {"type": "error", "code": r.code, "detail": r.detail}, 4000 + r.code)
        return
    await _close(ws, {
        "type": "done", "transcript": outcome.transcript, "model": outcome.model,
        "voice": outcome.voice, "duration_s": outcome.duration_s,
        "tokens_in": outcome.tokens_in, "tokens_out": outcome.tokens_out,
        "cost_usd": outcome.cost_usd, "key_label": outcome.key_label,
        "request_id": outcome.request_id, "end_reason": outcome.end_reason,
        **({"usage_finalized": outcome.usage_finalized}
           if getattr(outcome, "usage_finalized", None) is not None else {}),
        **({"media": outcome.media} if getattr(outcome, "media", None) is not None else {}),
    }, 1000)


async def _close(ws: WebSocket, event: dict[str, Any], code: int) -> None:
    """Best effort: the caller may already be gone (a hang-up is a normal end)."""
    try:
        await ws.send_text(json.dumps(event, ensure_ascii=False))
        await ws.close(code=code)
    except (WebSocketDisconnect, RuntimeError):
        log.debug("live socket already closed")
