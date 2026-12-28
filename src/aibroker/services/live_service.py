"""Real-time speech-to-speech (`live` capability, WebSocket /v1/live).

A phone call between a caller (the client project relays its microphone) and a
Gemini Live voice. Same money rules as /v1/speech: PAID gemini keys carrying
`llm:live` only, the project and key caps apply. The whole session is ONE
key attempt (services/attempt.py): the reservation covers the longest allowed
session, the booked cost is what Google reports during it, completed with the
audio counted locally (a turn cut off by the end of the call is never reported).

Key rotation happens only while connecting: once the session is set up, the
caller's audio has gone to that key, so a later upstream failure ends the call
(booked with the usage so far) instead of silently moving to another key.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from aibroker.config import get_settings
from aibroker.db.models import ProjectRow
from aibroker.providers.catalog import resolve_pin
from aibroker.providers.gemini_live import (
    INPUT_RATE_HZ,
    OUTPUT_RATE_HZ,
    LiveEvent,
    estimate_live_cost,
    live_cost,
)
from aibroker.providers.live_camera import CameraInputError, CameraIssue
from aibroker.providers.openai_live import MODEL as OPENAI_LIVE_MODEL
from aibroker.providers.openai_live import RATE_HZ as OPENAI_LIVE_RATE
from aibroker.providers.openai_live import reserve_cost as reserve_openai_live_cost
from aibroker.providers.provider_errors import with_billed_usage
from aibroker.providers.registry import model_for
from aibroker.providers.transport import open_live
from aibroker.routing import chain_for, pick_and_reserve, scope_for
from aibroker.routing.chains import live_pin_providers
from aibroker.services.attempt import Attempt, Flow, run_attempt
from aibroker.services.llm_service import _failure_text, _max_keys
from aibroker.telemetry import audit
from aibroker.telemetry.audit import LIVE_VIDEO_ENDED

log = logging.getLogger(__name__)

CAPABILITY = "live"
CallerCommand = Literal["receive", "audio", "text", "tool_result", "video_frame", "video_stop"]


class LiveFailed(Exception):
    """Every paid key failed to open a session (route closes with 4502)."""


@dataclass(frozen=True)
class LiveRequest:
    voice: str
    system: str
    language: str | None = None
    model: str | None = None
    workflow: str | None = None
    greeting: str | None = None          # typed first user turn: the model speaks first
    max_seconds: float | None = None     # capped by LIVE_MAX_SESSION_S
    # Function declarations ({name, description, parameters}) the caller answers over
    # the socket: tool_call -> caller, tool_cancel -> caller, tool_result <- caller.
    tools: list[dict[str, Any]] | None = None
    video: bool = False  # OpenAI only; Broker-owned upstream WebRTC peer


class LiveClient(Protocol):
    """The caller side of the call (the route's WebSocket)."""

    async def receive(self) -> bytes | dict[str, Any] | None:
        """PCM bytes, a control message, or None once the caller hung up."""
    async def send_audio(self, _pcm: bytes) -> None: ...
    async def send_event(self, event: dict[str, Any]) -> None: ...


@dataclass
class Transcript:
    """Who said what, consecutive fragments of one speaker merged."""
    turns: list[dict[str, str]] = field(default_factory=list)

    def add(self, role: str, text: str) -> None:
        if self.turns and self.turns[-1]["role"] == role:
            self.turns[-1]["text"] += text
        else:
            self.turns.append({"role": role, "text": text})

    def cleaned(self) -> list[dict[str, str]]:
        return [{"role": t["role"], "text": " ".join(t["text"].split())}
                for t in self.turns if t["text"].strip()]


@dataclass
class LiveOutcome:
    transcript: list[dict[str, str]]
    provider: str
    model: str
    voice: str
    duration_s: float
    tokens_in: int
    tokens_out: int
    cost_usd: float
    key_label: str
    request_id: int
    end_reason: str
    usage_finalized: bool | None = None
    media: dict[str, str | int] | None = None


@dataclass
class LiveMedia:
    """Counters at the Broker's client boundary, with no media retained."""

    audio_bytes_in: int = 0
    audio_bytes_out: int = 0
    video_frames_in: int = 0
    video_frames_rejected: int = 0
    video_stop_timeouts: int = 0
    last_camera_issue: CameraIssue | None = None
    caller_command: CallerCommand = "receive"

    def summary(self, end_reason: str) -> dict[str, str | int]:
        result: dict[str, str | int] = {
            "end_reason": end_reason,
            "audio_bytes_in": self.audio_bytes_in,
            "audio_bytes_out": self.audio_bytes_out,
            "video_frames_in": self.video_frames_in,
        }
        if self.video_frames_rejected:
            result["video_frames_rejected"] = self.video_frames_rejected
        if self.video_stop_timeouts:
            result["video_stop_timeouts"] = self.video_stop_timeouts
        if self.last_camera_issue is not None:
            result["last_camera_issue"] = self.last_camera_issue
        if end_reason == "caller_error":
            result["failed_command"] = self.caller_command
        return result


_ROLE_OF = {"input_text": "user", "output_text": "assistant"}


async def _pump_upstream(session: Any, client: LiveClient, transcript: Transcript,
                         media: LiveMedia | None) -> str:
    async for event in session.events():
        await _forward(event, client, transcript)
        if media is not None and event.kind == "audio":
            media.audio_bytes_out += len(event.audio)
        if event.kind == "go_away":
            return "upstream_go_away"
    return "upstream_closed"


async def _forward(event: LiveEvent, client: LiveClient, transcript: Transcript) -> None:
    if event.kind == "audio":
        await client.send_audio(event.audio)
    elif event.kind in _ROLE_OF:
        transcript.add(_ROLE_OF[event.kind], event.text)
        await client.send_event({"type": "transcript", "role": _ROLE_OF[event.kind],
                                 "text": event.text})
    elif event.kind in ("interrupted", "turn_complete"):
        await client.send_event({"type": event.kind})
    elif event.kind == "tool_call":
        await client.send_event({"type": "tool_call", "id": event.tool_id,
                                 "name": event.name, "args": event.args})
    elif event.kind == "delegation_required":
        await client.send_event({"type": "delegation_required", "id": event.tool_id})
    elif event.kind == "tool_cancel":
        await client.send_event({"type": "tool_cancel", "id": event.tool_id})


async def _pump_client(session: Any, client: LiveClient, media: LiveMedia | None) -> str:
    while True:
        if media is not None:
            media.caller_command = "receive"
        message = await client.receive()
        if message is None:
            return "caller_hung_up"
        if isinstance(message, bytes):
            if message:
                if media is not None:
                    media.caller_command = "audio"
                await session.send_audio(message)
                if media is not None:
                    media.audio_bytes_in += len(message)
            continue
        command = message.get("type")
        if command == "end":
            return "caller_ended"
        if media is not None and command in ("text", "tool_result", "video_frame", "video_stop"):
            media.caller_command = command
        if command == "text" and str(message.get("text") or "").strip():
            await session.send_text(str(message["text"]))
        elif command == "tool_result" and message.get("id"):
            await session.send_tool_result(str(message["id"]), str(message.get("result") or ""))
        elif command == "video_frame":
            if not hasattr(session, "send_video"):
                raise ValueError("video input not negotiated")
            try:
                payload = message.get("jpeg")
                if not isinstance(payload, str):
                    raise CameraInputError("invalid_base64")
                await session.send_video(payload)
            except CameraInputError as exc:
                if media is not None:
                    media.video_frames_rejected += 1
                    media.last_camera_issue = exc.code
            else:
                if media is not None:
                    media.video_frames_in += 1
        elif command == "video_stop":
            if not hasattr(session, "stop_video"):
                raise ValueError("video input not negotiated")
            try:
                await session.stop_video()
            except CameraInputError as exc:
                if media is not None:
                    media.video_stop_timeouts += 1
                    media.last_camera_issue = exc.code


async def relay(session: Any, client: LiveClient, *, max_seconds: float,
                media: LiveMedia | None = None) -> tuple[Transcript, str]:
    """Carry audio both ways until either side stops or the time is up. Never raises
    for an upstream / caller failure: the session already cost money and must be
    booked, so a failure is only an end reason."""
    transcript = Transcript()
    upstream = asyncio.ensure_future(_pump_upstream(session, client, transcript, media))
    caller = asyncio.ensure_future(_pump_client(session, client, media))
    reason = "time_limit"
    try:
        done, _ = await asyncio.wait({upstream, caller}, timeout=max_seconds,
                                     return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            if task.exception() is not None:
                log.warning("live relay ended on %s", type(task.exception()).__name__)
                reason = "upstream_error" if task is upstream else "caller_error"
            else:
                reason = task.result()
            break
    finally:
        for task in (upstream, caller):
            task.cancel()
        for task in (upstream, caller):
            with contextlib.suppress(BaseException):
                await task
        await session.close()
    return transcript, reason


async def _greet(session: Any, client: LiveClient, ready: dict[str, Any],
                 greeting: str | None) -> bool:
    """`ready` to the caller, then the greeting upstream. False (session closed) when
    the caller is already gone: the key did its job, so this must not reach the key
    error path. An upstream failure raises, with the session closed. A failing close
    is only logged: it must not change either outcome."""
    greeted = False
    try:
        try:
            await client.send_event(ready)
        except Exception as e:  # noqa: BLE001 — whatever the caller's socket raises
            log.warning("live caller gone before ready: %s", type(e).__name__)
            return False
        if greeting and greeting.strip():
            await session.send_text(greeting)
        greeted = True
    finally:
        if not greeted:            # relay, which closes it, is never reached
            try:
                await session.close()
            except Exception as e:  # noqa: BLE001
                log.warning("live session close failed: %s", type(e).__name__)
    return True


def _session_call(req: LiveRequest, model: str, client: LiveClient, max_seconds: float,
                  ) -> Callable[[str], Awaitable[tuple[Any, dict[str, Any]]]]:
    async def call(plain: str) -> tuple[Any, dict[str, Any]]:
        if req.video:
            from aibroker.providers.openai_live_webrtc import connect_openai_webrtc

            session = await connect_openai_webrtc(voice=req.voice, system=req.system,
                                                  language=req.language, api_key=plain,
                                                  timeout=get_settings().LIVE_CONNECT_TIMEOUT_S)
        else:
            session = await open_live(model=model, voice=req.voice, system=req.system,
                                      language=req.language, api_key=plain,
                                      timeout=get_settings().LIVE_CONNECT_TIMEOUT_S,
                                      tools=req.tools or None)
        ready = {"type": "ready", "model": model, "voice": req.voice,
                 "input_rate_hz": OPENAI_LIVE_RATE if model == OPENAI_LIVE_MODEL else INPUT_RATE_HZ,
                 "output_rate_hz": OUTPUT_RATE_HZ,
                 "max_seconds": max_seconds}
        if req.video:
            ready["video_input"] = "jpeg"
        media = LiveMedia() if req.video else None
        t0 = time.monotonic()
        try:
            answered = await _greet(session, client, ready, req.greeting)
            if answered:
                transcript, reason = await relay(session, client, max_seconds=max_seconds,
                                                 media=media)
            else:
                transcript, reason = Transcript(), "caller_hung_up"
        except asyncio.CancelledError as exc:
            if model == OPENAI_LIVE_MODEL:
                exc.may_still_bill = True  # type: ignore[attr-defined]
                await session.close()
            raise
        except Exception as exc:
            if model == OPENAI_LIVE_MODEL:
                await session.close()
                raise with_billed_usage(RuntimeError("OpenAI Live session failed"), {
                    "model": model, "tokens_in": 0, "tokens_out": 0,
                    "cost_usd": session.billed_cost(),
                }) from exc
            raise
        duration = time.monotonic() - t0
        usage = session.billed_usage()
        finalized = session.finalized if model == OPENAI_LIVE_MODEL else None
        media_summary = media.summary(reason) if media is not None else None
        if finalized is False:
            reason = "upstream_finalization_unconfirmed"
        return (transcript, reason), {
            "model": model, "model_served": session.model_served,
            "tokens_in": usage.tokens_in, "tokens_out": usage.tokens_out,
            "cost_usd": session.billed_cost() if model == OPENAI_LIVE_MODEL else live_cost(model, usage),
            "usage_finalized": finalized,
            "media": media_summary,
            "latency_ms": int(duration * 1000), "duration_s": round(duration, 1),
        }
    return call


async def run_live(*, project: ProjectRow, req: LiveRequest,
                   client: LiveClient) -> LiveOutcome | None:
    """One call. None → no paid key carries llm:live (route: 4503); LiveFailed →
    no key could open a session (4502)."""
    provider = chain_for(CAPABILITY)[0]
    if req.model:
        target = resolve_pin(req.model, CAPABILITY, live_pin_providers())[0]
        provider, model = target.provider, target.model
    else:
        model = model_for(provider, CAPABILITY)
    if not model:
        return None
    if req.video and model != OPENAI_LIVE_MODEL:
        raise LiveFailed("video input requires the explicit OpenAI GPT-Live model")
    settings = get_settings()
    ceiling = settings.LIVE_MAX_SESSION_S
    max_seconds = min(req.max_seconds or ceiling, ceiling)
    conservative = settings.CONSERVATIVE_RESERVATIONS
    if model == OPENAI_LIVE_MODEL:
        hold_usd = reserve_openai_live_cost(max_seconds, settings.LIVE_CONNECT_TIMEOUT_S, video=req.video)
    else:
        hold_usd = estimate_live_cost(model, max_seconds,
                                      system=req.system if conservative else "",
                                      tools=req.tools if conservative else None)
    any_key_seen = False
    last_error: str | None = None
    for _ in range(_max_keys(provider)):
        key = await pick_and_reserve(provider, scope=scope_for(CAPABILITY),
                                      require_tier="paid", project_id=project.id,
                                      models=[model])
        if key is None:
            break
        any_key_seen = True
        res = await run_attempt(Attempt(
            key=key, project=project, provider=provider, model=model,
            capability=CAPABILITY, workflow=req.workflow,
            estimated_cost=hold_usd,
            call=_session_call(req, model, client, max_seconds),
            cap_flow=Flow.NEXT_KEY, pinned_model=req.model, note_affinity=False,
        ))
        if res.flow is Flow.SUCCESS:
            (transcript, reason), meta = res.payload, res.meta
            outcome = LiveOutcome(
                transcript=transcript.cleaned(), provider=provider, model=model,
                voice=req.voice, duration_s=meta["duration_s"],
                tokens_in=meta["tokens_in"], tokens_out=meta["tokens_out"],
                cost_usd=meta["cost_usd"], key_label=key.label,
                request_id=res.usage_id or 0, end_reason=reason,
                usage_finalized=meta.get("usage_finalized"),
                media=meta.get("media"),
            )
            if outcome.media is not None:
                try:
                    async with asyncio.timeout(1):
                        await audit(actor=f"project:{project.name}", action=LIVE_VIDEO_ENDED,
                                    target=f"usage:{outcome.request_id}", metadata={
                                        **outcome.media, "usage_finalized": outcome.usage_finalized,
                                    })
                except TimeoutError:
                    log.warning("live video audit timed out for usage row %s", outcome.request_id)
            return outcome
        last_error = _failure_text(res)
        if res.flow is Flow.BUDGET_EXHAUSTED or model == OPENAI_LIVE_MODEL:
            raise LiveFailed(last_error)
    if not any_key_seen:
        return None
    raise LiveFailed(last_error or "all keys failed")
