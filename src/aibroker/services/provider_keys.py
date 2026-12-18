"""Provider keys for the owner console: list, add, change, test and delete.

The secret goes one way only: it is accepted on create/rotate, encrypted at once and never
returned, logged or audited. Every change carries the version the console last read, so a
concurrent edit is a 409 instead of a silent overwrite.
"""
from __future__ import annotations

import contextlib
import hashlib
from datetime import datetime
from typing import Any, Literal, Self

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from aibroker.crypto import decrypt, encrypt
from aibroker.db import get_session
from aibroker.db.models import ApiKeyRow, AuditLogRow
from aibroker.providers.auto_discover import discover_and_store
from aibroker.providers.health_probes import PROBE_TIMEOUT_S, probe
from aibroker.providers.registry import REGISTRY, paid_providers
from aibroker.routing.chains import usable_scopes_for_provider
from aibroker.services import vivix_runtime

ACTOR = "console:owner"
VERSION = r"^[0-9a-f]{64}$"
# Providers whose keys may be stored before any routing chain uses them. Vivix keys bind to
# its video ledger (services/vivix_jobs.py checks `llm:video`); no chain picks them yet.
KEY_ONLY_SCOPES: dict[str, tuple[str, ...]] = {"vivix": ("llm:video",)}
CAPS = ("daily_cost_cap_usd", "monthly_cost_cap_usd")
MANUAL = ("manual_req_limit", "manual_tok_limit", "manual_tok_in_limit", "manual_tok_out_limit")
_VIVIX_BALANCE = "https://api.vivix.ai/v1/balance"


def key_scopes(provider: str) -> list[str]:
    """Scopes a key of `provider` can carry: those a chain serves, or the key-only set."""
    return sorted(usable_scopes_for_provider(provider)) or list(KEY_ONLY_SCOPES.get(provider, ()))


def key_catalogue() -> list[dict[str, Any]]:
    """Providers a console key can be added for, with their scopes and default models."""
    paid = paid_providers()
    out = []
    for name, spec in REGISTRY.items():
        scopes = key_scopes(name)
        if not scopes:
            continue
        routed = bool(usable_scopes_for_provider(name)) or (
            name == "vivix" and vivix_runtime.get_runtime() is not None)
        out.append({"provider": name, "paid": name in paid, "routed": routed, "scopes": scopes,
                    "models": dict(spec.defaults), "probe": spec.probe is not None or name == "vivix",
                    "needs_account_id": bool(spec.probe and spec.probe.needs_account_id)})
    return sorted(out, key=lambda e: (not e["routed"], e["paid"], e["provider"]))


