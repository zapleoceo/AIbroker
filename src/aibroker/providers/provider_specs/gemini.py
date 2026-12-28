"""Definition for the gemini provider."""
from __future__ import annotations

from aibroker.providers.adapters import _GeminiAdapter
from aibroker.providers.media_inputs import GEMINI_MEDIA_INPUTS
from aibroker.providers.registry import ProbeSpec, Quota, build_provider

GEMINI_CHAT_ROTATION = ("gemini/gemini-3.6-flash",
                        "gemini/gemini-3.1-flash-lite",
                        "gemini/gemini-3.5-flash")
GEMINI_VISION_ROTATION = ("gemini/gemini-3.5-flash",
                          "gemini/gemini-3.1-flash-lite")
# Every model the vision lane can reach on gemini (default + rotation) reads
# inline video and PDF too (services/llm_service keeps such requests on them).
_VISION_MODELS = ("gemini/gemini-3.5-flash-lite", *GEMINI_VISION_ROTATION)
GEMINI_CHAT_LANES = ("chat:fast", "chat:smart", "chat:sales", "chat:code",
                     "chat:edit", "chat:batch", "structured", "prefilter", "translate")


def _pin_only(inp: float, out: float, cache: float, note: str) -> dict:
    """A text model callers may pin on chat:* / structured; never walked unpinned.
    Native JSON schema (responseJsonSchema) live-verified for each on 2026-11-21."""
    return {"capabilities": GEMINI_CHAT_LANES, "pricing": "override", "input_usd_per_mtok": inp,
            "output_usd_per_mtok": out, "cache_read_usd_per_mtok": cache,
            "litellm_extra": {"supports_response_schema": True}, "note": note}


# Newest text models, pin-only (SIM persona comparison, 2026-11-21). Present in
# ListModels on every broker key; Standard-tier list prices per 1M tokens from the
# 2026-11-21 pricing page (<=200k), Carbon updated 2026-12-28. Neon/Carbon have NO free tier
# (free keys answer 429 "limit 0", the per-(key, model) cooldown then parks them
# and the pinned walk lands on the paid key). gemini-3.7-flash is not added: Google
# serves it as gemini-3.8-flash (modelVersion) and the pricing page no longer lists it.
_PINNED_TEXT_MODELS = {
    "gemini/gemini-4-neon": _pin_only(
        3.00, 15.00, 0.15, "Gemini 4 Neon; paid keys only; thinks even at 'low' (~200 tok)"),
    "gemini/gemini-4-carbon": _pin_only(
        4.00, 20.00, 0.20,
        "Gemini 4 Carbon; paid keys only; current price since 2026-12-01; 40-110 s live"),
    "gemini/gemini-4-hydrogen": _pin_only(
        1.50, 7.50, 0.075, "Gemini 4 Hydrogen (GA); free tier exists"),
    "gemini/gemini-3.8-flash": _pin_only(
        0.75, 3.75, 0.075, "Gemini 3.8 Flash; free tier exists; price doubles 2027-01-01"),
}

