"""The owner's model table (migration 042) for the console: list, add, probe, switch on and off.

A new model of a known provider starts switched off, gets one short real call and is switched on when
the call succeeds; it can then be pinned and put into any queue. A provider with a standard
OpenAI-compatible interface is added by its address and a reference to an existing key. A credential
is never returned, logged or written here. Reading the table back: services/model_refresh.py.
"""
from __future__ import annotations

import ipaddress
import logging
import re
from datetime import UTC, datetime
from typing import Annotated, Any
from urllib.parse import urlsplit

from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from aibroker.agent.account_choices import OPENCODE
from aibroker.agent.offered_models import Offers, current_offers
from aibroker.config import get_settings
from aibroker.crypto import decrypt
from aibroker.db import get_session
from aibroker.db.model_models import BrokerModelRow, BrokerProviderRow
from aibroker.db.models import ApiKeyRow, AuditLogRow
from aibroker.providers.adapters import extra_for_provider
from aibroker.providers.catalog import price_info
from aibroker.providers.cost import bills_on_free_key, has_known_price, owner_price_cost
from aibroker.providers.model_table import (
    PRICE_FACTS,
    SUBSCRIPTIONS,
    code_model,
    code_provider,
    is_compatible_provider,
    key_slot,
    spec_for,
)
from aibroker.providers.provider_errors import classify_provider_error, http_status_of
from aibroker.providers.public_errors import public_detail, public_error
from aibroker.providers.registry import ModelSpec
from aibroker.providers.subscriptions import CHAT_CAPABILITIES
from aibroker.providers.transport import call_llm, embed
from aibroker.routing.chains import CHAT_FAMILY, scope_for
from aibroker.routing.selector import record_usage
from aibroker.services.model_refresh import as_model_row, refresh
from aibroker.services.nightly_catalog import WITHDRAWN
from aibroker.telemetry.management_actor import is_hub, management_actor

log = logging.getLogger(__name__)
PROBE_TIMEOUT_S = 40.0
PROBE_KEYS = 3               # another key is tried only when the failure was the key's own
MAX_MODEL_ID = 100           # usage_log.model
_TAIL = re.compile(r"[A-Za-z0-9@][A-Za-z0-9_.:@/-]*")
_SUBSCRIPTION_TAIL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_HOST = re.compile(r"(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]")
_CHAT_LANES = frozenset(CHAT_CAPABILITIES - {"chat:deep"})
_RESERVED = frozenset({*SUBSCRIPTIONS, "openai_like", "vivix"})

Rate = Annotated[float, Field(ge=0, le=100_000, allow_inf_nan=False)]
ModelId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=160)]


class PriceIn(BaseModel):
    """USD per million tokens. 0 / 0 means the model is free."""
    model_config = ConfigDict(extra="forbid")
    input_usd_per_mtok: Rate
    output_usd_per_mtok: Rate
    cache_read_usd_per_mtok: Rate | None = None


class AbilitiesIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: bool = True
    vision: bool = False
    tools: bool = False
    embeddings: bool = False
    context_tokens: int | None = Field(default=None, ge=256, le=100_000_000)


class ModelIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: str = Field(min_length=1, max_length=50)
    model: ModelId
    price: PriceIn | None = None
    abilities: AbilitiesIn = Field(default_factory=AbilitiesIn)
    note: str = Field(default="", max_length=500)


class ModelPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: ModelId
    enabled: bool | None = None
    price: PriceIn | None = None
    abilities: AbilitiesIn | None = None


class ProbeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: ModelId


class ProviderIn(BaseModel):
    """`key_id` is the id of a key already saved in the Broker, never the key itself."""
    model_config = ConfigDict(extra="forbid")
    base_url: str = Field(min_length=12, max_length=300)
    key_id: int | None = Field(default=None, gt=0, le=2**63 - 1)


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _audit(action: str, target: str, ip: str | None, **meta: Any) -> AuditLogRow:
    return AuditLogRow(actor=management_actor(), action=action, target=target, metadata_=meta, ip=ip)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() + "Z" if value else None


def _probeable(spec: ModelSpec) -> bool:
    """A model one short chat or embedding call can check."""
    if spec.provider in SUBSCRIPTIONS:
        return spec.provider != OPENCODE.provider       # its models come from its own list
    return spec.transport == "litellm" and bool(spec.capabilities & (CHAT_FAMILY | {"embedding"}))


