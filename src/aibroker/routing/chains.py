"""Capability → provider chain + required scope.

Single source of truth for two questions:
  - "for capability X, in what order do we try providers?"  → CAPABILITY_CHAINS
  - "which scope must a key carry to serve capability X?"     → CAPABILITY_SCOPE

This is POLICY (order). Provider FACTS (models, JSON reliability, paid or not,
quotas…) live in the provider registry — providers/registry.py. Dated rationale
for every ordering decision: docs/history/provider-choices.md.

Routes and the selector import from here; never duplicate these tables.
"""
from __future__ import annotations

from typing import Literal

from aibroker.providers.model_table import code_model, is_compatible_provider
from aibroker.providers.registry import (
    all_models,
    model_for,
    paid_providers,
    providers_with_json,
)

Capability = Literal[
    "chat:fast",
    "chat:smart",
    "chat:sales",
    "chat:code",
    "chat:edit",
    "chat:deep",
    "chat:batch",
    "structured",
    "vision",
    "transcription",
    "embedding",
    "prefilter",
    "translate",
    "decision",
    "speech",
    "live",
    "video",
    "image",
]


CAPABILITY_CHAINS: dict[Capability, list[str]] = {
    # chat:fast is FREE-ONLY (triage / simple follow-ups tolerate a retry when the
    # free pool is dry); every paid dollar is reserved for the money lanes.
    "chat:fast": ["cerebras", "groq", "gemini", "sambanova", "zai", "cloudflare"],
    # Money lane: free gemini first (measured faster, never truncates), deepseek as
    # the paid cache-warm fallback, free DeepSeek-V3.2 on sambanova, anthropic last.
    "chat:smart": ["gemini", "deepseek", "sambanova", "anthropic"],
    # Smart-LLM sales: Sonnet leads on its own daily-capped key (owner-approved
    # exception to free-first); deepseek cheap paid fallback; free tail after.
    "chat:sales": ["anthropic", "gemini", "deepseek", "sambanova"],
    "chat:code": ["cerebras", "groq", "openrouter", "gemini", "sambanova",
                  "cloudflare", "anthropic", "deepseek", "openai"],
    # Coach editor: JSON-reliable providers ONLY (a malformed edit breaks Coach).
    "chat:edit": ["gemini", "deepseek", "anthropic"],
    # Long-context / async reasoning (1M ctx Nemotron); single provider by design.
    "chat:deep": ["nvidia"],
    # Mass text analytics (owner 2026-12-18, SIM): a flat-rate subscription first (Codex or
    # Claude, services/subscription_primary.py), then gemini FREE keys, then the gemini PAID
    # key under the project's $ cap (FREE_THEN_PAID_CAPABILITIES). Text only, no tools.
    "chat:batch": ["gemini"],
    # Always JSON -> no zai (no response_format); cerebras' only model was deleted.
    "prefilter": ["groq", "gemini", "openrouter", "sambanova", "cloudflare"],
    # Small fast NON-reasoning models first (gpt-oss "thinks" ~16s on one phrase).
    "translate": ["gemini", "groq"],
    "structured": ["groq", "gemini", "anthropic", "openai"],
    # Free keys only, in this order; paid keys (deepseek and openai included) are
    # final-retry only (see FREE_WALK_CAPABILITIES).
    "vision": ["gemini", "sambanova", "openrouter", "deepseek", "openai"],
    # 2026-10-04 bake-off (15 real voice notes): gemini-3.5-transcribe is the most
    # faithful (verbatim surzhyk/Ukrainian, 15/15, 1-3.4 s); groq is faster but
    # normalizes speech into literary Ukrainian and made meaning errors, so it is
    # the fallback; openai is the paid last resort.
    "transcription": ["gemini", "groq", "openai"],
    # voyage primary; cohere is the fallback when voyage is down.
    "embedding": ["voyage", "cohere"],
    # Typed decisions: OpenRouter is the only host, PAID keys only (see run_decision).
    "decision": ["openrouter"],
    # Text-to-speech: Gemini TTS on PAID keys only (see run_speech).
    "speech": ["gemini"],
    # Real-time speech-to-speech (phone calls): Gemini Live, PAID keys only (see run_live).
    "live": ["gemini"],
    # Short video clips: Gemini Omni Flash, PAID keys only, async job (see run_video).
    "video": ["gemini", "heygen"],
    # Image generation from a prompt + reference images: Gemini image models, PAID keys
    # only, async job (see run_image). The Codex subscription route stays separate.
    "image": ["gemini"],
}


