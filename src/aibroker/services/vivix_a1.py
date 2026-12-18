"""Vivix A1 runtime: key rotation over wallet A, media evidence and price-table billing.

Owner decisions 2026-12-18: A1 (avatars) is the active Vivix API; cost is the owner's price
table (USD per second of rendered video) times `video_duration_ms`. While the price is not
set, a job still runs: it reserves VIVIX_UNPRICED_HOLD_USD and its cost stays unknown until
the owner enters the price and `settle_unpriced` books it.
"""
from __future__ import annotations

import base64
import time
from decimal import ROUND_UP, Decimal
from typing import Any

import httpx
from sqlalchemy import select, update

from aibroker.config import get_settings
from aibroker.crypto import decrypt
from aibroker.db.engine import get_session
from aibroker.db.models import ApiKeyRow, DeepJobRow, ProjectRow
from aibroker.db.vivix_models import VivixJobRow
from aibroker.providers.gemini_video import VideoRejected
from aibroker.providers.vivix import VivixVideoTransport
from aibroker.providers.vivix_admission import VivixQuote, request_digest
from aibroker.providers.vivix_contract import VivixError, envelope
from aibroker.providers.vivix_inspect import inspect_a1
from aibroker.services.provider_prices import get_price
from aibroker.services.vivix_runtime import Authorization, Receipt
from aibroker.services.vivix_store import Snapshot, VivixLimits

A1 = "vivix-a1"
_BALANCE = "https://api.vivix.ai/v1/balance"
_CHARS_PER_S = 10            # slow speech, so the reservation over-estimates
_AUDIO_BYTES_PER_S = 8000    # 64 kbit/s: over-estimates seconds for typical speech files
_EIGHT = Decimal("0.00000001")


def resolution(inputs: dict[str, Any]) -> str:
    return inputs.get("resolution") or "720p"


def estimate_seconds(inputs: dict[str, Any], audio_bytes: dict[str, int]) -> Decimal:
    """Upper-leaning length of the video before submission, from its voice sources."""
    def one(seg: dict[str, Any]) -> float:
        if seg.get("duration_ms"):
            return seg["duration_ms"] / 1000
        if seg.get("dialogue"):
            return len(seg["dialogue"]) / _CHARS_PER_S
        url = seg.get("audio") or seg.get("audio_url")
        if url:
            return audio_bytes.get(url, 0) / _AUDIO_BYTES_PER_S
        if seg.get("audio_data"):
            return len(base64.b64decode(seg["audio_data"])) / _AUDIO_BYTES_PER_S
        return 0.0
    segments = inputs.get("segments") or [inputs]
    return Decimal(str(max(sum(one(s) for s in segments), 5.0)))


async def ceiling(inputs: dict[str, Any], audio_bytes: dict[str, int]) -> tuple[Decimal, str]:
    settings = get_settings()
    price = await get_price("vivix", A1, resolution(inputs))
    if price is None:
        return Decimal(str(settings.VIVIX_UNPRICED_HOLD_USD)), "price not set"
    seconds = estimate_seconds(inputs, audio_bytes)
    amount = (price * seconds * Decimal(str(settings.VIVIX_A1_MARGIN))).quantize(_EIGHT, ROUND_UP)
    return max(amount, Decimal("0.01")), f"{price} usd/s x ~{seconds:.0f}s"


async def wallet_a(token: str) -> tuple[str, float]:
    """(workspace_id, available A credits) from GET /v1/balance?scope=A."""
    async with httpx.AsyncClient(timeout=15, follow_redirects=False, trust_env=False) as client:
        reply = await client.get(_BALANCE, params={"scope": "A"},
                                 headers={"Authorization": f"Bearer {token}"})
    if not reply.is_success:
        raise VivixError(-1, status_code=reply.status_code)
    data = envelope(reply.json())
    workspace = data.get("workspace_id")
    rows = [b for b in data.get("balances") or [] if isinstance(b, dict) and b.get("scope") == "A"]
    available = rows[0].get("available") if rows else None
    if not isinstance(workspace, str) or not workspace or not isinstance(available, int | float):
        raise ValueError("Invalid Vivix balance")
    return workspace, float(available)


async def _candidates() -> list[ApiKeyRow]:
    async with get_session() as db:
        rows = (await db.scalars(select(ApiKeyRow).where(
            ApiKeyRow.provider == "vivix", ApiKeyRow.tier == "paid",
            ApiKeyRow.is_active.is_(True), ApiKeyRow.is_alive.is_(True)))).all()
    rows = [k for k in rows if "llm:video" in (k.scopes or [])]
    return sorted(rows, key=lambda k: (k.daily_cost_used_usd, k.last_used_at is not None,
                                       k.last_used_at or 0, k.id))