def model_view(row: BrokerModelRow, offers: Offers) -> dict[str, Any]:
    """One row for the console. `offered`: whether a signed-in account offers a subscription model
    now; null when unknown and for every other model."""
    spec = spec_for(as_model_row(row))
    caps = spec.capabilities
    price = price_info(spec)
    return {
        "id": row.id, "provider": row.provider, "source": row.source,
        "enabled": row.enabled, "usable": row.enabled and row.verified,
        "offered": offers.offered(row.id) if row.provider in SUBSCRIPTIONS else None,
        "price": {**price, "known": price["kind"] != "unknown"},
        "abilities": {"text": bool(caps & CHAT_FAMILY), "vision": "vision" in caps, "tools": row.tools,
                      "embeddings": "embedding" in caps, "context_tokens": row.context_tokens},
        "capabilities": sorted(caps), "can_probe": _probeable(spec),
        "probe": {"status": row.probe_status, "reason": row.probe_error, "at": _iso(row.probed_at)},
        "note": row.note,
    }


def _offered_row(model_id: str, source: str) -> BrokerModelRow:
    """A model an account offers and the table does not have: off, nothing proven."""
    return BrokerModelRow(
        id=model_id, provider=model_id.partition("/")[0], source=source, pricing="subscription",
        capabilities=sorted(_CHAT_LANES), enabled=False, verified=False, probe_status="never", note="")


def _provider_view(name: str, row: BrokerProviderRow | None) -> dict[str, Any]:
    if row is not None:
        return {"name": name, "kind": "openai_compatible", "base_url": row.base_url, "key_id": row.key_id}
    return {"name": name, "kind": "subscription" if name in SUBSCRIPTIONS else "builtin",
            "base_url": None, "key_id": None}


def _addable(provider: str) -> bool:
    """A provider whose new models need no code: an ordinary chat or embedding call."""
    if provider == OPENCODE.provider:
        return False                    # services/model_refresh.py `sync_offered` fills it
    if provider in SUBSCRIPTIONS or is_compatible_provider(provider):
        return True
    spec = code_provider(provider)
    return spec is not None and any(_probeable(m) for m in spec.models.values())


async def list_models() -> dict[str, Any]:
    """The table, and the models the accounts offer that are not in it (`source: account`). Those are
    only shown: no row is written until the owner probes one."""
    offers = await current_offers()
    async with get_session() as db:
        rows = list(await db.scalars(select(BrokerModelRow)))
        providers = {p.name: p for p in await db.scalars(select(BrokerProviderRow))}
    rows += [_offered_row(m, "account") for m in offers.models - {r.id for r in rows}]
    rows.sort(key=lambda r: (r.provider, r.id))
    from aibroker.providers.registry import REGISTRY
    names = sorted({*providers, *(n for n in (*SUBSCRIPTIONS, *REGISTRY) if _addable(n))})
    return {"models": [model_view(r, offers) for r in rows],
            "providers": [_provider_view(n, providers.get(n)) for n in names]}


def _lanes(a: AbilitiesIn, current: frozenset[str] = frozenset()) -> list[str]:
    """The Broker's lanes for the abilities the owner ticked; lanes of other kinds stay."""
    if a.vision and not a.text:
        raise HTTPException(422, "A model with vision also needs text")
    lanes = {c for c in current if c not in CHAT_FAMILY and c not in ("vision", "embedding")}
    if a.text:
        lanes |= (current & CHAT_FAMILY) or _CHAT_LANES
    if a.vision:
        lanes.add("vision")
    if a.embeddings:
        lanes.add("embedding")
    if not lanes:
        raise HTTPException(422, "Tick text or embeddings")
    return sorted(lanes)


def _set_abilities(row: BrokerModelRow, a: AbilitiesIn) -> None:
    if row.provider in SUBSCRIPTIONS and (a.embeddings or not a.text):
        raise HTTPException(422, "A subscription model answers with text")
    row.capabilities = _lanes(a, frozenset(row.capabilities or ()))
    row.context_tokens = a.context_tokens
    # Client tools of a subscription model have their own live check, not this switch.
    row.tools = None if row.provider in SUBSCRIPTIONS else a.tools


