"""ElevenLabs text-to-speech: the paid fallback of the speech lane after Gemini TTS."""
from aibroker.providers.registry import ProbeSpec, Quota, build_provider

# USD per 1,000 characters from https://elevenlabs.io/pricing/api (checked 2026-12-18).
# A character is booked as one input "token", so the per-MTok price is per million characters.
_PER_MCHAR = {
    "elevenlabs/eleven_multilingual_v2": 80.0,
    "elevenlabs/eleven_v3": 80.0,
    "elevenlabs/eleven_flash_v2_5": 40.0,
}
ELEVENLABS_DEFAULT_MODEL = "elevenlabs/eleven_multilingual_v2"

SPEC = build_provider(
    "elevenlabs", rank=250, paid=True,
    # The subscription read is free and proves the key; it also reports the character quota.
    probe=ProbeSpec("https://api.elevenlabs.io/v1/user/subscription", auth="elevenlabs"),
    quota=Quota(doc="https://elevenlabs.io/pricing/api"),
    # ElevenLabs answers an exhausted plan with 401 quota_exceeded: wait for the cycle reset.
    monthly_signs=("quota_exceeded",),
    auth_signs=("invalid_api_key",),
    defaults={"speech": ELEVENLABS_DEFAULT_MODEL},
    transport_factories={"elevenlabs_tts": "aibroker.providers.elevenlabs_tts:ElevenLabsTtsTransport"},
    model_meta={model: {
        "transport": "elevenlabs_tts", "pricing": "override", "register": False,
        "capabilities": ("speech",),
        "input_usd_per_mtok": price, "output_usd_per_mtok": 0.0,
        "note": "ElevenLabs TTS; input units are characters",
    } for model, price in _PER_MCHAR.items()},
)
