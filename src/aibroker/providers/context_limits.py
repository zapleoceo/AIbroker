"""Self-calibrating per-provider single-request size ceiling.

A provider can't serve a single request above a hard token ceiling on our
tier (e.g. Groq's free TPM ≈8k → a 24k-token prompt 413s/429s every time).
Sending it is a guaranteed wasted call that just delays the request until
the chain falls through to a provider that can handle it.

Design (no hardcoded sole-source):
  - ProviderSpec.max_request_tokens is a bootstrap guess used ONLY until the provider
    teaches us its real ceiling.
  - When a provider rejects a request as "too large" (413 / context length /
    request-too-large), `is_too_large_error` flags it and the orchestrator
    records the prompt's token estimate into provider_observations. From then
    on the LEARNED value (min of all observed rejections) overrides the seed.

So the effective ceiling = min(learned, seed). Skipping an over-ceiling
provider is a pure efficiency win — the request still reaches a provider
that CAN serve it, so the answer (and its quality) is identical.
"""
from __future__ import annotations

import json
import re
from typing import Any

from aibroker.providers.media_inputs import MEDIA_BLOCK_TYPES, media_chars

# Bootstrap seeds live on ProviderSpec.max_request_tokens (None = no known ceiling).

# Safety margin so a prompt that just barely fits doesn't overflow once the
# model's own output + overhead is added.
_FIT_MARGIN = 0.90

# Substrings that mean "this prompt is physically too big for this provider"
# (as opposed to a transient rate-limit). Lower-cased match against the error.
_TOO_LARGE_MARKERS = (
    "context length",
    "context_length",
    "maximum context",
    "too large",
    "too many tokens",
    "request too large",
    "reduce the length",
    "413",
    "string too long",
)

# Rate-limit signatures. Groq's TPM 429 says "Request too large for model …
# tokens per minute (TPM): Limit X, Requested Y" — it contains "request too
# large" but is TRANSIENT, not a real size ceiling. If any of these appear,
# the error is a rate-limit and must NOT teach a size ceiling.
_RATE_LIMIT_MARKERS = (
    "per minute",
    "per day",
    "tpm",
    "rpm",
    "rate limit",
    "rate_limit",
    "ratelimit",
    "quota",
    "429",
)

# Floor for a learned ceiling. No real model rejects a prompt this small for
# SIZE — a "too large" at/under this many tokens is a misclassified transient
# (rate-limit / quota), so we refuse to learn it. Protects against the
# convergence-to-garbage bug where LEAST() drove ceilings down to ~210.
MIN_LEARNABLE_CEILING = 4_000


def content_chars(content: Any) -> int:
    """Char count of a message's content — handles plain str and
    OpenAI-style multimodal block lists. Image blocks count as a flat
    ~1000-char proxy (vision tokens aren't text-linear, but this keeps
    the cap math from under-counting a request to near-zero)."""
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        total = 0
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                total += len(block.get("text") or "")
            elif block.get("type") in MEDIA_BLOCK_TYPES:
                total += media_chars(block)   # inline video / PDF: scales with size
            else:
                total += 1000   # image/audio block proxy
        return total
    return 0


def estimate_prompt_tokens(messages: list[dict[str, Any]]) -> int:
    """Rough token estimate from message chars. ~4 chars/token (English);
    Russian is denser so this under-counts — compensated by the 90% margin."""
    chars = sum(content_chars(m.get("content")) for m in messages)
    # Native assistant calls carry potentially large JSON arguments outside
    # content. Count only these extra fields, so text/image contents are not
    # counted twice and legacy estimates remain unchanged.
    for message in messages:
        tool_fields = {field: message[field] for field in ("tool_calls", "tool_call_id")
                       if message.get(field) is not None}
        if tool_fields:
            chars += len(json.dumps(tool_fields, ensure_ascii=False, separators=(",", ":")))
    return chars // 4


# Anything past Latin / Greek / Cyrillic: CJK, Hangul, Indic, Thai, emoji, ...
_WIDE_RUNS = re.compile(r"[^\x00-\u052f]+")


def _extra_quarter_tokens(text: str) -> int:
    """What non-ASCII text adds to the 4-chars/token count, in quarter tokens:
    Latin / Greek / Cyrillic letters count 2 per token, wider scripts 1."""
    if text.isascii():
        return 0
    non_ascii = len(text) - len(text.encode("ascii", "ignore"))
    wide = len(text) - len(_WIDE_RUNS.sub("", text))
    return non_ascii + 2 * wide


def conservative_text_tokens(text: str) -> int:
    """Token count of `text` for a cost RESERVATION: ASCII at 4 chars/token,
    denser scripts higher (see _extra_quarter_tokens)."""
    return (len(text) + _extra_quarter_tokens(text)) // 4


def _text_parts(message: dict[str, Any]):
    content = message.get("content")
    if isinstance(content, str):
        yield content
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                yield block.get("text") or ""
    if message.get("tool_calls") is not None:
        yield json.dumps(message["tool_calls"], ensure_ascii=False)


def reservation_prompt_tokens(messages: list[dict[str, Any]],
                              tools: list[dict[str, Any]] | None = None) -> int:
    """Input tokens to RESERVE for a chat / live prompt, tool declarations included;
    never below the routing estimate. Routing and size learning keep
    estimate_prompt_tokens."""
    extra = sum(_extra_quarter_tokens(part) for m in messages for part in _text_parts(m))
    tokens = estimate_prompt_tokens(messages) + extra // 4
    if tools:
        declared = json.dumps(tools, ensure_ascii=False)
        # //3 is the rate the walk has always used for schemas (JSON is token-dense).
        tokens += max(len(declared) // 3 + 1, conservative_text_tokens(declared))
    return tokens


def is_too_large_error(exc: Exception) -> bool:
    """True if the provider rejected the request for being too big (a real
    size ceiling), NOT a transient rate-limit. Drives the self-learning.

    Rate-limit takes precedence: Groq's TPM 429 literally contains "request
    too large", so if any rate-limit signature is present we treat it as
    transient and refuse to learn a size ceiling from it."""
    msg = str(exc).lower()
    if any(m in msg for m in _RATE_LIMIT_MARKERS):
        return False
    return any(m in msg for m in _TOO_LARGE_MARKERS)


def effective_ceiling(provider: str, learned: int | None) -> int | None:
    """min(learned, seed) — whichever is the tighter known ceiling.
    None ⇒ no ceiling known from either source (provider handles large
    context fine)."""
    # Lazy: registry -> adapters -> context_limits (content_chars) would cycle.
    from aibroker.providers.registry import spec_or_default

    seed = spec_or_default(provider).max_request_tokens
    candidates = [c for c in (learned, seed) if c is not None]
    return min(candidates) if candidates else None


def fits_context(provider: str, est_tokens: int, learned: int | None = None) -> bool:
    """True if `provider` can serve a single request of ~est_tokens, given the
    effective ceiling (learned overrides seed). Uncapped providers always fit."""
    cap = effective_ceiling(provider, learned)
    if cap is None:
        return True
    return est_tokens <= int(cap * _FIT_MARGIN)
