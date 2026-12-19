"""ElevenLabs text-to-speech via POST /v1/text-to-speech/{voice_id}.

Auth is the `xi-api-key` header. The reply body is the audio itself (MP3, 44.1 kHz,
128 kbit/s). ElevenLabs bills characters, so the call books `len(text)` as input
units priced per million characters (provider_specs/elevenlabs.py). The response
reports no billed count, so the local count is the honest estimate.
"""
from __future__ import annotations

import re
import time
from typing import Any

import httpx

from aibroker.config import get_settings
from aibroker.providers.litellm_client import _bounded
from aibroker.providers.registry import model_spec

_URL = "https://api.elevenlabs.io/v1/text-to-speech/{voice}"
OUTPUT_FORMAT = "mp3_44100_128"
_MP3_BYTES_PER_S = 128_000 / 8
VOICE_PREFIX = "elevenlabs:"
ELEVENLABS_VOICE = re.compile(r"elevenlabs:[A-Za-z0-9]{20}")
_MAX_AUDIO_BYTES = 50 * 1024 * 1024
# A refusal before synthesis is not billed; 408/409/5xx may have been.
_UNBILLED_STATUSES = frozenset({400, 401, 402, 403, 404, 413, 422, 429})


def is_elevenlabs_voice(voice: str) -> bool:
    """`elevenlabs:<voice_id>`: a voice of the ElevenLabs library, never a Gemini name."""
    return bool(ELEVENLABS_VOICE.fullmatch(voice))


def voice_id(voice: str) -> str:
    """The ElevenLabs voice for a request voice. A Gemini name falls back to the default."""
    if is_elevenlabs_voice(voice):
        return voice.removeprefix(VOICE_PREFIX)
    return get_settings().ELEVENLABS_DEFAULT_VOICE_ID


def elevenlabs_cost(model: str, characters: int) -> float:
    spec = model_spec(model)
    if spec is None or spec.input_usd_per_mtok is None:
        return 0.0
    return characters * spec.input_usd_per_mtok / 1e6


def estimate_elevenlabs_cost(model: str, text: str) -> float:
    """Reservation before the call: the exact character count is known up front."""
    return elevenlabs_cost(model, len(text))


def _http_error(status: int, body: str) -> RuntimeError:
    error = RuntimeError(f"elevenlabs-tts {status}: {body[:200]}")
    error.status_code = status
    error.unbilled_rejection = status in _UNBILLED_STATUSES
    return error


async def _post(url: str, api_key: str, body: dict[str, Any],
                timeout: float) -> httpx.Response:  # pragma: no cover — thin network I/O
    async with (
        httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client,
        client.stream("POST", url, json=body, params={"output_format": OUTPUT_FORMAT},
                      headers={"xi-api-key": api_key, "accept": "audio/mpeg"}) as response,
    ):
        raw = bytearray()
        async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
            if len(raw) + len(chunk) > _MAX_AUDIO_BYTES:
                raise ValueError("speech response exceeds byte limit")
            raw.extend(chunk)
        return httpx.Response(response.status_code, content=bytes(raw),
                              headers={"content-type": response.headers.get("content-type", "")})


class ElevenLabsTtsTransport:
    """SpeechTransport for ElevenLabs models (`elevenlabs/<model_id>`). `style` has no
    ElevenLabs field and is not sent: it would be read aloud as text."""

    async def synthesize(self, *, model: str, text: str, voice: str, style: str | None,
                         api_key: str) -> tuple[bytes, dict[str, Any]]:
        name = model.split("/", 1)[1]
        timeout = get_settings().ELEVENLABS_TTS_TIMEOUT_S
        t0 = time.time()
        try:
            resp = await _bounded(_post(_URL.format(voice=voice_id(voice)), api_key,
                                        {"text": text, "model_id": name}, timeout),
                                  timeout, f"elevenlabs-tts {name}")
        except httpx.TimeoutException as e:
            raise TimeoutError(f"elevenlabs-tts timeout: {e}") from e
        except httpx.HTTPError as e:
            raise RuntimeError(f"elevenlabs-tts unreachable: {e}") from e
        if not 200 <= resp.status_code < 300:
            raise _http_error(resp.status_code, resp.text)
        audio = resp.content
        if not audio or not resp.headers.get("content-type", "").startswith("audio/"):
            raise RuntimeError("elevenlabs-tts returned no audio")
        return audio, {
            "model": model, "model_served": name, "mime_type": "audio/mpeg",
            "tokens_in": len(text), "tokens_out": 0,
            "cost_usd": elevenlabs_cost(model, len(text)),
            "audio_s": round(len(audio) / _MP3_BYTES_PER_S, 1),
            "latency_ms": int((time.time() - t0) * 1000),
        }