# Scope a key must carry (api_keys.scopes) to be eligible for a capability.
# Also the scope the calling project must hold. Lets us run a reserved lane:
# a key scoped only to 'llm:edit' is invisible to bot 'llm:chat' traffic.
CAPABILITY_SCOPE: dict[Capability, str] = {
    "chat:fast": "llm:chat",
    "chat:smart": "llm:chat",
    # chat:sales reuses llm:chat: every provider in its chain already carries it,
    # so the lane works with zero re-scoping; cost is bounded by the key's own cap.
    "chat:sales": "llm:chat",
    "chat:code": "llm:chat",
    "chat:edit": "llm:edit",
    "chat:deep": "llm:deep",
    # Same keys as the other chat lanes (every gemini key carries llm:chat).
    "chat:batch": "llm:chat",
    "structured": "llm:chat",
    "prefilter": "llm:chat",
    "translate": "llm:chat",
    "vision": "llm:vision",
    "transcription": "llm:audio",
    "embedding": "llm:embed",
    # Its own scope: the lane is paid and a project must opt in explicitly.
    "decision": "llm:decision",
    # Paid lane, explicit opt-in per project AND per key: only keys carrying
    # llm:speech are ever picked, so a free pool key never serves it.
    "speech": "llm:speech",
    # Its own opt-in scope: a call bills minutes of audio both ways, a far larger
    # spend per request than a voice note, so llm:speech does not imply it.
    "live": "llm:live",
    # Its own opt-in scope: one clip costs cents to a dollar, far above any text call.
    "video": "llm:video",
    # Its own opt-in scope: one image costs ~$0.05-0.25, a paid-only lane.
    "image": "llm:image",
}


_EXPLICIT_SYNC_SPEECH = ("elevenlabs",)
_EXPLICIT_LIVE = ("openai",)
_COMPATIBLE_SCOPES = frozenset({"llm:chat", "llm:edit", "llm:vision", "llm:embed"})


def speech_pin_providers() -> list[str]:
    """Providers a synchronous speech caller can choose with a model pin."""
    return [*chain_for("speech"), *_EXPLICIT_SYNC_SPEECH]


def live_pin_providers() -> list[str]:
    """Live providers reachable only by explicit pin in addition to the default."""
    return [*chain_for("live"), *_EXPLICIT_LIVE]


def usable_scopes_for_provider(provider: str, *, default_only: bool = False) -> frozenset[str]:
    """Scopes served by default chains and, unless requested otherwise, explicit speech pins."""
    if is_compatible_provider(provider):      # added by address, used by pin only: in no default chain
        return frozenset() if default_only else _COMPATIBLE_SCOPES
    explicit_speech = () if default_only else _EXPLICIT_SYNC_SPEECH
    explicit_live = () if default_only else _EXPLICIT_LIVE
    return frozenset(
        CAPABILITY_SCOPE[cap]
        for cap, chain in CAPABILITY_CHAINS.items()
        if (provider in chain or (cap == "speech" and provider in explicit_speech)
            or (cap == "live" and provider in explicit_live))
        and model_for(provider, cap)
    )


# Capabilities whose regular walk skips the PAID providers; that tail is reachable
# solely through the job queue's final-retry paid_only escalation. The paid keys of the
# other providers wait for it too (run_chat).
FREE_WALK_CAPABILITIES: frozenset[str] = frozenset({"vision"})


# Capabilities whose API walk takes every FREE-tier key of the chain first and only then the
# paid keys, provider by provider (a mixed provider such as gemini would otherwise pick its paid
# key in random order among the free ones). The paid pass stays under the project's $ cap.
FREE_THEN_PAID_CAPABILITIES: frozenset[str] = frozenset({"chat:batch"})

# Text-only lanes: images, inline media and client tools are refused at submit (400).
TEXT_ONLY_CAPABILITIES: frozenset[str] = frozenset({"chat:batch"})


