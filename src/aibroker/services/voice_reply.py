"""A spoken reply in a phone call (POST /v1/voice/reply): one short text, synchronously.

The chat lane is async on purpose (a slow provider must not 504 a sync call); this lane
is the narrow exception for a live call, where a late answer is worth nothing: PAID
gemini keys carrying `llm:chat`, one key attempt each (services/attempt.py, caps, usage,
penalties as on every lane), a hard `VOICE_REPLY_TIMEOUT_S` per attempt and no other
provider. The caller (SIM) falls back to the live model's own voice on any failure, so a
failure is reported fast and only by its category (`VoiceReplyFailed.reason`).
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass

from aibroker.db.models import ProjectRow
from aibroker.providers.catalog import resolve_pin
from aibroker.providers.cost import estimate_llm_cost
from aibroker.providers.gemini_voice_reply import Turn, reply_via_gemini
from aibroker.routing import pick_and_reserve, scope_for
from aibroker.services.attempt import Attempt, AttemptResult, Flow, run_attempt
from aibroker.services.llm_service import _max_keys
from aibroker.services.speech_stream import BUDGET, FAILED, RATE_LIMITED, category

CAPABILITY = "chat:fast"
PROVIDER = "gemini"
DEFAULT_MODEL = "gemini/gemini-3.5-flash-lite"
VOICE_REPLY_TIMEOUT_S = 4.0       # one attempt
VOICE_REPLY_TOTAL_S = 5.0         # the whole walk over the keys: a later reply is worth nothing
MIN_ATTEMPT_S = 0.5               # less time than this left: no new attempt
CHARS_PER_TOKEN = 4

__all__ = ["BUDGET", "FAILED", "RATE_LIMITED", "VoiceReplyFailed", "VoiceReplyOutcome",
           "run_voice_reply"]


GONE = "client_gone"               # the caller left before the provider was asked again
TIMED_OUT = "timeout"              # the walk's deadline came before an attempt could start


class Abandoned(BaseException):  # noqa: N818 — a signal, not an error
    """Raised by an attempt's call BEFORE the provider is asked: the caller left, or too
    little of the walk's deadline is left. A BaseException, so `run_attempt` releases the
    reservation, books nothing and penalizes no key."""


class VoiceReplyFailed(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class VoiceReplyOutcome:
    text: str
    model: str
    tokens_in: int
    tokens_out: int
    cost_usd: float
    latency_ms: int
    key_label: str
    request_id: int


def _call(model: str, system: str, turns: list[Turn], max_tokens: int, *, deadline: float,
          gone: asyncio.Event | None, monotonic: Callable[[], float]):
    """The provider call, checked right before it goes out — after the key pick and the
    reservation, which may both take time: a caller gone meanwhile, or a deadline too close,
    and the provider is not asked (Astra #9303)."""
    async def call(plain: str):
        left = deadline - monotonic()
        if (gone is not None and gone.is_set()) or left < MIN_ATTEMPT_S:
            raise Abandoned
        return await reply_via_gemini(model=model, system=system, turns=turns,
                                      max_tokens=max_tokens, api_key=plain,
                                      timeout=min(VOICE_REPLY_TIMEOUT_S, left))
    return call


def _estimate(model: str, system: str, turns: list[Turn], max_tokens: int) -> float:
    chars = len(system) + sum(len(t.text) for t in turns)
    return estimate_llm_cost(model, chars // CHARS_PER_TOKEN + 16, max_tokens)


def _failure(res: AttemptResult) -> str:
    return category(res, PROVIDER)


async def run_voice_reply(*, project: ProjectRow, system: str, turns: list[Turn],
                          model: str | None, max_tokens: int, workflow: str | None,
                          monotonic: Callable[[], float] = time.monotonic,
                          gone: asyncio.Event | None = None,
                          ) -> VoiceReplyOutcome | None:
    """None → no paid gemini key carries llm:chat for the model now (503);
    VoiceReplyFailed → every key failed, or `VOICE_REPLY_TOTAL_S` ran out (502 with the
    category). Every attempt is bounded by the time left of the whole walk.

    `gone` is set when the caller left (the route's request was cancelled): the attempt in
    flight still ends and is booked by `run_attempt`, but no other key is tried — nobody
    waits for its answer (Astra #9259)."""
    use_model = resolve_pin(model or DEFAULT_MODEL, CAPABILITY, [PROVIDER])[0].model
    deadline = monotonic() + VOICE_REPLY_TOTAL_S
    any_key_seen = False
    last = FAILED
    for _ in range(_max_keys(PROVIDER)):
        left = deadline - monotonic()
        if gone is not None and gone.is_set():
            last = GONE
            break
        if left < MIN_ATTEMPT_S:
            last = TIMED_OUT
            break
        key = await pick_and_reserve(PROVIDER, scope=scope_for(CAPABILITY), require_tier="paid",
                                      project_id=project.id, models=[use_model])
        if key is None:
            break
        any_key_seen = True
        try:
            res = await run_attempt(Attempt(
                key=key, project=project, provider=PROVIDER, model=use_model,
                capability=CAPABILITY, workflow=workflow,
                estimated_cost=_estimate(use_model, system, turns, max_tokens),
                call=_call(use_model, system, turns, max_tokens, deadline=deadline,
                           gone=gone, monotonic=monotonic),
                cap_flow=Flow.NEXT_KEY, pinned_model=model, note_affinity=False,
            ))
        except Abandoned:
            last = GONE if gone is not None and gone.is_set() else TIMED_OUT
            break
        if res.flow is Flow.SUCCESS:
            meta = res.meta
            return VoiceReplyOutcome(
                text=res.payload, model=use_model, tokens_in=meta.get("tokens_in", 0),
                tokens_out=meta.get("tokens_out", 0), cost_usd=meta["cost_usd"],
                latency_ms=meta["latency_ms"], key_label=key.label,
                request_id=res.usage_id or 0)
        last = _failure(res)
        if last == BUDGET:
            break
    if not any_key_seen:
        return None
    raise VoiceReplyFailed(last)
