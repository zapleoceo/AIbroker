"""ElevenLabs unary speech using the caller's explicit voice and existing key pool."""
from __future__ import annotations

import asyncio
import io
import re
import time
import wave
from typing import Any

import httpx

from aibroker.providers.cost import character_cost
from aibroker.providers.provider_errors import with_billed_usage
from aibroker.providers.provider_specs.elevenlabs import BASE_URL, MODEL

_VOICE = re.compile(r"[A-Za-z0-9_-]{1,80}")
_SAMPLE_RATE = 24_000
_MAX_BYTES = 16 * 1024 * 1024
_TIMEOUT_S = 60
_MEDIA_TYPES = {"audio/pcm", "application/octet-stream"}
_REFUSED_STATUS = {400, 401, 402, 403, 404, 413, 422, 429}


def is_elevenlabs_pin(value: str | None) -> bool:
    normalized = (value or "").strip().lower().removesuffix(":free")
    return normalized in (MODEL, MODEL.split("/", 1)[1])


def valid_elevenlabs_voice(value: str) -> bool:
    return _VOICE.fullmatch(value) is not None


class _ProviderError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None, may_still_bill: bool = False) -> None:
        super().__init__(message)
        self.status_code = status
        self.may_still_bill = may_still_bill


def _character_count(headers: httpx.Headers) -> int | None:
    values = headers.get_list("character-cost")
    if len(values) != 1 or re.fullmatch(r"[0-9]{1,9}", values[0]) is None:
        return None
    return int(values[0])


def _as_wav(pcm: bytes) -> bytes:
    result = io.BytesIO()
    with wave.open(result, "wb") as stream:
        stream.setparams((1, 2, _SAMPLE_RATE, 0, "NONE", "not compressed"))
        stream.writeframes(pcm)
    return result.getvalue()


def _bad_audio(meta: dict[str, Any]) -> Exception:
    return with_billed_usage(_ProviderError("ElevenLabs returned unusable speech audio", status=200), meta)


class ElevenLabsTtsTransport:
    """SpeechTransport for the standard synchronous Broker speech response."""

    async def synthesize(self, *, model: str, text: str, voice: str, style: str | None,
                         api_key: str) -> tuple[bytes, dict[str, Any]]:
        if model != MODEL or not valid_elevenlabs_voice(voice) or (style and style.strip()):
            raise ValueError("ElevenLabs requires a valid explicit voice ID and a supported speech model")

        started = time.monotonic()
        meta: dict[str, Any] | None = None
        try:
            async with (
                asyncio.timeout(_TIMEOUT_S),
                httpx.AsyncClient(timeout=httpx.Timeout(_TIMEOUT_S, connect=5)) as client,
                client.stream(
                    "POST", f"{BASE_URL}/text-to-speech/{voice}",
                    params={"output_format": "pcm_24000"},
                    json={"text": text, "model_id": model.split("/", 1)[1]},
                    headers={"xi-api-key": api_key, "accept-encoding": "identity"},
                ) as response,
            ):
                if response.status_code != 200:
                    raise _ProviderError(
                        f"ElevenLabs speech returned HTTP {response.status_code}",
                        status=response.status_code, may_still_bill=response.status_code not in _REFUSED_STATUS)
                characters = _character_count(response.headers)
                if characters is None:
                    raise _ProviderError("ElevenLabs speech has no character-cost evidence",
                                         status=200, may_still_bill=True)
                meta = {"model": model, "mime_type": "audio/wav",
                        "tokens_in": 0, "tokens_out": 0, "cost_usd": character_cost(model, characters)}
                media_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
                if (media_type not in _MEDIA_TYPES
                        or response.headers.get("content-encoding", "identity").lower() != "identity"):
                    raise _bad_audio(meta)
                data = bytearray()
                async for chunk in response.aiter_raw(chunk_size=64 * 1024):
                    if len(data) + len(chunk) > _MAX_BYTES:
                        raise _bad_audio(meta)
                    data.extend(chunk)
        except asyncio.CancelledError as error:
            error.may_still_bill = True
            raise
        except (httpx.ConnectError, httpx.ConnectTimeout):
            raise _ProviderError("ElevenLabs speech could not connect") from None
        except (TimeoutError, httpx.TransportError):
            if meta is not None:
                raise _bad_audio(meta) from None
            raise _ProviderError("ElevenLabs speech outcome is unknown", may_still_bill=True) from None

        if not data or len(data) % 2:
            raise _bad_audio(meta)
        return _as_wav(bytes(data)), {
            **meta, "audio_s": len(data) / (2 * _SAMPLE_RATE),
            "latency_ms": int((time.monotonic() - started) * 1000),
        }
