"""Vivix A1 runtime: wallet-A key rotation, price-table billing, unpriced jobs. No live calls."""
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from aibroker.config import get_settings
from aibroker.db.engine import get_session
from aibroker.db.models import ApiKeyRow, DeepJobRow, UsageLogRow
from aibroker.db.vivix_models import VivixLedgerLock
from aibroker.main import app
from aibroker.providers.gemini_video import VideoRejected
from aibroker.providers.vivix import VivixVideoTransport
from aibroker.providers.vivix_media import MediaEvidence
from aibroker.services import job_queue, provider_prices, vivix_a1, vivix_runtime
from aibroker.services.provider_prices import PricePatch, update_price
from aibroker.services.vivix_store import Snapshot
from tests.test_routes_proxy import _make_project

client = TestClient(app)
IMAGE = "https://media.example/face.png"
INPUTS = {"first_frame_image": IMAGE, "prompt": "talk", "dialogue": "x" * 100, "voice_id": "v1"}
BODY = {"provider": "vivix", "model": "vivix-a1", "inputs": INPUTS}


def a1_transport(calls, *, duration_ms=12_000, status="succeeded"):
    def handler(req):
        calls.append((req.method, req.url.path))
        if req.url.path == "/v1/models":
            data = {"models": [{"name": "vivix-a1"}]}
        elif req.method == "POST":
            data = {"video_id": "v-1", "status": "queued", "error_code": 0}
        else:
            data = {"items": [{"video_id": "v-1", "status": status, "video_duration_ms": duration_ms,
                               "playback_url": "https://cdn.example/v-1.mp4"}]}
        return httpx.Response(200, json={"code": 0, "data": data})
    return VivixVideoTransport(http_transport=httpx.MockTransport(handler),
                               enabled_models=frozenset({"vivix-a1"}))


@pytest.fixture
async def a1(db, monkeypatch, writable_audit_log):
    async with get_session() as session:
        session.add(VivixLedgerLock(id=1, version=0))
        for kid, used in ((1, 0.0), (2, 5.0)):
            session.add(ApiKeyRow(id=kid, provider="vivix", label=f"k{kid}", tier="paid",
                                  token_encrypted=f"tok{kid}", scopes=["llm:video"],
                                  daily_cost_used_usd=used, is_active=True, is_alive=True))
    balances = {"tok1": 0, "tok2": 1979.5}

    async def wallet(token):
        return "ws-" + token, balances[token]

    async def inspect(inputs):
        return {IMAGE: MediaEvidence("image", 1000, "fixture", width=720, height=1280)}
    calls = []
    runtime = vivix_a1.VivixA1Runtime(a1_transport(calls))
    monkeypatch.setattr(vivix_a1, "wallet_a", wallet)
    monkeypatch.setattr(vivix_a1, "inspect_a1", inspect)
    monkeypatch.setattr(vivix_a1, "decrypt", lambda t: t)
    monkeypatch.setattr("aibroker.services.vivix_jobs.decrypt", lambda t: t)
    monkeypatch.setattr(vivix_runtime, "get_runtime", lambda: runtime)
    monkeypatch.setattr(get_settings(), "GLOBAL_DAILY_CAP_USD", 100)
    runtime.calls = calls
    return runtime


async def _set_price(usd):
    row = next(p for p in await provider_prices.list_prices() if p["variant"] == "720p")
    return await update_price("vivix", "vivix-a1", "720p", PricePatch(version=row["version"], usd_per_unit=usd))


async def tick(job_id):
    async with get_session() as session:
        row = await session.get(DeepJobRow, job_id)
        row.status, row.started_at = "running", datetime.now(UTC).replace(tzinfo=None)
    async with get_session() as session:
        row = await session.get(DeepJobRow, job_id)
    await job_queue._execute(row)
    async with get_session() as session:
        return await session.get(DeepJobRow, job_id)


