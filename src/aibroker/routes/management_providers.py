"""Scoped provider inventory and key management for the Vera owner console."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Annotated, Literal

from cryptography.fernet import InvalidToken
from fastapi import APIRouter, BackgroundTasks, HTTPException, Path, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from aibroker.auth import client_ip
from aibroker.config import get_settings
from aibroker.crypto import decrypt, encrypt
from aibroker.db import get_session
from aibroker.db.models import ApiKeyRow, AuditLogRow
from aibroker.providers.auto_discover import discover_and_store
from aibroker.providers.health_probes import PROBE_TIMEOUT_S, probe
from aibroker.providers.provider_errors import classify_provider_error
from aibroker.providers.registry import spec_or_default
from aibroker.providers.vivix import VivixVideoTransport
from aibroker.providers.vivix_contract import VivixError
from aibroker.routes.dashboard_labels import key_status
from aibroker.routes.dashboard_providers import provider_catalogue, provider_inventory
from aibroker.routes.dashboard_scopes import _KNOWN_SCOPES, _is_known_provider, _validate_scope_list
from aibroker.routes.dashboard_time import UTC_TZ
from aibroker.routes.management import _require
from aibroker.routes.management_secret import SecretManagementRoute
from aibroker.routes.provider_opencode import OpenCodeGoStats, opencode_go_stats
from aibroker.routing.chains import usable_scopes_for_provider
from aibroker.telemetry.management_actor import management_actor

router = APIRouter(prefix="/management/providers", include_in_schema=False,
                   dependencies=[_require("providers:manage")], route_class=SecretManagementRoute)
KeyId = Annotated[int, Path(gt=0, le=2**63 - 1)]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Scopes = Annotated[list[str], Field(min_length=1, max_length=len(_KNOWN_SCOPES))]
Tier = Literal["free", "paid", "trial"]
Quota = Annotated[int, Field(gt=0, le=2**63 - 1)]
Cost = Annotated[float, Field(ge=0, allow_inf_nan=False)]
AccountId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
Token = Annotated[SecretStr, Field(min_length=1, max_length=8192)]
_VIVIX = "vivix"
_VIVIX_SCOPE = "llm:video"


class ProviderKeyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    provider: str = Field(min_length=1, max_length=50)
    label: Label
    token: Token
    tier: Tier = "free"
    scopes: Scopes = Field(default_factory=lambda: ["llm:chat"])
    is_reserve: bool = False
    daily_cost_cap_usd: Cost | None = None
    account_id: AccountId | None = None
    manual_req_limit: Quota | None = None
    manual_tok_limit: Quota | None = None
    manual_tok_in_limit: Quota | None = None
    manual_tok_out_limit: Quota | None = None


class ProviderKeyPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    label: Label | None = None
    token: Token | None = None
    tier: Tier | None = None
    scopes: Scopes | None = None
    is_reserve: bool | None = None
    daily_cost_cap_usd: Cost | None = None
    account_id: AccountId | None = None
    manual_req_limit: Quota | None = None
    manual_tok_limit: Quota | None = None
    manual_tok_in_limit: Quota | None = None
    manual_tok_out_limit: Quota | None = None
    is_active: bool | None = None


class QuotaAxis(BaseModel):
    name: str
    used: int
    cap: int
    pct: int


class CoolingModel(BaseModel):
    model: str
    until: datetime


class ProviderKey(BaseModel):
    id: int
    provider: str
    label: str
    tier: str
    scopes: list[str]
    is_reserve: bool
    is_active: bool
    is_alive: bool
    status: str
    daily_used: int
    daily_cost_used_usd: float
    daily_cost_cap_usd: float | None
    account_id: str | None
    manual_req_limit: int | None
    manual_tok_limit: int | None
    manual_tok_in_limit: int | None
    manual_tok_out_limit: int | None
    error_count: int
    cooldown_until: datetime | None
    last_used_at: datetime | None
    axes: list[QuotaAxis]
    cooling_models: list[CoolingModel]
    calls: int
    errs: int


class ProviderModel(BaseModel):
    id: str
    caps: list[str]
    groups: list[str]
    routed: bool
    rotation: bool
    pin_only: bool
    price_in: float | None
    price_out: float | None
    per_minute: float | None
    per_kchar: float | None
    free: bool
    calls: int
    success: float | None
    p50: int | None
    cooling_keys: int


class Provider(BaseModel):
    provider: str
    rank: int
    paid: bool
    live: bool
    inactive: bool
    alive: int
    cooling: int
    dead: int
    disabled: int
    total: int
    calls_1h: int
    errs_1h: int
    err_rate: float
    models: list[ProviderModel]
    keys: list[ProviderKey]


class CatalogueEntry(BaseModel):
    provider: str
    capabilities: list[str]
    default_scope: str
    scopes: list[str]
    models: dict[str, str]
    default_tier: Tier = "free"
    routing_status: Literal["routable", "credential_only"] = "routable"


class Providers(BaseModel):
    providers: list[Provider]
    scopes: list[str]
    catalogue: list[CatalogueEntry]
    opencode_go: OpenCodeGoStats | None = None


class ProbeResult(BaseModel):
    verdict: str
    http_status: int | None
    entitled_models: list[str] | None = None


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _utc(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=UTC) if value is not None else None


def _key(row: ApiKeyRow, now: datetime, *, view: dict | None = None) -> ProviderKey:
    view = view or {}
    return ProviderKey(
        id=row.id, provider=row.provider, label=row.label, tier=row.tier, scopes=row.scopes or [],
        is_reserve=row.is_reserve, is_active=row.is_active, is_alive=row.is_alive,
        status=key_status(row, now).code, daily_used=row.daily_used,
        daily_cost_used_usd=row.daily_cost_used_usd, daily_cost_cap_usd=row.daily_cost_cap_usd,
        account_id=row.account_id, manual_req_limit=row.manual_req_limit,
        manual_tok_limit=row.manual_tok_limit, manual_tok_in_limit=row.manual_tok_in_limit,
        manual_tok_out_limit=row.manual_tok_out_limit, error_count=row.error_count,
        cooldown_until=_utc(row.cooldown_until), last_used_at=_utc(row.last_used_at),
        axes=view.get("axes", []), calls=view.get("calls", 0), errs=view.get("errs", 0),
        cooling_models=[{"model": value["model"], "until": _utc(value["until"])}
                        for value in view.get("cooling_models", [])],
    )


def _scopes(provider: str, values: list[str]) -> list[str]:
    available = {_VIVIX_SCOPE} if provider == _VIVIX else usable_scopes_for_provider(provider)
    scopes = _validate_scope_list(values)
    if not available or not scopes or set(scopes) - available:
        raise HTTPException(422, "Invalid scopes for this provider")
    return scopes


def _required_tier(provider: str) -> Tier | None:
    return "paid" if provider == _VIVIX else spec_or_default(provider).required_key_tier


def _validate_tier(provider: str, tier: str) -> None:
    required = _required_tier(provider)
    if required is not None and tier != required:
        name = "Vivix" if provider == _VIVIX else "This provider"
        raise HTTPException(422, f"{name} requires a {required} key")


async def _probe_vivix(clear: str) -> ProbeResult:
    """Read the account's enabled IDs. This operation always uses GET /v1/models."""
    try:
        async with asyncio.timeout(PROBE_TIMEOUT_S):
            models = await VivixVideoTransport().list_models(api_key=clear)
    except VivixError as exc:
        if exc.code in {10009, 10012} or exc.status_code == 403:
            verdict = "denied"
        else:
            kind = classify_provider_error(exc, _VIVIX)
            verdict = {"auth": "dead", "rate_limit": "cooldown"}.get(kind, "unknown")
        return ProbeResult(verdict=verdict, http_status=exc.status_code)
    except TimeoutError:
        return ProbeResult(verdict="neterr", http_status=None)
    except ValueError:
        return ProbeResult(verdict="unknown", http_status=None)
    # Model names may be displayed. Suppress a credential if it appeared in a
    # vendor response field that was supposed to contain only a model identifier.
    if any(clear == model or clear in model.split(":", 1) for model in models):
        return ProbeResult(verdict="unknown", http_status=None)
    return ProbeResult(verdict="alive" if models else "no_models", http_status=None,
                       entitled_models=sorted(models))


