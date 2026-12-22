"""ElevenLabs protocol, owner key management and paid synchronous speech on synthetic data."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import wave

import httpx
import pytest
from sqlalchemy import select

from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.budget_models import BudgetReservationRow
from aibroker.db.models import ApiKeyRow, ProjectRow, UsageLogRow
from aibroker.main import app
from aibroker.providers import elevenlabs_tts, health_probes
from aibroker.providers.provider_errors import billed_usage_of
from aibroker.providers.provider_specs.elevenlabs import MODEL, PROVIDER
from aibroker.routing.chains import chain_for, speech_pin_providers

PROVIDER_KEY = "synthetic-elevenlabs-key"
VOICE = "fixture-voice-001"
BASE = "/management/providers"
KEYS = f"{BASE}/keys"
MANAGEMENT_KEY = "a" * 64
RESPONSE_PCM = b"\x00\x01" * 24_000


class LocalHttp:
    def __init__(self, handler):
        self.handler = handler

    def __getattr__(self, name):
        return getattr(httpx, name)

    def AsyncClient(self, **kwargs):
        return httpx.AsyncClient(**kwargs, transport=httpx.MockTransport(self.handler))


@pytest.fixture
def provider(monkeypatch):
    calls = []
    state = {"status": 200, "characters": "5", "content": RESPONSE_PCM, "models_ok": True}

    async def upstream(request):
        assert request.url.host == "api.elevenlabs.io"
        assert request.headers["xi-api-key"] == PROVIDER_KEY
        assert "authorization" not in request.headers
        calls.append((request.method, request.url.path))
        if request.url.path == "/v1/models":
            data = [{"model_id": "eleven_multilingual_v2", "can_do_text_to_speech": True}]
            return httpx.Response(200, json=data if state["models_ok"] else {"unexpected": True})
        assert request.method == "POST" and request.url.path == f"/v1/text-to-speech/{VOICE}"
        assert request.url.params["output_format"] == "pcm_24000"
        assert json.loads(request.content) == {"model_id": "eleven_multilingual_v2", "text": "Hello"}
        if gate := state.get("cancel_gate"):
            gate.set()
            await asyncio.Future()
        headers = {"content-type": "audio/pcm"}
        if state["characters"] is not None:
            headers["character-cost"] = state["characters"]
        return httpx.Response(state["status"], headers=headers, stream=httpx.ByteStream(state["content"]))

    for module in (elevenlabs_tts, health_probes):
        monkeypatch.setattr(module, "httpx", LocalHttp(upstream))
    return calls, state


@pytest.fixture
async def owner(writable_audit_log, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_KEY_SHA256",
                        hashlib.sha256(MANAGEMENT_KEY.encode()).hexdigest())
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_SCOPES", "providers:manage,projects:manage")
    async with httpx.AsyncClient(base_url="https://test", transport=httpx.ASGITransport(app=app)) as client:
        client.headers["X-Console-Key"] = MANAGEMENT_KEY
        yield client


async def test_owner_stores_and_checks_elevenlabs_key_without_generation(owner, provider):
    calls, state = provider
    inventory = (await owner.get(BASE)).json()
    catalogue = next(item for item in inventory["catalogue"] if item["provider"] == PROVIDER)
    assert catalogue == {"provider": PROVIDER, "capabilities": ["speech"],
                         "default_scope": "llm:speech", "default_tier": "paid",
                         "scopes": ["llm:speech"], "models": {"speech": MODEL},
                         "routing_status": "routable"}
    row = next(item for item in inventory["providers"] if item["provider"] == PROVIDER)
    assert row["paid"] and row["models"][0]["per_kchar"] == pytest.approx(0.08)
    assert row["models"][0]["pin_only"] and not row["models"][0]["routed"]
    data = {"provider": PROVIDER, "label": "Fixture key", "token": PROVIDER_KEY, "scopes": ["llm:speech"]}
    assert (await owner.post(KEYS, json={**data, "tier": "free"})).status_code == 422
    assert (await owner.post(KEYS, json={**data, "scopes": ["llm:chat"]})).status_code == 422
    assert not calls
    created = await owner.post(KEYS, json=data)
    assert created.status_code == 201 and created.json()["tier"] == "paid"
    assert PROVIDER_KEY not in created.text
    url = f"{KEYS}/{created.json()['id']}"
    assert (await owner.patch(url, json={"tier": "trial"})).status_code == 422
    assert (await owner.post(url + "/test")).json() == {"verdict": "alive", "http_status": 200}
    state["models_ok"] = False
    assert (await owner.post(url + "/test")).json() == {"verdict": "unknown", "http_status": 200}
    assert calls == [("GET", "/v1/models")] * 3


async def test_transport_produces_wav_and_character_cost(provider):
    transport = elevenlabs_tts.ElevenLabsTtsTransport()
    audio, meta = await transport.synthesize(model=MODEL, voice=VOICE, text="Hello", style=None,
                                             api_key=PROVIDER_KEY)
    with wave.open(io.BytesIO(audio)) as stream:
        assert (stream.getframerate(), stream.getnchannels(), stream.getsampwidth()) == (24_000, 1, 2)
        assert stream.readframes(24_000) == RESPONSE_PCM
    assert meta["audio_s"] == 1 and meta["cost_usd"] == pytest.approx(0.0004)
    assert meta["tokens_in"] == meta["tokens_out"] == 0


async def test_bad_audio_keeps_provider_reported_cost_and_unknown_meter_is_uncertain(provider):
    _, state = provider
    transport = elevenlabs_tts.ElevenLabsTtsTransport()
    kwargs = {"model": MODEL, "voice": VOICE, "text": "Hello", "style": None, "api_key": PROVIDER_KEY}
    state["content"] = b"x"
    with pytest.raises(RuntimeError, match="unusable") as result:
        await transport.synthesize(**kwargs)
    assert billed_usage_of(result.value)["cost_usd"] == pytest.approx(0.0004)
    state["characters"] = None
    with pytest.raises(RuntimeError, match="character-cost") as result:
        await transport.synthesize(**kwargs)
    assert result.value.may_still_bill


async def test_speech_pin_needs_a_voice_and_paid_key_scope(owner, provider):
    calls, _ = provider
    project = await owner.post("/management/projects", json={
        "name": "Fixture speech", "daily_cost_cap_usd": 0, "allowed_scopes": ["llm:speech"]})
    headers = {"X-Project-Key": project.json()["project_key"]}
    body = {"model": MODEL, "text": "Hello"}
    for changes in ({}, {"voice": "x/y"}, {"voice": VOICE, "key_tier": "free"},
                    {"voice": VOICE, "style": "delighted"}):
        failed = await owner.post("/v1/speech", json={**body, **changes}, headers=headers)
        assert failed.status_code == 422
    assert PROVIDER not in chain_for("speech") and PROVIDER in speech_pin_providers()
    no_stream = await owner.post("/v1/speech/stream", json={**body, "voice": VOICE}, headers=headers)
    assert no_stream.status_code == 400
    assert not calls


async def test_paid_key_guard_and_character_booking_in_postgres(owner, provider):
    async with get_session() as db:
        if db.get_bind().dialect.name != "postgresql":
            pytest.skip("PostgreSQL key selection and budget ledger")
    calls, state = provider
    project = (await owner.post("/management/projects", json={
        "name": "Fixture speech", "daily_cost_cap_usd": 2, "allowed_scopes": ["llm:speech"]})).json()
    headers = {"X-Project-Key": project["project_key"]}
    body = {"model": MODEL, "text": "Hello", "voice": VOICE}
    created = await owner.post(KEYS, json={
        "provider": PROVIDER, "label": "Fixture key", "token": PROVIDER_KEY, "scopes": ["llm:speech"]})
    assert created.status_code == 201
    key_id = created.json()["id"]
    calls.clear()
    async with get_session() as db:
        row = await db.get(ApiKeyRow, key_id)
        row.tier = "free"
    assert (await owner.post("/v1/speech", json=body, headers=headers)).status_code == 503
    assert not calls

    async with get_session() as db:
        row = await db.get(ApiKeyRow, key_id)
        row.tier = "paid"
        stored_project = await db.get(ProjectRow, project["id"])
        stored_project.daily_cost_cap_usd = 0.0001
    assert (await owner.post("/v1/speech", json=body, headers=headers)).status_code == 502
    assert not calls

    async with get_session() as db:
        stored_project = await db.get(ProjectRow, project["id"])
        stored_project.daily_cost_cap_usd = 2
    played = await owner.post("/v1/speech", json=body, headers=headers)
    assert played.status_code == 200
    result = played.json()
    assert result["provider"] == PROVIDER and result["cost_usd"] == pytest.approx(0.0004)
    assert base64.b64decode(result["audio_base64"]).startswith(b"RIFF")
    async with get_session() as db:
        usage = await db.get(UsageLogRow, result["request_id"])
        assert usage.status == "ok" and usage.cost_usd == pytest.approx(0.0004)

    state["status"] = 503
    uncertain = await owner.post("/v1/speech", json=body, headers=headers)
    assert uncertain.status_code == 502
    assert calls == [("POST", f"/v1/text-to-speech/{VOICE}")] * 2
    async with get_session() as db:
        holds = (await db.scalars(select(BudgetReservationRow).where(
            BudgetReservationRow.api_key_id == key_id, BudgetReservationRow.state == "held"))).all()
        assert len(holds) == 1

    # A disconnect while the provider could still answer leaves the prepaid estimate held.
    state["cancel_gate"] = gate = asyncio.Event()
    task = asyncio.create_task(owner.post("/v1/speech", json=body, headers=headers))
    await asyncio.wait_for(gate.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with get_session() as db:
        holds = (await db.scalars(select(BudgetReservationRow).where(
            BudgetReservationRow.api_key_id == key_id, BudgetReservationRow.state == "held"))).all()
        assert len(holds) == 2