class _Limits(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    tier: Literal["free", "paid", "trial"] = "free"
    scopes: list[str] = Field(min_length=1, max_length=20)
    is_reserve: bool = False
    daily_cost_cap_usd: float | None = Field(default=None, ge=0)
    monthly_cost_cap_usd: float | None = Field(default=None, ge=0)
    manual_req_limit: int | None = Field(default=None, gt=0, le=2**53)
    manual_tok_limit: int | None = Field(default=None, gt=0, le=2**53)
    manual_tok_in_limit: int | None = Field(default=None, gt=0, le=2**53)
    manual_tok_out_limit: int | None = Field(default=None, gt=0, le=2**53)
    account_id: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")


class KeyCreate(_Limits):
    provider: str = Field(min_length=1, max_length=50)
    label: str = Field(min_length=1, max_length=100)
    token: SecretStr = Field(min_length=8, max_length=4096)


class KeyPatch(_Limits):
    """Only the fields sent change. `token` rotates the secret; null caps need confirm_clear."""
    version: str = Field(pattern=VERSION)
    label: str = Field(default="", min_length=1, max_length=100)
    tier: Literal["free", "paid", "trial"] = "free"
    scopes: list[str] = Field(default_factory=list, min_length=1, max_length=20)
    is_active: bool = True
    token: SecretStr | None = Field(default=None, min_length=8, max_length=4096)
    confirm_clear: bool = False

    def changes(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.model_fields_set - {"version", "confirm_clear"}}

    @model_validator(mode="after")
    def _check(self) -> Self:
        changes = self.changes()
        if not changes:
            raise ValueError("nothing to change")
        if "token" in changes and changes["token"] is None:
            raise ValueError("token cannot be cleared")
        if any(changes.get(k, 0) is None for k in CAPS) and not self.confirm_clear:
            raise ValueError("confirm removing a cost cap")
        return self


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _view(row: ApiKeyRow) -> dict[str, Any]:
    config = (row.provider, row.label, row.tier, list(row.scopes or []), row.is_active,
              row.is_reserve, row.account_id, *(getattr(row, k) for k in (*CAPS, *MANUAL)),
              hashlib.sha256(row.token_encrypted.encode()).hexdigest())
    return {
        "id": row.id, "provider": row.provider, "label": row.label, "tier": row.tier,
        "scopes": list(row.scopes or []), "is_active": row.is_active, "is_alive": row.is_alive,
        "is_reserve": row.is_reserve, "account_id": row.account_id,
        **{k: getattr(row, k) for k in (*CAPS, *MANUAL)},
        "daily_used": row.daily_used, "daily_cost_used_usd": row.daily_cost_used_usd,
        "monthly_cost_used_usd": row.monthly_cost_used_usd, "total_cost_usd": row.total_cost_usd,
        "error_count": row.error_count, "last_error": row.last_error,
        "cooldown_until": _iso(row.cooldown_until), "last_used_at": _iso(row.last_used_at),
        "last_alive_check_at": _iso(row.last_alive_check_at), "created_at": _iso(row.created_at),
        "version": hashlib.sha256(repr((row.id, *config)).encode()).hexdigest(),
    }


def _check_scopes(provider: str, scopes: list[str]) -> list[str]:
    allowed = key_scopes(provider)
    if not allowed:
        raise HTTPException(422, "Unknown provider or provider in no routing chain")
    clean = list(dict.fromkeys(s.strip() for s in scopes))
    if not clean or any(s not in allowed for s in clean):
        raise HTTPException(422, f"Scopes must be among: {', '.join(allowed)}")
    return clean


def _audit(action: str, row: ApiKeyRow, metadata: dict[str, Any]) -> AuditLogRow:
    return AuditLogRow(actor=ACTOR, action=action, target=f"{row.provider}/{row.label}",
                       metadata_={"key_id": row.id, **metadata})


async def list_keys() -> list[dict[str, Any]]:
    try:
        async with get_session() as db:
            rows = await db.scalars(select(ApiKeyRow).order_by(ApiKeyRow.provider, ApiKeyRow.id))
            return [_view(row) for row in rows]
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Keys unavailable") from exc


async def create_key(body: KeyCreate) -> dict[str, Any]:
    scopes = _check_scopes(body.provider, body.scopes)
    fields = body.model_dump(exclude={"provider", "label", "token", "scopes"})
    token = body.token.get_secret_value().strip()
    try:
        async with get_session() as db:
            exists = await db.scalar(select(ApiKeyRow.id).where(
                ApiKeyRow.provider == body.provider, ApiKeyRow.label == body.label))
            if exists is not None:
                raise HTTPException(409, "A key with this label exists: rotate it instead")
            row = ApiKeyRow(provider=body.provider, label=body.label, scopes=scopes,
                            token_encrypted=encrypt(token), **fields)
            db.add(row)
            await db.flush()
            db.add(_audit("key.added", row, {"tier": row.tier, "scopes": scopes,
                                             **{k: fields[k] for k in (*CAPS, *MANUAL)}}))
            await db.flush()
            view = _view(row)
    except IntegrityError as exc:
        raise HTTPException(409, "A key with this label exists: rotate it instead") from exc
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Could not save the key") from exc
    # Published free-tier limits, best effort, as the old add-key form did.
    with contextlib.suppress(Exception):
        await discover_and_store(view["id"], body.provider, token)
    return view


async def update_key(key_id: int, body: KeyPatch) -> dict[str, Any]:
    changes = body.changes()
    try:
        async with get_session() as db:
            row = await db.scalar(select(ApiKeyRow).where(ApiKeyRow.id == key_id).with_for_update())
            if row is None:
                raise HTTPException(404, "Key not found")
            if body.version != _view(row)["version"]:
                raise HTTPException(409, "Key changed")
            if "scopes" in changes:
                changes["scopes"] = _check_scopes(row.provider, changes["scopes"])
            token = changes.pop("token", None)
            diff = {k: [getattr(row, k), v] for k, v in changes.items() if getattr(row, k) != v}
            for k, (_, value) in diff.items():
                setattr(row, k, value)
            if token is not None:
                row.token_encrypted = encrypt(token.get_secret_value().strip())
            if token is not None or diff.get("is_active", [None, False])[1] is True:
                # A new secret or a re-enabled key gets another chance, as in the old dashboard.
                row.is_alive, row.error_count, row.last_error = True, 0, None
            if not diff and token is None:
                return _view(row)
            await db.flush()
            db.add(_audit("key.edit", row, {"changes": diff, "token_rotated": token is not None}))
            await db.flush()
            return _view(row)
    except IntegrityError as exc:
        raise HTTPException(409, "A key with this label exists") from exc
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Could not save the key") from exc


async def delete_key(key_id: int, version: str) -> None:
    try:
        async with get_session() as db:
            row = await db.scalar(select(ApiKeyRow).where(ApiKeyRow.id == key_id).with_for_update())
            if row is None:
                raise HTTPException(404, "Key not found")
            if version != _view(row)["version"]:
                raise HTTPException(409, "Key changed")
            db.add(_audit("key.delete", row, {}))
            await db.delete(row)
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Could not delete the key") from exc


async def _vivix_balance(token: str) -> tuple[str, int, str, list[dict[str, Any]]]:
    """Vivix answers errors inside a 200 envelope: only `code == 0` proves the key."""
    try:
        async with httpx.AsyncClient(timeout=PROBE_TIMEOUT_S, follow_redirects=False) as client:
            reply = await client.get(_VIVIX_BALANCE, headers={"Authorization": f"Bearer {token}"})
    except httpx.HTTPError as exc:
        return "neterr", 0, type(exc).__name__, []
    if reply.status_code in (401, 403):
        return "dead", reply.status_code, "auth failed", []
    if reply.status_code == 429:
        return "cooldown", 429, "rate limit", []
    try:
        data = reply.json()
    except ValueError:
        data = None
    if reply.status_code != 200 or not isinstance(data, dict) or data.get("code") != 0:
        code = data.get("code") if isinstance(data, dict) else None
        verdict = "dead" if code in (10001, 10003) else "unknown"
        return verdict, reply.status_code, f"vivix code {code}" if code is not None else "inconclusive", []
    rows = (data.get("data") or {}).get("balances") or []
    balances = [{"scope": str(b.get("scope"))[:8], "available": b.get("available")}
                for b in rows if isinstance(b, dict)
                and isinstance(b.get("available"), int | float) and not isinstance(b.get("available"), bool)]
    return "alive", 200, "", balances


async def test_key(key_id: int) -> dict[str, Any]:
    """One cheap provider call now. Read-only: the monitor and real traffic own key state."""
    try:
        async with get_session() as db:
            row = await db.get(ApiKeyRow, key_id)
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Keys unavailable") from exc
    if row is None:
        raise HTTPException(404, "Key not found")
    try:
        token = decrypt(row.token_encrypted)
    except Exception as exc:
        raise HTTPException(500, "Stored key cannot be decrypted") from exc
    balances: list[dict[str, Any]] = []
    if row.provider == "vivix":
        verdict, status, hint, balances = await _vivix_balance(token)
    else:
        verdict, status, hint = await probe(row.provider, token, row.account_id,
                                            billable=row.tier == "paid")
    async with get_session() as db:
        db.add(_audit("key.test", row, {"verdict": verdict, "http": status}))
    # Provider hints can quote the request; keep them short and never echo the token.
    hint = (hint or "").replace(token, "***")[:120]
    return {"id": row.id, "verdict": verdict, "http_status": status, "hint": hint,
            "balances": balances}
