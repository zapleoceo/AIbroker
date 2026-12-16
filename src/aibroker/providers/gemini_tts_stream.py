"""Streaming Gemini text-to-speech: `streamGenerateContent?alt=sse`.

The same TTS models, voices (prebuilt or a replicated `voice_…`) and request body as
`gemini_tts.synthesize_via_gemini`, but the audio arrives in many small parts while it
is generated: each server-sent event carries `inlineData` with raw PCM (24 kHz mono
16-bit, no WAV header). Every part goes to `sink` as soon as it is decoded, so the
caller can play the first words ~0.4 s after the request (live-measured 2026-12-13 on
our paid key: first audio 0.37-0.45 s on flash-lite-tts, 0.54-0.62 s on flash-tts, a
replicated voice included) instead of waiting 2-3 s for the whole phrase.

The sink may raise `StopStream` (the caller hung up): the stream is closed at once, so
Google stops generating, and what it already produced is still returned for booking.

Cost is the same per-token list price (`tts_cost`) from the last event's
`usageMetadata`; a stream that never reports audio tokens (or was stopped before its
last event) is billed by the audio it produced (25 audio tokens per second), never as
free. A stream that ends without any audio books the usage Google reported, if any. Errors carry only Google's status, reason, quota id, limit and retry delay —
never the provider's own message text (`error_text`).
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
from aibroker.providers.provider_errors import with_billed_usage

STREAM_URL = ("https://generativelanguage.googleapis.com/v1beta/models/"
              "{name}:streamGenerateContent?alt=sse")
PCM_RATE_HZ = 24_000
PCM_BYTES_PER_S = PCM_RATE_HZ * 2
PCM_MIME = f"audio/l16;rate={PCM_RATE_HZ};channels=1"
FIELD_CHARS = 80            # one identifier from the error body (status, reason, quota id)

Sink = Callable[[bytes], Awaitable[None]]


class StopStream(Exception):  # noqa: N818 — a signal, not an error
    """Raised by a sink: nobody listens any more, stop generating."""


def _field(value: Any) -> str:
    return "".join(ch for ch in str(value) if ch.isalnum() or ch in "-_.")[:FIELD_CHARS]


def error_text(status: int, body: str, what: str = "gemini-tts") -> str:
    """`<what> error code <status>: STATUS reason=… quotaId=… limit=… retryDelay=…`.

    Identifiers only, never Google's message: the text reaches logs and usage rows. The
    reason of a bad credential (`API_KEY_INVALID`…) adds `invalid api key`, so the shared
    classifier sees an auth failure and the key is taken out as on every other lane."""
    head = f"{what} error code {int(status)}"
    try:
        error = json.loads(body).get("error") or {}
    except (ValueError, AttributeError):
        return head
    found = [_field(error.get("status") or "")]
    for detail in error.get("details") or []:
        if not isinstance(detail, dict):
            continue
        if detail.get("reason"):
            found.append(f"reason={_field(detail['reason'])}")
            if "API_KEY" in str(detail["reason"]).upper():
                found.append("invalid api key")
        for violation in detail.get("violations") or []:
            found.append(f"quotaId={_field(violation.get('quotaId'))} "
                         f"limit={_field(violation.get('quotaValue'))}")
        if detail.get("retryDelay"):
            found.append(f"retryDelay={_field(detail['retryDelay'])}")
    return f"{head}: " + " ".join(f for f in found if f)


def audio_parts(event: dict[str, Any]) -> list[bytes]:
    """The PCM parts of one server-sent event, in order."""
    parts = ((event.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
    return [base64.b64decode(p["inlineData"].get("data") or "")
            for p in parts if isinstance(p, dict) and p.get("inlineData")]


def stream_meta(model: str, usage: dict[str, Any], served: str | None, audio_bytes: int,
                latency_ms: int, first_audio_ms: int | None) -> dict[str, Any]:
    """The usage of one finished (or stopped) stream. Audio tokens missing from
    `usageMetadata` are counted from the audio produced, so a stream is never free."""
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


class _Progress:
    def __init__(self) -> None:
        self.t0 = time.monotonic()
        self.usage: dict[str, Any] = {}
        self.served: str | None = None
        self.total = 0
        self.first_ms: int | None = None

    def part(self, chunk: bytes) -> None:
        if self.first_ms is None:
            self.first_ms = int((time.monotonic() - self.t0) * 1000)
        self.total += len(chunk)        # produced (billed by Google) whether or not delivered


async def _read_stream(url: str, api_key: str, body: dict[str, Any], timeout: float,
                       sink: Sink, progress: _Progress) -> None:
    async with (
        httpx.AsyncClient(timeout=timeout) as client,
        client.stream("POST", url, json=body, headers={"x-goog-api-key": api_key}) as response,
    ):
        if not 200 <= response.status_code < 300:
            text = (await response.aread()).decode(errors="replace")
            raise RuntimeError(error_text(response.status_code, text))
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            event = json.loads(line[5:])
            progress.usage = event.get("usageMetadata") or progress.usage
            progress.served = event.get("modelVersion") or progress.served
            for chunk in audio_parts(event):
                if chunk:
                    progress.part(chunk)
                    await sink(chunk)       # StopStream leaves the `async with`: closed


async def stream_via_gemini(*, model: str, text: str, voice: str, style: str | None,
                            api_key: str, sink: Sink) -> tuple[None, dict[str, Any]]:
    """Text → PCM parts into `sink`; returns (None, meta) like the other transports.
    A stream without audio raises so the key walk can move on (nothing reached the
    caller); a stream the sink stopped returns the usage of what was produced."""
    name = model.split("/", 1)[1]
    timeout = get_settings().GEMINI_TTS_TIMEOUT_S
    progress = _Progress()
    try:
        await _bounded(
            _read_stream(STREAM_URL.format(name=name), api_key, tts_body(text, voice, style),
                         timeout, sink, progress),
            timeout, f"gemini-tts stream {name}")
    except StopStream:
        pass
    except httpx.TimeoutException as e:
        raise TimeoutError(f"gemini-tts timeout ({type(e).__name__})") from e
    except httpx.HTTPError as e:
        raise RuntimeError(f"gemini-tts unreachable ({type(e).__name__})") from e
    latency_ms = int((time.monotonic() - progress.t0) * 1000)
    meta = stream_meta(model, progress.usage, progress.served, progress.total,
                       latency_ms, progress.first_ms)
    if progress.total == 0:
        # With no audio the meta holds only what Google counted.
        raise with_billed_usage(RuntimeError("gemini-tts stream returned no audio"), meta)
    return None, meta
