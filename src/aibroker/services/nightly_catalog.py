"""Nightly catalog observations and conservative updates to OpenRouter's free pin list."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx
from cryptography.fernet import InvalidToken
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from aibroker import __version__
from aibroker.agent.login_status import stored_listing
from aibroker.crypto import decrypt
from aibroker.db import get_session
from aibroker.db.model_models import BrokerModelRow, BrokerProviderRow
from aibroker.db.models import AgentLoginStatusRow, ApiKeyRow, AuditLogRow
from aibroker.db.queue_models import RouteQueueRow
from aibroker.providers.model_table import code_model, code_provider
from aibroker.routing.chains import scope_for

log = logging.getLogger(__name__)
SOURCE = "https://openrouter.ai/api/v1/models"
ACTION = "catalog.nightly"
WITHDRAWN = "The source no longer confirms a compatible free text endpoint"
MODEL_ID = re.compile(r"[A-Za-z0-9._-]+/[A-Za-z0-9._:-]+")


# Fixed official hosts. Owner-configured compatible URLs have a separate key policy.
ACCOUNT_CATALOGS = {
    "openai": "https://api.openai.com/v1/models",
    "groq": "https://api.groq.com/openai/v1/models",
    "deepseek": "https://api.deepseek.com/models",
    "mistral": "https://api.mistral.ai/v1/models",
    "cerebras": "https://api.cerebras.ai/v1/models",
    "sambanova": "https://api.sambanova.ai/v1/models",
    "nvidia": "https://integrate.api.nvidia.com/v1/models",
    "zai": "https://api.z.ai/api/paas/v4/models",
    "anthropic": "https://api.anthropic.com/v1/models",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/models",
    "cohere": "https://api.cohere.com/v1/models",
    "elevenlabs": "https://api.elevenlabs.io/v1/models",
    "cloudflare": "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/models/search",
}

# These integration contracts publish their catalog as documentation.
DOCUMENT_CATALOGS = {
    "heygen": "https://developers.heygen.com/docs/models/heygen-video",
    "vivix": "https://docs.vivix.ai/overview/models",
    "voyage": "https://docs.voyageai.com/docs/embeddings",
}


# A key that the monitor has marked dead serves nothing, so its refusal says nothing about the catalog.
USABLE = (ApiKeyRow.is_active.is_(True), ApiKeyRow.is_alive.is_(True))


async def account_ids(client: httpx.AsyncClient, provider: str, encrypted: str,
                      account_id: str | None = None) -> set[str]:
    spec = code_provider(provider)
    if not spec or not spec.probe:
        raise ValueError("missing official credential binding")
    # Use only the registered header format; never run the health or billing probe.
    if provider == "cloudflare" and not re.fullmatch(r"[a-fA-F0-9]{32}", account_id or ""):
        raise ValueError("invalid Cloudflare account id")
    request = spec.probe.build(decrypt(encrypted), account_id)
    if not request:
        raise ValueError("missing provider account")
    headers = request[2]
    url = ACCOUNT_CATALOGS[provider].format(account_id=account_id)
    names: set[str] = set()
    params: dict[str, str] = {}
    seen_tokens: set[str] = set()
    for _ in range(100):
        response = await client.get(url, headers=headers, **({"params": params} if params else {}))
        response.raise_for_status()
        payload = response.json()
        token = None
        if provider == "cloudflare":
            if payload.get("success") is not True:
                raise ValueError("unconfirmed Workers AI catalog")
            data, field = payload["result"], "name"
            page = payload["result_info"]
            # No page count here, and total_count exceeds what is listed: read to an empty page.
            if data:
                token = str(page["page"] + 1)
        elif provider == "elevenlabs":
            data, field = payload, "model_id"
        elif provider in {"gemini", "cohere"}:
            data, field = payload["models"], "name"
            token = payload.get("nextPageToken" if provider == "gemini" else "next_page_token")
        else:
            data, field = payload["data"], "id"
            if payload.get("has_more"):
                if provider != "anthropic" or not payload.get("last_id"):
                    raise ValueError("incomplete model listing")
                token = payload["last_id"]
            if payload.get("next"):
                raise ValueError("incomplete model listing")
        if not isinstance(data, list):
            raise ValueError("invalid model listing")
        for model in data:
            name = model[field]
            if not isinstance(name, str) or not re.fullmatch(r"[@a-zA-Z0-9._:/-]{1,200}", name):
                raise ValueError("invalid model id")
            names.add(name.removeprefix("models/") if provider == "gemini" else name)
        if not token:
            return names
        if not isinstance(token, str) or token in seen_tokens:
            raise ValueError("invalid pagination")
        seen_tokens.add(token)
        param = {"anthropic": "after_id", "gemini": "pageToken", "cohere": "page_token",
                 "cloudflare": "page"}[provider]
        params = {param: token}
    raise ValueError("too many model pages")


async def account_catalogs(db: AsyncSession, connected: list[str],
                          prior: dict[str, Any]) -> dict[str, Any]:
    """IDs common to all active credentials. An incomplete page cannot retire a model."""
    result = {}
    async with httpx.AsyncClient(timeout=10) as client:
        for provider in sorted((ACCOUNT_CATALOGS.keys() | DOCUMENT_CATALOGS.keys()) & set(connected)):
            url = (ACCOUNT_CATALOGS | DOCUMENT_CATALOGS)[provider]
            previous = prior.get(provider, {})
            entry = {"source": url, "confirmed": previous.get("confirmed")}
            result[provider] = entry
            try:
                if provider in DOCUMENT_CATALOGS:
                    response = await client.get(url, headers={"Accept": "text/markdown, text/html"})
                    response.raise_for_status()
                    if not response.content.strip():
                        raise ValueError("empty source document")
                    entry["confirmed"] = {"at": datetime.now(UTC).isoformat(),
                                          "document_sha256": hashlib.sha256(response.content).hexdigest()}
                    old = previous.get("confirmed") or {}
                    entry["changed"] = old.get("document_sha256") != entry["confirmed"]["document_sha256"]
                    entry["status"] = "document_only"
                    continue
                keys = await db.execute(select(ApiKeyRow.token_encrypted, ApiKeyRow.account_id).where(
                    ApiKeyRow.provider == provider, *USABLE))
                common = None
                async with asyncio.timeout(30):
                    for encrypted, account in keys:
                        names = await account_ids(client, provider, encrypted, account)
                        common = names if common is None else common & names
                if common is None:
                    raise ValueError("no active provider credential")
                entry["confirmed"] = {"at": datetime.now(UTC).isoformat(), "ids": sorted(common)}
                entry["status"] = "ok"
            except (TimeoutError, httpx.HTTPError, InvalidToken, AttributeError, KeyError,
                    TypeError, ValueError) as exc:
                entry.update(status="warning", error=type(exc).__name__)
    return result


def schedule_slot(now: datetime, hour: int) -> str:
    local = now.astimezone(UTC) + timedelta(hours=7 - hour)
    return local.date().isoformat()


def free_pins(payload: dict[str, Any], today: date) -> dict[str, int]:
    """Only explicit free chat endpoints with confirmed text IO and zero listed charges."""
    data = payload["data"]
    if not isinstance(data, list) or not data:
        raise ValueError("empty catalog")
    pins = {}
    seen = set()
    for item in data:
        name = item["id"]
        if not isinstance(name, str) or name in seen:
            raise ValueError("ambiguous model id")
        seen.add(name)
        if not name.endswith(":free") or not MODEL_ID.fullmatch(name) or len(name) > 149:
            continue
        expires = item.get("expiration_date")
        if expires and date.fromisoformat(expires) <= today:
            continue
        prices = item["pricing"]
        arch = item["architecture"]
        if not isinstance(prices, dict) or not {"prompt", "completion"} <= prices.keys():
            raise ValueError("incomplete prices")
        charges = [Decimal(str(value)) for value in prices.values() if value is not None]
        if prices["prompt"] is None or prices["completion"] is None or not all(
            amount.is_finite() and amount >= 0 for amount in charges
        ):
            raise ValueError("invalid prices")
        inputs, outputs = arch["input_modalities"], arch["output_modalities"]
        context = item["context_length"]
        if (not isinstance(inputs, list) or not isinstance(outputs, list)
                or type(context) is not int or not 0 < context < 2**31):
            raise ValueError("incomplete capabilities")
        if not any(charges) and "text" in inputs and "text" in outputs:
            pins[name] = context
    return pins


async def latest(db: AsyncSession, *statuses: str) -> AuditLogRow | None:
    query = select(AuditLogRow).where(AuditLogRow.action == ACTION)
    if statuses:
        query = query.where(AuditLogRow.metadata_["status"].as_string().in_(statuses))
    return await db.scalar(query.order_by(AuditLogRow.id.desc()).limit(1))


async def status() -> dict[str, Any]:
    async with get_session() as db:
        last = await latest(db)
        success = await latest(db, "ok", "partial")
        rollback = await db.scalar(select(AuditLogRow).where(
            AuditLogRow.action == "catalog.rollback", AuditLogRow.target == str(last.id)
        ).order_by(AuditLogRow.id.desc()).limit(1)) if last else None
        running = None
        if db.get_bind().dialect.name == "postgresql":
            running = await db.scalar(text("""
                SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory'
                    AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
                    AND classid = 0 AND objid = 4204329 AND objsubid = 1 AND granted)
            """))
        return {"hour_ict": os.getenv("CATALOG_REFRESH_HOUR_ICT") or None, "running": running,
                "latest": last.metadata_ if last else None,
                "rollback": rollback.metadata_ if rollback else None,
                "last_success": success.metadata_["at"] if success else None}


async def refresh_openrouter(db: AsyncSession, now: datetime, receipt: dict[str, Any]) -> None:
    try:
        async with asyncio.timeout(60), httpx.AsyncClient(timeout=20) as client:
            response = await client.get(SOURCE)
            response.raise_for_status()
            payload = response.json()
            pins = free_pins(payload, now.date())
            eligible = set(pins)
            keys = list(await db.scalars(select(ApiKeyRow).where(
                ApiKeyRow.provider == "openrouter", *USABLE
            ).order_by(ApiKeyRow.id)))
            keys = [k for k in keys if scope_for("chat:code") in (k.scopes or [])]
            check_entitlements = bool(keys) and all(k.tier != "paid" for k in keys)
            if not check_entitlements:
                eligible.clear()
            else:
                for key in keys:
                    answer = await client.get(SOURCE + "/user", headers={
                        "Authorization": "Bearer " + decrypt(key.token_encrypted)})
                    answer.raise_for_status()
                    account_list = answer.json()
                    if account_list.get("data") == []:
                        receipt.update(status="warning", error="EmptyEntitlementList")
                        return
                    eligible.intersection_update(free_pins(account_list, now.date()))
            receipt["entitlement_source"] = SOURCE + "/user"
            receipt["eligible_free_pins"] = len(eligible)
    except (TimeoutError, httpx.HTTPError, InvalidToken, AttributeError, KeyError, TypeError, ValueError, InvalidOperation) as exc:
        receipt.update(status="warning", error=type(exc).__name__)
    else:
        if db.get_bind().dialect.name == "postgresql":
            await db.execute(text("SELECT pg_advisory_xact_lock(42042)"))
        rows = {r.id: r for r in await db.scalars(select(BrokerModelRow).where(
            BrokerModelRow.provider == "openrouter").with_for_update())}
        present = {"openrouter/" + m["id"] for m in payload["data"]}
        unconfirmed = {"openrouter/" + name for name in pins.keys() - eligible}
        if check_entitlements and any(
            row.source == "catalog" and row.verified and row.id in unconfirmed for row in rows.values()
        ):
            receipt.update(status="warning", error="IncompleteEntitlementList")
            return
        receipt["openrouter_last_success"] = now.isoformat()
        for name, context in sorted(pins.items()):
            mid = "openrouter/" + name
            if mid not in rows:
                if code_model(mid) is not None:
                    continue  # the API seeds this built-in model with its routing policy
                if name in eligible:
                    receipt["activated"].append(mid)
                db.add(BrokerModelRow(id=mid, provider="openrouter", source="catalog",
                                      pricing="free", capabilities=["chat:code"],
                                      context_tokens=context, enabled=name in eligible,
                                      verified=name in eligible))
                receipt["added"].append(mid)
            elif rows[mid].source == "catalog":
                row = rows[mid]
                if name in eligible and (row.probe_error == WITHDRAWN or (
                    row.enabled and not row.verified and row.probe_status == "never" and row.probe_error is None
                )):
                    row.verified = True
                    row.probe_error = None
                    receipt.setdefault("restored", []).append(mid)
                row.context_tokens = context
        for mid, row in rows.items():
            if (row.source == "catalog" and row.probe_error != WITHDRAWN and mid in present
                    and mid.removeprefix("openrouter/") not in pins):
                row.verified = False
                row.probe_error = WITHDRAWN
                receipt["disabled"].append(mid)


async def snapshot(db: AsyncSession, receipt: dict[str, Any], prior: dict[str, str]) -> None:
    await db.flush()
    # Hash only catalog fields, in stable order. No credentials or owner notes enter the log.
    inventory = {}
    for model in await db.scalars(select(BrokerModelRow).order_by(BrokerModelRow.id)):
        facts = [model.id, model.enabled, model.verified, sorted(model.capabilities),
                 model.context_tokens, model.pricing, model.input_usd_per_mtok,
                 model.output_usd_per_mtok, model.cache_read_usd_per_mtok,
                 model.usd_per_minute, model.usd_per_kchar, model.tools]
        inventory.setdefault(model.provider, []).append(facts)
    versions = {provider: hashlib.sha256(json.dumps(facts).encode()).hexdigest()
                for provider, facts in inventory.items()}
    receipt["provider_versions"] = versions
    receipt["catalog_version"] = hashlib.sha256(
        json.dumps(versions, sort_keys=True).encode()).hexdigest()
    receipt["queue_versions"] = dict((await db.execute(
        select(RouteQueueRow.name, RouteQueueRow.active_version)
        .where(RouteQueueRow.active_version.is_not(None)).order_by(RouteQueueRow.name)
    )).all())
    receipt["changed_providers"] = sorted(p for p in versions.keys() | prior.keys()
                                          if versions.get(p) != prior.get(p))


async def run(*, manual: bool = False) -> dict[str, Any]:
    setting = os.getenv("CATALOG_REFRESH_HOUR_ICT", "")
    if not setting and not manual:
        return {"status": "disabled"}
    hour = int(setting or "3")
    if not 0 <= hour <= 23:
        raise ValueError("CATALOG_REFRESH_HOUR_ICT must be 0..23")
    now = datetime.now(UTC)
    if not manual and (now.hour + 7) % 24 < hour:
        return {"status": "waiting"}
    slot = schedule_slot(now, hour)
    async with get_session() as db:
        if db.get_bind().dialect.name == "postgresql" and not await db.scalar(
            text("SELECT pg_try_advisory_xact_lock(4204329)")
        ):
            return {"status": "busy"}
        previous = await latest(db)
        attempt = 1
        if previous and previous.target == slot:
            receipt = previous.metadata_
            attempt = receipt.get("attempt", 1) + 1
            if receipt["status"] in {"ok", "partial"} or (
                not manual and (attempt > 3 or now - datetime.fromisoformat(receipt["at"]) < timedelta(minutes=10))
            ):
                return receipt
        active_keys = await db.scalars(select(ApiKeyRow.provider).where(
            ApiKeyRow.is_active.is_(True)).distinct())
        custom = await db.scalars(select(BrokerProviderRow.name))
        connected = sorted(set(active_keys) | set(custom))
        receipt = {"slot": slot, "attempt": attempt, "at": now.isoformat(), "status": "ok", "source": SOURCE,
                   "broker_version": __version__, "connected_api_providers": connected,
                   "added": [], "disabled": [], "activated": []}
        if previous and previous.target == slot:
            receipt["activated"] = list(previous.metadata_.get("activated", []))
        receipt["missing_catalog_sources"] = sorted(set(connected) - ACCOUNT_CATALOGS.keys() - DOCUMENT_CATALOGS.keys() - {"openrouter"})
        receipt["without_verified_pricing_and_capabilities"] = [p for p in connected if p != "openrouter"]
        receipt["openrouter_last_success"] = previous.metadata_.get("openrouter_last_success") if previous else None
        prior_accounts = previous.metadata_.get("account_catalogs", {}) if previous else {}
        accounts = await account_catalogs(db, connected, prior_accounts)
        receipt["account_catalogs"] = accounts
        subscriptions = []
        for login in await db.scalars(select(AgentLoginStatusRow).where(
            AgentLoginStatusRow.logged_in.is_(True)
        ).order_by(AgentLoginStatusRow.provider, AgentLoginStatusRow.account_id)):
            listing = stored_listing(login)
            subscriptions.append({"provider": login.provider, "account": login.account_id,
                                  "models": list(listing.models) if listing else None,
                                  "checked_at": listing.checked_at.isoformat() if listing else None})
        receipt["subscriptions"] = subscriptions
        if receipt["without_verified_pricing_and_capabilities"] or subscriptions:
            receipt["status"] = "partial"
        if "openrouter" in connected:
            await refresh_openrouter(db, now, receipt)
        if any(a["status"] == "warning" for a in accounts.values()):
            receipt["status"] = "warning"
        prior = previous.metadata_.get("provider_versions", {}) if previous else {}
        await snapshot(db, receipt, prior)
        db.add(AuditLogRow(actor="catalog-refresh", action=ACTION, target=slot, metadata_=receipt))
    log.log(logging.WARNING if receipt["status"] != "ok" else logging.INFO,
            "catalog refresh slot=%s status=%s version=%s added=%d withdrawn=%d",
            slot, receipt["status"], receipt["catalog_version"], len(receipt["added"]), len(receipt["disabled"]))
    return receipt


async def rollback_activations(version: str) -> dict[str, Any]:
    """Withdraw pins activated by the latest receipt. Retain rows, probes and usage history."""
    async with get_session() as db:
        if db.get_bind().dialect.name == "postgresql":
            await db.execute(text("SELECT pg_advisory_xact_lock(4204329)"))
        last = await latest(db)
        if last is None or last.metadata_.get("catalog_version") != version:
            return {"status": "version_conflict"}
        target = str(last.id)
        replay = await db.scalar(select(AuditLogRow).where(
            AuditLogRow.action == "catalog.rollback", AuditLogRow.target == target))
        if replay:
            return replay.metadata_
        disabled = []
        for mid in last.metadata_.get("activated", []):
            row = await db.get(BrokerModelRow, mid, with_for_update=True)
            if not row or row.source != "catalog" or not row.enabled or row.probe_status != "never":
                continue
            edited = await db.scalar(select(AuditLogRow.id).where(
                AuditLogRow.target == mid, AuditLogRow.id > last.id,
                AuditLogRow.action.in_(("model.enable", "model.disable", "model.edit"))).limit(1))
            if edited is None:
                row.enabled = False
                disabled.append(mid)
        result = {"status": "rolled_back", "catalog_version": version, "receipt_id": last.id,
                  "disabled": disabled}
        db.add(AuditLogRow(actor="catalog-refresh", action="catalog.rollback", target=target,
                           metadata_=result))
    return result