def _token(value: SecretStr) -> str:
    clear = value.get_secret_value().strip()
    if not clear or any(ord(char) < 32 or ord(char) == 127 for char in clear):
        raise HTTPException(422, "Invalid provider credential")
    return clear


def _audit(request: Request, action: str, row: ApiKeyRow, **metadata) -> AuditLogRow:
    return AuditLogRow(actor=management_actor("vera-console"), action=action, target=f"id={row.id}",
                       metadata_={"provider": row.provider, **metadata}, ip=client_ip(request))


async def _find(session: AsyncSession, key_id: int, *, lock: bool = False) -> ApiKeyRow:
    row = await session.get(ApiKeyRow, key_id, with_for_update=lock)
    if row is None:
        raise HTTPException(404, "Provider key not found")
    return row


@router.get("")
async def console_providers() -> Providers:
    now = _now()
    _, cards = await provider_inventory(UTC_TZ, now)
    return Providers(
        providers=[Provider.model_validate({**card, "keys": [
            _key(view["key"], now, view=view) for view in card["rows"]]}) for card in cards],
        opencode_go=await opencode_go_stats(now) if get_settings().AGENT_OPENCODE_ENABLED else None,
        scopes=list(_KNOWN_SCOPES), catalogue=[
            *provider_catalogue(),
            CatalogueEntry(provider=_VIVIX, capabilities=[], default_scope=_VIVIX_SCOPE,
                           scopes=[_VIVIX_SCOPE], models={}, default_tier="paid",
                           routing_status="credential_only"),
        ])


