"""Streaming text-to-speech (`speech` capability, POST /v1/speech/stream).

The same lane as /v1/speech (services/speech_service.py): PAID gemini keys carrying
`llm:speech`, the project and key caps, one key attempt per key (services/attempt.py)
with the cost booked from Google's usage. The audio goes to the caller's `sink` part by
part while Google generates it (providers/gemini_tts_stream.py).

- Key rotation happens only before the first part reached the caller: after that the
  caller already plays this key's audio, so a later failure ends the stream (booked like
  any failed attempt) instead of starting the phrase again on another key.
- A failed attempt is penalized like on every lane: a bad credential takes the key out, a
  throttle cools it. Google's per-model quotas of a paid project (10 TTS requests a
  minute and 100 a day per model on tier 1) park only that (key, model) pair
  (routing/cooldown.is_model_scoped_quota), so a busy TTS model never stops the live
  calls and the other models the same key carries.
- A failure is reported by its category only (`SpeechStreamFailed.reason`), never with the
  provider's text.
"""
from __future__ import annotations

from dataclasses import dataclass

from aibroker.db.models import ProjectRow
from aibroker.providers.catalog import resolve_pin
from aibroker.providers.gemini_tts import estimate_speech_cost
from aibroker.providers.gemini_tts_stream import Sink
from aibroker.providers.provider_errors import classify_provider_error
from aibroker.providers.registry import model_for
from aibroker.providers.transport import stream_speech
from aibroker.routing import chain_for, pick_and_reserve, scope_for
from aibroker.services.attempt import Attempt, AttemptResult, Flow, run_attempt
from aibroker.services.llm_service import _max_keys
from aibroker.services.speech_service import CAPABILITY, SpeechFailed

RATE_LIMITED = "rate_limited"      # the caller may ask another model
BUDGET = "budget"                  # a spent cap
CUT = "cut_after_audio"            # the stream broke after audio went out
FAILED = "provider_error"          # anything else


class SpeechStreamFailed(SpeechFailed):
    """No audio (or not all of it): `reason` is one of the categories above."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class SpeechStreamOutcome:
    provider: str
    model: str
    voice: str
    audio_s: float
    tokens_in: int
    tokens_out: int
    cost_usd: float
    latency_ms: int
    first_audio_ms: int | None
    key_label: str
    request_id: int


class _Started:
    """Counts whether any part reached the caller (then no other key may be tried)."""

    def __init__(self, sink: Sink) -> None:
        self.sink = sink
        self.parts = 0

    async def __call__(self, chunk: bytes) -> None:
        self.parts += 1
        await self.sink(chunk)


def _stream_call(model: str, text: str, voice: str, style: str | None, sink: Sink):
    async def call(plain: str):
        return await stream_speech(model=model, text=text, voice=voice, style=style,
                                   api_key=plain, sink=sink)
    return call


def category(res: AttemptResult, provider: str) -> str:
    if res.flow is Flow.BUDGET_EXHAUSTED:
        return BUDGET
    if res.error is not None and classify_provider_error(res.error, provider) == "rate_limit":
        return RATE_LIMITED
    return FAILED


async def run_speech_stream(
    *, project: ProjectRow, text: str, voice: str, style: str | None, model: str | None,
    workflow: str | None, sink: Sink,
) -> SpeechStreamOutcome | None:
    """None → no paid key carries llm:speech (503); SpeechStreamFailed → every key failed
    before any audio, or the stream broke after audio went out."""
    provider = chain_for(CAPABILITY)[0]
    use_model = (resolve_pin(model, CAPABILITY, [provider])[0].model if model
                 else model_for(provider, CAPABILITY))
    if not use_model:
        return None
    started = _Started(sink)
    any_key_seen = False
    last = FAILED
    for _ in range(_max_keys(provider)):
        key = await pick_and_reserve(provider, scope=scope_for(CAPABILITY),
                                      require_tier="paid", project_id=project.id,
                                      models=[use_model])
        if key is None:
            break
        any_key_seen = True
        res = await run_attempt(Attempt(
            key=key, project=project, provider=provider, model=use_model,
            capability=CAPABILITY, workflow=workflow,
            estimated_cost=estimate_speech_cost(use_model, text),
            call=_stream_call(use_model, text, voice, style, started),
            cap_flow=Flow.NEXT_KEY, pinned_model=model, note_affinity=False,
        ))
        if res.flow is Flow.SUCCESS:
            meta = res.meta
            return SpeechStreamOutcome(
                provider=provider, model=use_model, voice=voice,
                audio_s=float(meta.get("audio_s") or 0.0),
                tokens_in=meta.get("tokens_in", 0), tokens_out=meta.get("tokens_out", 0),
                cost_usd=meta["cost_usd"], latency_ms=meta["latency_ms"],
                first_audio_ms=meta.get("first_audio_ms"), key_label=key.label,
                request_id=res.usage_id or 0,
            )
        if started.parts:
            raise SpeechStreamFailed(CUT)
        last = category(res, provider)
        if last == BUDGET:
            raise SpeechStreamFailed(BUDGET)
    if not any_key_seen:
        return None
    raise SpeechStreamFailed(last)