def free_first_walk(capability: str, chain: list[str], *, paid_only: bool) -> list[str]:
    """`chain` minus the paid providers when `capability` is free-walk and
    this is not the final paid_only attempt; otherwise `chain` unchanged."""
    if paid_only or capability not in FREE_WALK_CAPABILITIES:
        return chain
    paid = paid_providers()
    return [p for p in chain if p not in paid]


def has_paid_tail(capability: Capability) -> bool:
    """True if `capability`'s chain reaches a paid provider with a wired model —
    the only case where the job queue's final-retry paid_only escalation can do
    anything."""
    paid = paid_providers()
    return any(
        p in paid and model_for(p, capability)
        for p in CAPABILITY_CHAINS.get(capability, [])
    )


def is_known_capability(capability: str) -> bool:
    return capability in CAPABILITY_CHAINS


def chain_for(capability: Capability) -> list[str]:
    """Return providers in fallback order for `capability`."""
    if capability not in CAPABILITY_CHAINS:
        raise ValueError(f"unknown capability: {capability}")
    return list(CAPABILITY_CHAINS[capability])


# Lanes that are the same KIND of call (a chat completion): a model wired for one
# chat lane can legitimately be pinned on another (providers/catalog._serves).
CHAT_FAMILY = frozenset({"chat:fast", "chat:smart", "chat:sales", "chat:code",
                         "chat:edit", "chat:deep", "chat:batch", "structured", "prefilter",
                         "translate"})


def pin_chain_for(capability: Capability) -> list[str]:
    """Providers that may serve a PINNED model on `capability`: the lane's own chain,
    then, for a chat-family lane, every other chat lane's providers and finally any
    provider that registers a chat-family model (mistral, cohere: in no chat walk).
    A pin is the caller's explicit choice, so e.g. an openrouter model pinned on
    `structured` is served by openrouter although openrouter is not in the
    structured fallback walk. Unpinned walks are untouched (they use chain_for)."""
    chain = chain_for(capability)
    if capability in CHAT_FAMILY:
        for cap, providers in CAPABILITY_CHAINS.items():
            if cap in CHAT_FAMILY:
                chain += [p for p in providers if p not in chain]
        for m in all_models():
            if m.provider not in chain and m.capabilities & CHAT_FAMILY:
                chain.append(m.provider)
    elif capability == "vision":
        # A model the owner added is reached by its pin only, whatever the lane walks by default.
        chain += sorted({m.provider for m in all_models() if capability in m.capabilities
                         and m.provider not in chain and code_model(m.id) is None})
    return chain


def scope_for(capability: Capability) -> str:
    """Return the scope a key (and project) needs to serve `capability`."""
    if capability not in CAPABILITY_SCOPE:
        raise ValueError(f"unknown capability: {capability}")
    return CAPABILITY_SCOPE[capability]


def deprioritize_for_json(chain: list[str]) -> list[str]:
    """Shape `chain` for a JSON request: drop providers that can never return
    usable JSON (json_reliability="incapable"), then stable-partition the rest —
    reliable first, "unreliable" after (a maybe-malformed retry still beats a
    503). Plain-text requests never come through here."""
    incapable = providers_with_json("incapable")
    unreliable = providers_with_json("unreliable")
    capable = [p for p in chain if p not in incapable]
    return ([p for p in capable if p not in unreliable]
            + [p for p in capable if p in unreliable])


def deprioritize_deepseek_for_savings(chain: list[str], *, should_defer: bool) -> list[str]:
    """Sink deepseek behind any FREE provider that already follows it in
    `chain`, when `should_defer` is True — the caller decides why (deepseek's
    peak-hour 2x surcharge, a big-JSON prompt that empties its body, or a
    provider-side empty-body storm). Only deepseek and the providers AFTER it
    move: anything deliberately placed AHEAD of deepseek (chat:sales leads with
    anthropic Sonnet) keeps its lead, so this is safe to apply to every chain."""
    if not should_defer or "deepseek" not in chain:
        return chain
    idx = chain.index("deepseek")
    prefix, suffix = chain[:idx], chain[idx + 1:]
    paid = paid_providers()
    free_after = [p for p in suffix if p not in paid]
    if not free_after:
        return chain  # no free provider follows deepseek — nothing to gain
    paid_after = [p for p in suffix if p in paid]
    return [*prefix, *free_after, "deepseek", *paid_after]
