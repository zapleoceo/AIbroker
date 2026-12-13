"""Streaming Gemini text-to-speech: `streamGenerateContent?alt=sse`.

The same TTS models, voices (prebuilt or a replicated `voice_…`) and request body as
`gemini_tts.synthesize_via_gemini`, but the audio arrives in many small parts while it
is generated: each server-sent event carries `inlineData` with raw PCM (24 kHz mono
16-bit, no WAV header). Every part goes to `sink` as soon as it is decoded, so the
caller can play the first words ~0.4 s after the request (live-measured 2026-12-13 on
our paid key: first audio 0.37-0.45 s on flash-lite-tts, 0.54-0.62 s on flash-tts, a
replicated voice included) instead of waiting 2-3 s for the whole phrase.

Cost is the same per-token list price (`tts_cost`) from the last event's
`usageMetadata`; a stream that never reports audio tokens is billed by the audio it
delivered (25 audio tokens per second), never as free.
"""
from __future__ import annotations

import base64
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from aibroker.config import get_settings
from aibroker.providers.gemini_tts import GEMINI_AUDIO_OUT_TOKENS_PER_S, tts_body, tts_cost
from aibroker.providers.litellm_client import _bounded
from aibroker.providers.model_identity import served_model

STREAM_URL = ("https://generativelanguage.googleapis.com/v1beta/models/"
              "{name}:streamGenerateContent?alt=sse")
PCM_RATE_HZ = 24_000
PCM_BYTES_PER_S = PCM_RATE_HZ * 2
PCM_MIME = f"audio/l16;rate={PCM_RATE_HZ};channels=1"
ERROR_BODY_CHARS = 200

Sink = Callable[[bytes], Awaitable[None]]


def error_text(status: int, body: str) -> str:
    """`gemini-tts <status>: …` with Google's quota id and retry delay up front when the
    body has them (a 429 names the exhausted quota only deep in its details)."""
    try:
        error = json.loads(body).get("error") or {}
    except (ValueError, AttributeError):
        return f"gemini-tts {status}: {body[:ERROR_BODY_CHARS]}"
    found = [str(error.get("status") or "")]
    for detail in error.get("details") or []:
        for violation in detail.get("violations") or []:
            found.append(f"quotaId={violation.get('quotaId')} limit={violation.get('quotaValue')}")
        if detail.get("retryDelay"):
            found.append(f"retryDelay={detail['retryDelay']}")
    found.append(str(error.get("message") or ""))
    return f"gemini-tts {status}: " + " ".join(f for f in found if f)[:ERROR_BODY_CHARS]


def audio_parts(event: dict[str, Any]) -> list[bytes]:
    """The PCM parts of one server-sent event, in order."""
    parts = ((event.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
    return [base64.b64decode(p["inlineData"].get("data") or "")
            for p in parts if isinstance(p, dict) and p.get("inlineData")]


def stream_meta(model: str, usage: dict[str, Any], served: str | None, audio_bytes: int,
                latency_ms: int, first_audio_ms: int | None) -> dict[str, Any]:
    """The usage of one finished stream. Audio tokens missing from `usageMetadata` are
    counted from the audio delivered, so a stream is never booked as free."""
    audio_s = audio_bytes / PCM_BYTES_PER_S
    tokens_in = int(usage.get("promptTokenCount") or 0)
    tokens_out = int(usage.get("candidatesTokenCount") or 0) or round(
        audio_s * GEMINI_AUDIO_OUT_TOKENS_PER_S)
    return {
        "model": model, "model_served": served_model(model, served), "mime_type": PCM_MIME,
        "tokens_in": tokens_in, "tokens_out": tokens_out,
        "cost_usd": tts_cost(model, tokens_in, tokens_out),
        "audio_s": round(audio_s, 2), "latency_ms": latency_ms,
        "first_audio_ms": first_audio_ms,
    }


async def _read_stream(url: str, api_key: str, body: dict[str, Any], timeout: float,
                       sink: Sink) -> tuple[dict[str, Any], str | None, int, int | None]:
    t0 = time.monotonic()
    usage: dict[str, Any] = {}
    served: str | None = None
    total, first_ms = 0, None
    async with (
        httpx.AsyncClient(timeout=timeout) as client,
        client.stream("POST", url, json=body, headers={"x-goog-api-key": api_key}) as response,
    ):
        if response.status_code >= 400:
            text = (await response.aread()).decode(errors="replace")
            raise RuntimeError(error_text(response.status_code, text))
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            event = json.loads(line[5:])
            usage = event.get("usageMetadata") or usage
            served = event.get("modelVersion") or served
            for chunk in audio_parts(event):
                if not chunk:
                    continue
                if first_ms is None:
                    first_ms = int((time.monotonic() - t0) * 1000)
                total += len(chunk)
                await sink(chunk)
    return usage, served, total, first_ms


async def stream_via_gemini(*, model: str, text: str, voice: str, style: str | None,
                            api_key: str, sink: Sink) -> tuple[None, dict[str, Any]]:
    """Text → PCM parts into `sink`; returns (None, meta) like the other transports.
    Errors carry the HTTP status + body text so classify_provider_error works; a stream
    without audio raises so the key walk can move on (nothing reached the caller)."""
    name = model.split("/", 1)[1]
    timeout = get_settings().GEMINI_TTS_TIMEOUT_S
    t0 = time.monotonic()
    try:
        usage, served, total, first_ms = await _bounded(
            _read_stream(STREAM_URL.format(name=name), api_key, tts_body(text, voice, style),
                         timeout, sink),
            timeout, f"gemini-tts stream {name}")
    except httpx.TimeoutException as e:
        raise TimeoutError(f"gemini-tts timeout: {e}") from e
    except httpx.HTTPError as e:
        raise RuntimeError(f"gemini-tts unreachable: {e}") from e
    if total == 0:
        raise RuntimeError("gemini-tts stream returned no audio")
    latency_ms = int((time.monotonic() - t0) * 1000)
    return None, stream_meta(model, usage, served, total, latency_ms, first_ms)