def _set_price(row: BrokerModelRow, price: PriceIn | None) -> None:
    """The owner's price. Without one: the code's for a model of the code; for a new model LiteLLM's
    when it knows the model, else `unknown`."""
    code = code_model(row.id)
    if row.provider in SUBSCRIPTIONS:
        if price is not None:
            raise HTTPException(422, "A subscription model has no price per token")
        row.pricing = "subscription"
        return
    if price is not None and code is not None and (
            code.transport != "litellm" or code.pricing in ("per_minute", "per_character")):
        raise HTTPException(422, "The price of this model is not a plain price per token")
    if price is None and code is not None:
        for name in PRICE_FACTS:
            setattr(row, name, getattr(code, name))
        return
    row.input_usd_per_mtok = price.input_usd_per_mtok if price else None
    row.output_usd_per_mtok = price.output_usd_per_mtok if price else None
    row.cache_read_usd_per_mtok = price.cache_read_usd_per_mtok if price else None
    if price is not None:
        row.pricing = "override" if price.input_usd_per_mtok or price.output_usd_per_mtok else "free"
    else:
        new = row.probe_status == "never" and not row.verified
        row.pricing = "litellm" if new and has_known_price(row.id) else "unknown"


def _model_id(provider: str, typed: str) -> str:
    """The routing id: the provider's prefix and the model name as the provider writes it."""
    code = code_provider(provider)
    prefix = next(iter(code.models)).split("/", 1)[0] if code and code.models else provider
    tail = typed.removeprefix(f"{prefix}/")
    rule = _SUBSCRIPTION_TAIL if provider in SUBSCRIPTIONS else _TAIL
    model_id = f"{prefix}/{tail}"
    if not rule.fullmatch(tail) or "//" in tail or tail.endswith("/") or len(model_id) > MAX_MODEL_ID:
        raise HTTPException(422, "Invalid model name")
    return model_id


async def add_model(body: ModelIn, ip: str | None) -> dict[str, Any]:
    """Add a model (switched off) and probe it at once."""
    await refresh()                       # a provider added through the other web worker
    if not _addable(body.provider):
        raise HTTPException(422, "Unknown provider, or its models need code")
    model_id = _model_id(body.provider, body.model)
    row = BrokerModelRow(id=model_id, provider=body.provider, source="owner", pricing="unknown",
                         capabilities=[], enabled=False, verified=False, probe_status="never",
                         note=body.note)
    _set_abilities(row, body.abilities)
    _set_price(row, body.price)
    async with get_session() as db:
        if await db.get(BrokerModelRow, model_id) is not None or code_model(model_id) is not None:
            raise HTTPException(409, f"{model_id} is already in the list")
        db.add(row)
        db.add(_audit("model.add", model_id, ip, pricing=row.pricing, capabilities=row.capabilities))
    return await probe_model(model_id, ip)


async def _locked(db: AsyncSession, model_id: str, offers: Offers) -> BrokerModelRow:
    row = await db.get(BrokerModelRow, model_id, with_for_update=True)
    if row is None:
        if model_id not in offers.models:
            raise HTTPException(404, "Model not found")
        row = _offered_row(model_id, "owner")       # the owner acts on a model only listed so far
        db.add(row)
    return row


async def edit_model(body: ModelPatch, ip: str | None) -> dict[str, Any]:
    fields = body.model_fields_set - {"id"}
    if not fields or any(getattr(body, f) is None for f in fields - {"price"}):
        raise HTTPException(422, "Provide at least one field to change")
    offers = await current_offers()
    async with get_session() as db:
        row = await _locked(db, body.id, offers)
        if "abilities" in fields:
            _set_abilities(row, body.abilities)
        if "price" in fields:
            _set_price(row, body.price)
        if fields & {"abilities", "price"}:
            row.source = "owner"          # from now on a release does not overwrite these facts
        if "enabled" in fields:
            if body.enabled and not row.verified:
                raise HTTPException(409, "The model has not passed a probe yet: run the probe, "
                                         "it switches the model on when it succeeds")
            row.enabled = body.enabled
        action = "model.edit"
        if fields == {"enabled"}:
            action = "model.enable" if body.enabled else "model.disable"
        db.add(_audit(action, row.id, ip, fields=sorted(fields)))
        await db.flush()
        view = model_view(row, offers)
    await refresh()
    return view