SPEC = build_provider(
    "gemini", rank=30, max_keys=3, cooldown_base_s=60, adapter=_GeminiAdapter(),
    native_tools=True,
    transport_factories={"gemini_asr": "aibroker.providers.gemini_asr:GeminiAsrTransport",
                         "gemini_tts": "aibroker.providers.gemini_tts:GeminiTtsTransport",
                         "gemini_live": "aibroker.providers.gemini_live:GeminiLiveTransport",
                         "gemini_video": "aibroker.providers.gemini_video:GeminiVideoTransport",
                         "gemini_image": "aibroker.providers.gemini_image:GeminiImageTransport"},
    quota=Quota(req_per_day=1_500, doc="https://ai.google.dev/gemini-api/docs/rate-limits"),
    # Free-quota providers (gemini 20/day/model, cohere 1000/month, mistral monthly,
    # openrouter :free ~50/day) probe via free unmetered key-list endpoints, never a
    # generation; paid ones keep a 1-token generation (a list 200s for a billing-dead key).
    probe=ProbeSpec("https://generativelanguage.googleapis.com/v1beta/models?pageSize=1",
                    auth="gemini_key"),
    billing_probe=ProbeSpec(
        "https://generativelanguage.googleapis.com/v1beta/models/"
        "gemini-2.5-flash-lite:generateContent",
        {"contents": [{"parts": [{"text": "ping"}]}],
         "generationConfig": {"maxOutputTokens": 1}}, auth="gemini"),
    # Google redirects 2.5 Flash to 3.5 Flash-Lite since 2026-12-01.
    # Name the served model explicitly; keep the still-supported 2.5 Lite utility bucket.
    defaults={"chat:fast": "gemini/gemini-3.5-flash-lite", "chat:smart": "gemini/gemini-3.5-flash-lite",
              "chat:sales": "gemini/gemini-3.5-flash-lite", "chat:code": "gemini/gemini-3.5-flash-lite",
              "chat:edit": "gemini/gemini-3.5-flash-lite", "structured": "gemini/gemini-3.5-flash-lite",
              "chat:batch": "gemini/gemini-3.5-flash-lite",
              "vision": "gemini/gemini-3.5-flash-lite",
              "prefilter": "gemini/gemini-2.5-flash-lite",
              "translate": "gemini/gemini-2.5-flash-lite",
              "transcription": "gemini/gemini-3.5-transcribe",
              "speech": "gemini/gemini-3.8-flash-tts",
              "live": "gemini/gemini-3.8-live",
              "video": "gemini/gemini-omni-1.2-flash",
              "image": "gemini/gemini-3.1-flash-image"},
    rotation={**dict.fromkeys(GEMINI_CHAT_LANES, GEMINI_CHAT_ROTATION),
              **dict.fromkeys(("prefilter", "translate"),
                              ("gemini/gemini-3.5-flash-lite", *GEMINI_CHAT_ROTATION)),
              "vision": GEMINI_VISION_ROTATION},
    model_meta={   # dedicated ASR model needs raw generateContent (not litellm)
        "gemini/gemini-3.5-transcribe": {
            "transport": "gemini_asr", "pricing": "per_minute", "usd_per_minute": 0.005},
        # Text-to-speech (/v1/speech, paid keys only). Standard-tier list price
        # through 2026-12-31 (doubles on 2027-01-01): text in / audio out per 1M
        # tokens, 25 audio tokens per second -> ~$0.0135 per minute of speech.
        "gemini/gemini-3.8-flash-tts": {
            "transport": "gemini_tts", "pricing": "override", "register": False,
            "input_usd_per_mtok": 0.50, "output_usd_per_mtok": 9.00,
            "note": "Gemini TTS; live-verified 2026-11-11 (audio/wav 24 kHz mono)"},
        # Cheaper pin for the same lane (~$0.009 per minute of speech).
        "gemini/gemini-3.8-flash-lite-tts": {
            "transport": "gemini_tts", "pricing": "override", "register": False,
            "capabilities": ("speech",),
            "input_usd_per_mtok": 0.50, "output_usd_per_mtok": 6.00,
            "note": "Gemini TTS lite; pin with model=gemini-3.8-flash-lite-tts"},
        # Speech-to-speech (/v1/live, paid keys only). GA Live model (2026-09) per the
        # 2026-11 pricing page: text $0.75 in / $4.50 out, audio $3 in / $12 out per 1M
        # tokens -> about $0.005 per minute heard + $0.018 per minute spoken.
        "gemini/gemini-3.8-live": {
            "transport": "gemini_live", "pricing": "override", "register": False,
            "input_usd_per_mtok": 0.75, "output_usd_per_mtok": 4.50,
            "audio_input_usd_per_mtok": 3.00, "audio_output_usd_per_mtok": 12.00,
            "note": "Gemini Live GA; 16 kHz PCM in, 24 kHz PCM out over WebSocket"},
        # Gemini 4 Live (2026-12-02, preview in the Live API): Google's replacement for
        # 3.8 Live, pinnable with model=gemini-4-live. Same setup frame, the same prebuilt
        # voices and the same list prices. Live-verified 2026-12-06 on our paid key: setup
        # in 0.3 s, Achird / Pulcherrima accepted, Russian answer in 0.5-0.8 s.
        "gemini/gemini-4-live": {
            "transport": "gemini_live", "pricing": "override", "register": False,
            "capabilities": ("live",),
            "input_usd_per_mtok": 0.75, "output_usd_per_mtok": 4.50,
            "audio_input_usd_per_mtok": 3.00, "audio_output_usd_per_mtok": 12.00,
            "note": "Gemini 4 Live (preview); pin with model=gemini-4-live"},
        # Video clips (/v1/video/jobs, paid keys only). Veo left the Gemini API on
        # 2026-10-22; Omni Flash is Google's named replacement (Interactions API).
        # 2026-11 pricing page: $1.50 in, $12 per 1M video output tokens; the tokens
        # per second of video by resolution are in providers/gemini_video.py.
        "gemini/gemini-omni-1.2-flash": {
            "transport": "gemini_video", "pricing": "override", "register": False,
            "input_usd_per_mtok": 1.50, "output_usd_per_mtok": 12.00,
            "note": "Gemini Omni Flash video, 3-15 s with native audio; live-verified 2026-11-21"},
        # Image generation from a prompt + reference images (/v1/images/jobs, paid keys
        # only, providers/gemini_image.py). 2026-11 pricing page, Standard tier: text/image
        # in, image out per 1M tokens; a 1K image is 1120 output tokens (~$0.067 on
        # 3.1 Flash Image). Live-verified 2026-11-21: 2 references -> 9:16 JPEG in 8.4 s.
        "gemini/gemini-3.1-flash-image": {
            "transport": "gemini_image", "pricing": "override", "register": False,
            "input_usd_per_mtok": 0.50, "output_usd_per_mtok": 60.00,
            "note": "Nano Banana 2; up to 14 references (4 characters + 10 objects)"},
        "gemini/gemini-nano-banana-3": {
            "transport": "gemini_image", "pricing": "override", "register": False,
            "capabilities": ("image",),
            "input_usd_per_mtok": 1.50, "output_usd_per_mtok": 30.00,
            "note": "Nano Banana 3; paid image-only pin; inline 1K/2K single image"},
        "gemini/gemini-3-pro-image": {
            "transport": "gemini_image", "pricing": "override", "register": False,
            "capabilities": ("image",),
            "input_usd_per_mtok": 2.00, "output_usd_per_mtok": 120.00,
            "note": "Nano Banana Pro; strongest identity keeping (5 character references)"},
        "gemini/gemini-3.1-flash-lite-image": {
            "transport": "gemini_image", "pricing": "override", "register": False,
            "capabilities": ("image",),
            "input_usd_per_mtok": 0.25, "output_usd_per_mtok": 30.00,
            "note": "Nano Banana 2 Lite; cheapest, not tuned for several references"},
        **{m: {"media_inputs": GEMINI_MEDIA_INPUTS} for m in _VISION_MODELS},
        **_PINNED_TEXT_MODELS,
    },
)