@router.post("/keys", status_code=201)
async def console_provider_key_create(body: ProviderKeyCreate, request: Request,
                                      background: BackgroundTasks) -> ProviderKey:
    if not _is_known_provider(body.provider):
        raise HTTPException(422, "Unknown provider")
    values = body.model_dump(exclude={"token", "scopes"})
    scopes = body.scopes
    if body.provider == _VIVIX and "scopes" not in body.model_fields_set:
        scopes = [_VIVIX_SCOPE]
    if "tier" not in body.model_fields_set:
        values["tier"] = _required_tier(body.provider) or body.tier
    _validate_tier(body.provider, values["tier"])
    clear = _token(body.token)
    row = ApiKeyRow(**values, scopes=_scopes(body.provider, scopes),
                    token_encrypted=encrypt(clear))
    try:
        async with get_session() as session:
            session.add(row)
            await session.flush()
            session.add(_audit(request, "key.create", row, scopes=row.scopes, tier=row.tier))
    except IntegrityError:
        raise HTTPException(409, "A key with that label already exists for this provider") from None
    if row.provider != _VIVIX:
        background.add_task(discover_and_store, row.id, row.provider, clear,
                            account_id=row.account_id, expected_ciphertext=row.token_encrypted)
    return _key(row, _now())


@router.patch("/keys/{key_id}")
async def console_provider_key_patch(key_id: KeyId, body: ProviderKeyPatch, request: Request,
                                     background: BackgroundTasks) -> ProviderKey:
    changes = body.model_dump(exclude_unset=True, exclude={"token"})
    required_fields = {"label", "tier", "scopes", "is_reserve", "is_active", "token"}
    if any(getattr(body, name) is None for name in required_fields & body.model_fields_set):
        raise HTTPException(422, "Required key fields cannot be cleared")
    if not changes and body.token is None:
        raise HTTPException(422, "Provide at least one field to change")
    clear = _token(body.token) if body.token else None
    try:
        async with get_session() as session:
            row = await _find(session, key_id, lock=True)
            if "scopes" in changes:
                changes["scopes"] = _scopes(row.provider, changes["scopes"])
            if "tier" in changes:
                _validate_tier(row.provider, changes["tier"])
            reenable = changes.get("is_active") is True and not row.is_active
            for name, value in changes.items():
                setattr(row, name, value)
            if clear is not None:
                row.token_encrypted = encrypt(clear)
                row.discovered_req_limit = row.discovered_tok_limit = row.limits_discovered_at = None
            if reenable or (clear is not None and row.is_active):
                row.is_alive = True
                row.error_count = 0
                row.cooldown_until = row.last_error = None
            action = "key.edit"
            if changes.keys() == {"is_active"} and clear is None:
                action = "key.enable" if row.is_active else "key.disable"
            session.add(_audit(request, action, row, fields=sorted(changes), token_rotated=clear is not None))
    except IntegrityError:
        raise HTTPException(409, "A key with that label already exists for this provider") from None
    if clear is not None and row.provider != _VIVIX:
        background.add_task(discover_and_store, row.id, row.provider, clear,
                            account_id=row.account_id, expected_ciphertext=row.token_encrypted)
    return _key(row, _now())


@router.delete("/keys/{key_id}", status_code=204)
async def console_provider_key_delete(key_id: KeyId, request: Request) -> Response:
    async with get_session() as session:
        row = await _find(session, key_id, lock=True)
        session.add(_audit(request, "key.delete", row))
        await session.delete(row)
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.post("/keys/{key_id}/test", response_model_exclude_unset=True)
async def console_provider_key_test(key_id: KeyId, request: Request) -> ProbeResult:
    async with get_session() as session:
        row = await _find(session, key_id)
    try:
        clear = decrypt(row.token_encrypted)
    except (InvalidToken, ValueError):
        result = ProbeResult(verdict="decrypt_failed", http_status=None)
    else:
        if row.provider == _VIVIX:
            result = await _probe_vivix(clear)
        else:
            verdict, code, _ = await probe(row.provider, clear, row.account_id, billable=row.tier == "paid")
            result = ProbeResult(verdict=verdict, http_status=code or None)
    async with get_session() as session:
        session.add(_audit(request, "key.test", row, verdict=result.verdict, http=result.http_status))
    return result