def test_estimate_prefers_explicit_lengths():
    assert vivix_a1.estimate_seconds({"dialogue": "x" * 300}, {}) == Decimal("30.0")
    assert vivix_a1.estimate_seconds({"segments": [{"duration_ms": 2000}, {"duration_ms": 1000}]}, {}) == 5
    assert vivix_a1.estimate_seconds({"audio": "u"}, {"u": 80_000}) == Decimal("10.0")


async def test_prices_list_unset_a1_and_edit_is_audited(a1):
    rows = await provider_prices.list_prices()
    assert {(r["model"], r["variant"], r["usd_per_unit"]) for r in rows} == {
        ("vivix-a1", "720p", None), ("vivix-a1", "480p", None)}
    assert await provider_prices.get_price("vivix", "vivix-a1", "720p") is None
    saved = await _set_price(0.05)
    assert saved["usd_per_unit"] == 0.05
    assert await provider_prices.get_price("vivix", "vivix-a1", "720p") == Decimal("0.05")
    with pytest.raises(Exception, match="Price changed"):
        await update_price("vivix", "vivix-a1", "720p", PricePatch(version="0" * 64, usd_per_unit=1))
    with pytest.raises(ValueError):
        PricePatch(version="0" * 64, usd_per_unit=None)
    with pytest.raises(Exception, match="Unknown price row"):
        await update_price("vivix", "vivix-w1", "720p", PricePatch(version="0" * 64, note="x"))


async def test_authorize_rotates_to_a_key_with_wallet_a(a1):
    auth = await a1.authorize(None, "vivix-a1", INPUTS)
    assert (auth.api_key_id, auth.account_id) == (2, "ws-tok2")
    assert auth.quote.ceiling_usd == "5.0" and "price not set" in auth.quote.evidence
    async with get_session() as session:
        assert (await session.get(ApiKeyRow, 2)).account_id == "ws-tok2"
    await _set_price(0.05)
    auth = await a1.authorize(None, "vivix-a1", INPUTS)
    assert Decimal(auth.quote.ceiling_usd) == Decimal("0.05") * 10 * Decimal("1.25")
    with pytest.raises(VideoRejected, match="Only Vivix A1"):
        await a1.authorize(None, "vivix-w1", {})


async def test_receipt_is_price_times_rendered_seconds(a1):
    snap = Snapshot("1", "1", "ws", 0, "1", "0", {"provider_status": "succeeded",
                                                 "video_duration_ms": 12_000, "inputs": INPUTS})
    assert await a1.receipt(snap) is None
    await _set_price(0.05)
    assert (await a1.receipt(snap)).actual_usd == "0.60000000"
    failed = Snapshot("1", "1", "ws", 0, "1", "0", {"provider_status": "failed", "inputs": INPUTS})
    assert (await a1.receipt(failed)).actual_usd == "0E-8"


async def test_unpriced_job_delivers_video_then_settles_when_price_is_set(a1):
    key, pid = await _make_project(["llm:video"])
    headers = {"X-Project-Key": key, "Idempotency-Key": "a1-fixture-1"}
    response = client.post("/v1/video/jobs", json=BODY, headers=headers)
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    for _ in range(3):
        row = await tick(job_id)
        if row.status != "pending":
            break
    assert row.status == "done"
    assert row.result_meta["cost_unknown"] is True and row.result_meta["cost_usd"] is None
    assert row.result_meta["video_url"] == "https://cdn.example/v-1.mp4"
    await _set_price(0.05)
    assert await vivix_a1.settle_unpriced(a1) == 1
    async with get_session() as session:
        job = await session.get(DeepJobRow, job_id)
        usage = (await session.scalars(select(UsageLogRow).where(UsageLogRow.project_id == pid))).all()
    assert job.result_meta["cost_usd"] == pytest.approx(0.6) and job.result_meta["billing_status"] == "settled"
    assert len(usage) == 1 and usage[0].cost_usd == pytest.approx(0.6) and usage[0].api_key_id == 2
    assert await vivix_a1.settle_unpriced(a1) == 0
