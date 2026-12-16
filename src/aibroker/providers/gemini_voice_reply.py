"""One short spoken reply from a Gemini text model, synchronously, as fast as Gemini allows.

A phone call (SIM's cloned voice) needs the text of her reply in about half a second:
Gemini Live writes it only at the pace of its own speech, and the async chat lane
(litellm, the job queue) took 1.0-1.65 s for gemini-3.5-flash-lite on a 30k-char call
system (2026-12-13). The raw `generateContent` with the least thinking the model accepts
answered in 0.45-0.73 s on the same system.

- `thinkingLevel`: "minimal" up to gemini-3.6, "low" from 3.7 (those reject MINIMAL; see
  providers/adapters.py).
- Cost is the model's per-token price from `estimate_llm_cost` with Google's usage.
- Errors carry identifiers only (`gemini_tts_stream.error_text`), never Google's text.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import httpx

from aibroker.providers.cost import estimate_llm_cost
from aibroker.providers.gemini_tts_stream import error_text
from aibroker.providers.litellm_client import _bounded
from aibroker.providers.model_identity import served_model

REPLY_URL = "https://generativelanguage.googleapis.com/v1beta/models/{name}:generateContent"
LOW_THINKING_PREFIXES = ("gemini-3.7", "gemini-3.8", "gemini-4")
ROLES = {"user": "user", "model": "model", "assistant": "model"}
WHAT = "gemini-voice"


@dataclass(frozen=True)
class Turn:
    role: str        # user | model
    text: str


def thinking_level(model: str) -> str:
    name = model.split("/", 1)[-1]
    return "low" if name.startswith(LOW_THINKING_PREFIXES) else "minimal"


def reply_body(model: str, system: str, turns: list[Turn], max_tokens: int) -> dict[str, Any]:
    return {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": ROLES[t.role], "parts": [{"text": t.text}]} for t in turns],
        "generationConfig": {"maxOutputTokens": max_tokens,
                             "thinkingConfig": {"thinkingLevel": thinking_level(model)}},
    }


def reply_text(data: dict[str, Any]) -> str:
    parts = ((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
    return "".join(p.get("text") or "" for p in parts
                   if isinstance(p, dict) and not p.get("thought")).strip()


async def reply_via_gemini(*, model: str, system: str, turns: list[Turn], max_tokens: int,
                           api_key: str, timeout: float) -> tuple[str, dict[str, Any]]:
    """The reply text and its usage meta; an empty reply raises (the walk may go on)."""
    name = model.split("/", 1)[1]
    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await _bounded(
                client.post(REPLY_URL.format(name=name), json=reply_body(
                    model, system, turns, max_tokens), headers={"x-goog-api-key": api_key}),
                timeout, f"{WHAT} {name}")
    except httpx.TimeoutException as e:
        raise TimeoutError(f"{WHAT} timeout ({type(e).__name__})") from e
    except httpx.HTTPError as e:
        raise RuntimeError(f"{WHAT} unreachable ({type(e).__name__})") from e
    if response.status_code >= 400:
        raise RuntimeError(error_text(response.status_code, response.text, what=WHAT))
    data = response.json()
    text = reply_text(data)
    if not text:
        raise RuntimeError(f"{WHAT} returned no text")
    usage = data.get("usageMetadata") or {}
    tokens_in = int(usage.get("promptTokenCount") or 0)
    tokens_out = int(usage.get("candidatesTokenCount") or 0) + int(
        usage.get("thoughtsTokenCount") or 0)
    return text, {
        "model": model, "model_served": served_model(model, data.get("modelVersion")),
        "tokens_in": tokens_in, "tokens_out": tokens_out,
        "cost_usd": estimate_llm_cost(model, tokens_in, tokens_out),
        "latency_ms": int((time.monotonic() - t0) * 1000),
    }
