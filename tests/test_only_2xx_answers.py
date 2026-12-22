"""A redirect is not an answer: the raw transports must not read its body, whatever it claims."""
from __future__ import annotations

import base64
import json

import httpx
import pytest

from aibroker.providers import decisions, gemini_asr, gemini_image, gemini_tts_stream
from aibroker.providers.gemini_image import ImageRequest

_BODY = {
    "usageMetadata": {"promptTokenCount": 12, "candidatesTokenCount": 17},
    "candidates": [{"content": {"parts": [{"text": "not an answer", "inlineData": {
        "mimeType": "image/png", "data": base64.b64encode(b"x").decode()}}]}}],
    "answers": {"q": True},
}


@pytest.fixture
def redirected(monkeypatch):
    """Every provider POST answers 307 with a body that looks like a billed result."""
    calls: list[str] = []

    def handler(request):
        calls.append(request.method)
        return httpx.Response(307, content=json.dumps(_BODY).encode(),
                              headers={"location": "https://elsewhere.invalid"})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kw: client(transport=httpx.MockTransport(handler), **kw))
    return calls


async def _discard(_chunk):
    return None


@pytest.mark.parametrize("call", [
    pytest.param(lambda: decisions.decide(model="openrouter/x/y", state="s",
                                          questions={"q": "?"}, api_key="k"), id="decisions"),
    pytest.param(lambda: gemini_asr._transcribe_via_gemini_asr(
        model="gemini/gemini-3.5-transcribe", audio=b"abc", filename="a.ogg", api_key="k"), id="asr"),
    pytest.param(lambda: gemini_image.generate_via_gemini(
        model="gemini/gemini-nano-banana-3", request=ImageRequest(prompt="p"), api_key="k"),
        id="image"),
    pytest.param(lambda: gemini_tts_stream.stream_via_gemini(
        model="gemini/gemini-3.8-flash-tts", text="t", voice="Kore", style=None, api_key="k",
        sink=_discard), id="speech-stream"),
])
async def test_a_redirect_is_an_error_not_a_result(redirected, call):
    with pytest.raises(Exception, match="307") as raised:
        await call()
    assert not getattr(raised.value, "billed_usage", None)
    assert redirected == ["POST"]
