"""ElevenLabs TTS transport: request shape, cost by characters, error classification."""
from __future__ import annotations

import httpx
import pytest

import aibroker.providers.elevenlabs_tts as el
from aibroker.providers.health_probes import probe
from aibroker.providers.provider_errors import classify_provider_error
from aibroker.providers.registry import REGISTRY, model_spec
from aibroker.routing.chains import usable_scopes_for_provider

MODEL = "elevenlabs/eleven_multilingual_v2"


def test_spec_is_a_paid_speech_provider_priced_per_character():
    assert REGISTRY["elevenlabs"].paid
    assert usable_scopes_for_provider("elevenlabs") == {"llm:speech"}
    assert model_spec(MODEL).input_usd_per_mtok == 80.0
    assert el.elevenlabs_cost(MODEL, 1000) == pytest.approx(0.08)
    assert el.estimate_elevenlabs_cost("elevenlabs/eleven_flash_v2_5", "x" * 1000) == pytest.approx(0.04)


def test_voice_mapping():
    assert el.voice_id("elevenlabs:" + "Z" * 20) == "Z" * 20
    assert el.voice_id("Kore") == el.get_settings().ELEVENLABS_DEFAULT_VOICE_ID
    assert not el.is_elevenlabs_voice("elevenlabs:short")


async def test_synthesize_posts_text_and_books_characters(monkeypatch):
    seen = {}

    async def fake_post(url, api_key, body, timeout):
        seen.update(url=url, key=api_key, body=body)
        return httpx.Response(200, content=b"\xff" * 16000, headers={"content-type": "audio/mpeg"})
    monkeypatch.setattr(el, "_post", fake_post)
    audio, meta = await el.ElevenLabsTtsTransport().synthesize(
        model=MODEL, text="Привет", voice="elevenlabs:" + "v" * 20, style="warmly", api_key="k")
    assert seen["url"].endswith("/v1/text-to-speech/" + "v" * 20)
    assert seen["body"] == {"text": "Привет", "model_id": "eleven_multilingual_v2"}
    assert len(audio) == 16000
    assert (meta["mime_type"], meta["tokens_in"], meta["audio_s"]) == ("audio/mpeg", 6, 1.0)
    assert meta["cost_usd"] == pytest.approx(6 * 80 / 1e6)


@pytest.mark.parametrize(("status", "body", "kind"), [
    (401, '{"detail":{"status":"invalid_api_key"}}', "auth"),
    (429, '{"detail":{"status":"too_many_concurrent_requests"}}', "rate_limit"),
])
async def test_errors_carry_status_for_the_classifier(monkeypatch, status, body, kind):
    async def fake_post(url, api_key, body_, timeout):
        return httpx.Response(status, content=body.encode())
    monkeypatch.setattr(el, "_post", fake_post)
    with pytest.raises(RuntimeError) as exc:
        await el.ElevenLabsTtsTransport().synthesize(
            model=MODEL, text="hi", voice="Kore", style=None, api_key="k")
    assert exc.value.status_code == status and exc.value.unbilled_rejection
    assert classify_provider_error(exc.value, "elevenlabs") == kind


async def test_probe_uses_the_xi_api_key_header(monkeypatch):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(url=str(request.url), headers=dict(request.headers))
        return httpx.Response(200, json={"character_count": 1, "character_limit": 10})
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    assert (await probe("elevenlabs", "secret"))[0] == "alive"
    assert seen["url"].endswith("/v1/user/subscription")
    assert seen["headers"]["xi-api-key"] == "secret"