async def _probe_keys(spec: ModelSpec) -> tuple[list[ApiKeyRow], str | None]:
    """Keys to try, free ones first, or why there is none. A paid key needs a known price."""
    slot = key_slot(spec.provider)
    where = ApiKeyRow.provider == spec.provider if slot is None else ApiKeyRow.id == slot
    async with get_session() as db:
        rows = list(await db.scalars(select(ApiKeyRow).where(
            where, ApiKeyRow.is_active.is_(True), ApiKeyRow.is_alive.is_(True)).order_by(ApiKeyRow.id)))
    if not rows:
        return [], f"no working key for {spec.provider}"
    scopes = {scope_for(c) for c in spec.capabilities}      # what a real request will need
    if not (rows := [k for k in rows if scopes & set(k.scopes or ())]):
        return [], f"no key of {spec.provider} has the scope {' or '.join(sorted(scopes))}"
    now = _now()
    ready = [k for k in rows if k.cooldown_until is None or k.cooldown_until <= now]
    if not ready:
        return [], f"every key of {spec.provider} is cooling down, try again later"
    priced = spec.pricing == "free" or spec.owner_price or has_known_price(spec.id)
    if get_settings().REFUSE_UNPRICED_PAID_CALLS and not priced:
        charged = spec.provider == "openrouter" and not spec.id.endswith(":free")
        ready = [k for k in ready if k.tier != "paid" and not charged]
        if not ready:
            return [], "the price is unknown: enter it, a paid key is not used without a price"
    return sorted(ready, key=lambda k: k.tier == "paid")[:PROBE_KEYS], None


async def _call(spec: ModelSpec, key: ApiKeyRow, clear: str) -> None:
    """One short real call, booked in the usage log like any other."""
    if spec.capabilities & CHAT_FAMILY:
        _, meta = await call_llm(
            model=spec.id, messages=[{"role": "user", "content": "Reply with exactly OK."}],
            api_key=clear, max_tokens=64, temperature=1.0, timeout=PROBE_TIMEOUT_S,
            extra=extra_for_provider(spec.provider, key.account_id))
    else:
        _, meta = await embed(model=spec.id, texts=["OK"], api_key=clear)
    tokens_in, tokens_out = meta.get("tokens_in") or 0, meta.get("tokens_out") or 0
    cost = owner_price_cost(spec, tokens_in, tokens_out) if spec.owner_price else meta.get("cost_usd") or 0.0
    billed = key.tier == "paid" or bills_on_free_key(spec.id) or (
        spec.provider == "openrouter" and spec.owner_price)
    try:
        await record_usage(
            api_key_id=key.id, project_id=None, lease_id=None, provider=spec.provider, model=spec.id,
            capability="probe", workflow="model-probe", tokens_in=tokens_in, tokens_out=tokens_out,
            cost_usd=cost if billed else 0.0, latency_ms=meta.get("latency_ms"), status="ok",
            error_kind=None, http_status=200)
    except Exception:  # noqa: BLE001 - the call was answered: the verdict stands
        log.exception("the probe of %s is missing from the usage log", spec.id)


async def _probe_api(spec: ModelSpec) -> str | None:
    """None when the model answered, else the reason for the owner (no key, no address)."""
    keys, reason = await _probe_keys(spec)
    for key in keys:
        clear = None
        try:
            clear = decrypt(key.token_encrypted)
            await _call(spec, key, clear)
            return None
        except (InvalidToken, UnicodeError):
            reason = "the saved key cannot be read"
        except Exception as exc:  # noqa: BLE001 - every provider failure becomes a reason
            detail = public_detail(exc)
            if clear:
                detail = detail.replace(clear, "[redacted]")
            reason = f"{public_error(exc, spec.provider)}: {detail}"[:400]
            log.info("model probe of %s failed (%s, HTTP %s)", spec.id, type(exc).__name__,
                     http_status_of(exc))
            if classify_provider_error(exc, spec.provider) not in ("auth", "rate_limit"):
                break
    return reason


