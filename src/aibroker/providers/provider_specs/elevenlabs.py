"""ElevenLabs Multilingual v2 speech, available only through an explicit pin."""
from aibroker.providers.registry import ProbeSpec, Quota, build_provider

PROVIDER = "elevenlabs"
MODEL = f"{PROVIDER}/eleven_multilingual_v2"
BASE_URL = "https://api.elevenlabs.io/v1"


def _has_model(data: object) -> bool:
    return isinstance(data, list) and any(
        isinstance(item, dict) and item.get("model_id") == MODEL.split("/", 1)[1]
        and item.get("can_do_text_to_speech") is True for item in data
    )


SPEC = build_provider(
    PROVIDER, rank=250, paid=True, required_key_tier="paid",
    quota=Quota(doc="https://elevenlabs.io/docs/overview/models#concurrency-and-priority"),
    probe=ProbeSpec(f"{BASE_URL}/models", auth="elevenlabs", validate_json=_has_model),
    defaults={"speech": MODEL},
    transport_factories={"elevenlabs_tts": "aibroker.providers.elevenlabs_tts:ElevenLabsTtsTransport"},
    model_meta={MODEL: {
        "transport": "elevenlabs_tts", "pricing": "per_character", "usd_per_kchar": 0.08,
        "register": False, "note": "ElevenAPI public list price for Multilingual v2",
    }},
)