async def _bind_account(key: ApiKeyRow, workspace: str) -> bool:
    """The ledger binds a job to key.account_id: fill it once with the Vivix workspace."""
    if key.account_id:
        return key.account_id == workspace
    async with get_session() as db:
        result = await db.execute(update(ApiKeyRow).where(
            ApiKeyRow.id == key.id, ApiKeyRow.account_id.is_(None)).values(account_id=workspace))
    key.account_id = workspace
    return result.rowcount == 1


def _limits() -> VivixLimits:
    s = get_settings()
    return VivixLimits(str(s.VIVIX_ACCOUNT_LIFETIME_USD), str(s.VIVIX_PROJECT_LIFETIME_USD),
                       str(s.VIVIX_GLOBAL_LIFETIME_USD))


class VivixA1Runtime:
    def __init__(self, transport: VivixVideoTransport | None = None) -> None:
        self.transport = transport or VivixVideoTransport(enabled_models=frozenset({A1}))

    async def authorize(self, project: ProjectRow, model: str,
                        inputs: dict[str, Any]) -> Authorization:
        if model != A1:
            raise VideoRejected("Only Vivix A1 (vivix-a1) is enabled")
        media = await inspect_a1(inputs)
        amount, basis = await ceiling(inputs, {u: m.size_bytes for u, m in media.items()})
        for key in await _candidates():
            token = decrypt(key.token_encrypted)
            try:
                workspace, available = await wallet_a(token)
                if available <= 0 or not await _bind_account(key, workspace):
                    continue
                allowed = await self.transport.list_models(api_key=token)
            except (VivixError, ValueError, TimeoutError, httpx.HTTPError):
                continue
            if model not in allowed:
                continue
            quote = VivixQuote(account_id=workspace, request_hash=request_digest(model, inputs),
                               ceiling_usd=str(amount), evidence=f"price table: {basis}",
                               expires_at=time.time() + 900, includes_reference_fees=True)
            return Authorization(api_key_id=key.id, account_id=workspace,
                                 allowed_models=frozenset(allowed), quote=quote, limits=_limits(),
                                 materials_verified=True, media=media)
        raise VideoRejected("No Vivix key with A1 access and a positive A balance")

    async def receipt(self, job: Snapshot) -> Receipt | None:
        """Price x rendered seconds. None while the price or the rendered length is unknown."""
        body = job.body
        status, duration = body.get("provider_status"), body.get("video_duration_ms")
        price = await get_price("vivix", A1, resolution(body.get("inputs") or {}))
        if price is None:
            return None
        if status != "succeeded":
            duration = duration or 0
        elif not duration:
            return None
        cost = (price * Decimal(duration) / 1000).quantize(_EIGHT, ROUND_UP)
        return Receipt(actual_usd=str(cost),
                       evidence=f"price table {price} usd/s x video_duration_ms={duration} ({status})")


async def settle_unpriced(runtime: VivixA1Runtime | None = None) -> int:
    """Book every finished A1 job left without cost once its price exists -> count settled."""
    from aibroker.services.vivix_billing import BrokerVivixStore
    from aibroker.services.vivix_service import VivixService

    runtime = runtime or VivixA1Runtime()
    store = BrokerVivixStore()
    service = VivixService(store, runtime.transport)
    async with get_session() as db:
        rows = (await db.scalars(select(VivixJobRow).where(
            VivixJobRow.api_key_id.is_not(None), VivixJobRow.reserved_usd > 0))).all()
    settled = 0
    for row in rows:
        if row.body.get("state") != "terminal" or not row.body.get("unpriced"):
            continue
        snap = await store.load(row.id, row.project_id)
        receipt = await runtime.receipt(snap)
        if receipt is None:
            continue
        snap = await service.reconcile(job_id=snap.id, project_id=snap.project_id,
                                       actual_usd=receipt.actual_usd, evidence=receipt.evidence)
        async with get_session() as db:
            job = await db.get(DeepJobRow, int(row.id))
            if job is not None:
                job.result_meta = {**(job.result_meta or {}), "cost_usd": float(snap.settled_usd),
                                   "billing_status": "settled", "cost_unknown": False,
                                   "request_id": snap.body.get("usage_id")}
        settled += 1
    return settled