async def probe_model(model_id: str, ip: str | None) -> dict[str, Any]:
    """One short call. A pass switches a new model on; a failure leaves it off with the reason. A
    model that already worked keeps its switch. A subscription model is probed by its own worker
    within seconds: the answer is then `queued`."""
    await refresh()
    offers = await current_offers()
    async with get_session() as db:
        row = await _locked(db, model_id, offers)
        if row.source == "catalog" and row.probe_error == WITHDRAWN:
            raise HTTPException(409, WITHDRAWN)
        spec = spec_for(as_model_row(row))
        if not _probeable(spec):
            raise HTTPException(422, "Only text and embedding models can be probed")
        if queued := row.provider in SUBSCRIPTIONS:
            row.probe_status, row.probe_error = "queued", None
            db.add(_audit("model.probe", model_id, ip, result="queued"))
            await db.flush()
            view = model_view(row, offers)
    if queued:
        return view
    reason = await _probe_api(spec)
    async with get_session() as db:
        row = await _locked(db, model_id, offers)
        if row.source == "catalog" and row.probe_error == WITHDRAWN:
            raise HTTPException(409, WITHDRAWN)
        row.probe_status, row.probe_error = ("ok", None) if reason is None else ("failed", reason)
        row.probed_at = _now()
        if reason is None:
            row.enabled = row.enabled or not row.verified
            row.verified = True
        elif not row.verified:
            row.enabled = False
        db.add(_audit("model.probe", model_id, ip, result=row.probe_status))
        await db.flush()
        view = model_view(row, offers)
    await refresh()
    return view


def _base_url(raw: str) -> str:
    """An https address of a public host, without credentials, query or fragment."""
    try:
        url = urlsplit(raw.strip())
        host, port = (url.hostname or "").lower(), url.port
    except ValueError:
        raise HTTPException(422, "Invalid base_url") from None
    try:
        ipaddress.ip_address(host)
        numeric = True
    except ValueError:
        numeric = False
    if (url.scheme != "https" or numeric or not _HOST.fullmatch(host)
            or host.endswith((".local", ".internal", ".localhost", ".lan", ".home.arpa"))
            or "@" in url.netloc or url.query or url.fragment or port not in (None, 443, 8443)
            or not re.fullmatch(r"(/[A-Za-z0-9._~-]+)*/?", url.path)):
        raise HTTPException(422, "base_url must be the https address of a public host, without "
                                 "a login, a query or a key in it")
    return f"https://{host}{f':{port}' if port else ''}{url.path.rstrip('/')}"


async def _keep_keys_home(db: AsyncSession, name: str, row: BrokerProviderRow | None, base_url: str,
                          key_id: int | None) -> None:
    """An agent of the hub may not point a saved key at an address of its choice: the next call would
    send the key there. The owner in the console may."""
    key = await db.get(ApiKeyRow, key_id) if key_id is not None else None
    if key is not None and key.provider != name:
        raise HTTPException(403, "The hub may only use a key saved for this provider")
    if row is not None and row.base_url == base_url:
        return
    if (row is not None and row.key_id is not None) or await db.scalar(
            select(ApiKeyRow.id).where(ApiKeyRow.provider == name).limit(1)) is not None:
        raise HTTPException(403, "The provider has a saved key: only the owner changes its address, "
                                 "in the console")


async def save_provider(name: str, body: ProviderIn, ip: str | None) -> dict[str, Any]:
    """Add an OpenAI-compatible provider or change its address or key. After a change its models
    are off until they pass a new probe: they would otherwise call an address nobody checked."""
    if code_provider(name) is not None or name in _RESERVED:
        raise HTTPException(409, "This provider is built in")
    base_url = _base_url(body.base_url)
    async with get_session() as db:
        if body.key_id is not None and await db.get(ApiKeyRow, body.key_id) is None:
            raise HTTPException(422, "There is no saved key with this key_id")
        row = await db.get(BrokerProviderRow, name, with_for_update=True)
        if is_hub():
            await _keep_keys_home(db, name, row, base_url, body.key_id)
        if row is None:
            row = BrokerProviderRow(name=name, base_url=base_url, key_id=body.key_id)
            db.add(row)
        elif (row.base_url, row.key_id) != (base_url, body.key_id):
            row.base_url, row.key_id = base_url, body.key_id
            for model in await db.scalars(select(BrokerModelRow).where(BrokerModelRow.provider == name)):
                model.enabled = model.verified = False
                model.probe_status, model.probe_error = "never", "the provider was changed: probe again"
        db.add(_audit("model_provider.save", name, ip, base_url=base_url, key_id=body.key_id))
        await db.flush()
        view = _provider_view(name, row)
    await refresh()
    return view
