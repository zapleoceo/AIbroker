"""The owner's model table laid over the provider registry (migration 042).

The list in the code (`providers/provider_specs/`, the subscription settings) is the seed: it fills
the table once and serves while the table is empty or cannot be read. When the table has rows,
`apply` rebuilds the in-memory REGISTRY from them, so every reader of the registry (routing, pins,
prices, the catalog) follows the table without knowing about it. Technical facts a table row does not
hold (transport, inline media, LiteLLM hints) stay with the code's entry for the model.

A leaf like the registry: no database, no litellm. Reading the table is services/model_refresh.py.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Any

from aibroker.providers.adapters import ProviderAdapter
from aibroker.providers.registry import (
    DISABLED_MODELS,
    REGISTRY,
    ModelSpec,
    ProbeSpec,
    ProviderSpec,
)

SUBSCRIPTIONS = ("claude-sub", "codex-sub", "opencode-sub")
_CUSTOM_RANK = 900


@dataclass(frozen=True, slots=True)
class ModelRow:
    """One row of broker_models."""
    id: str
    provider: str
    source: str
    pricing: str
    input_usd_per_mtok: float | None
    output_usd_per_mtok: float | None
    cache_read_usd_per_mtok: float | None
    usd_per_minute: float | None
    usd_per_kchar: float | None
    capabilities: tuple[str, ...]
    tools: bool | None
    context_tokens: int | None
    enabled: bool
    verified: bool
    note: str = ""
    probe_error: str | None = None


# What the list in the code decides for a row the owner never edited.
PRICE_FACTS = ("pricing", "input_usd_per_mtok", "output_usd_per_mtok", "cache_read_usd_per_mtok",
               "usd_per_minute", "usd_per_kchar")
SEED_FACTS = ("provider", *PRICE_FACTS, "capabilities", "tools", "context_tokens", "note")


@dataclass(frozen=True, slots=True)
class CompatibleProvider:
    """A provider with a standard OpenAI-compatible interface, added by its address."""
    name: str
    base_url: str
    key_id: int | None = None


class OpenAICompatibleAdapter(ProviderAdapter):
    """Sends every call of the provider to its own address in the OpenAI format."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url

    def wire(self, model: str) -> dict[str, Any]:
        return {"model": "openai/" + model.split("/", 1)[-1], "api_base": self.base_url}

    def prepare(self, model: str, kwargs: dict[str, Any], _capability: str | None = None) -> None:
        kwargs.update(self.wire(model))


_CODE: dict[str, ProviderSpec] = dict(REGISTRY)
_custom: dict[str, CompatibleProvider] = {}
_subscriptions: tuple[list[ModelSpec], frozenset[str]] | None = None
_applied: tuple[Any, ...] | None = None


def code_model(model_id: str) -> ModelSpec | None:
    """The code's own entry for an API model, whatever the table says."""
    return next((s.models[model_id] for s in _CODE.values() if model_id in s.models), None)


def code_provider(name: str) -> ProviderSpec | None:
    return _CODE.get(name)


def _seed(spec: ModelSpec, verified: bool) -> ModelRow:
    return ModelRow(
        id=spec.id, provider=spec.provider, source="code", pricing=spec.pricing,
        input_usd_per_mtok=spec.input_usd_per_mtok, output_usd_per_mtok=spec.output_usd_per_mtok,
        cache_read_usd_per_mtok=spec.cache_read_usd_per_mtok, usd_per_minute=spec.usd_per_minute,
        usd_per_kchar=spec.usd_per_kchar, capabilities=tuple(sorted(spec.capabilities)),
        tools=spec.tools, context_tokens=spec.context_tokens, enabled=True, verified=verified,
        note=spec.note)


def seed_rows() -> list[ModelRow]:
    """Today's list from the code and the subscription settings, as table rows. A subscription
    model that is only a candidate is seeded enabled but not verified: listed, not usable."""
    from aibroker.providers.subscriptions import configured_catalog

    models, verified = configured_catalog()
    return [*(_seed(m, True) for s in _CODE.values() for m in s.models.values()),
            *(_seed(m, m.id in verified) for m in models)]


def spec_for(row: ModelRow) -> ModelSpec:
    """The registry entry a row stands for."""
    prices = {name: getattr(row, name) for name in PRICE_FACTS}
    code = code_model(row.id)
    facts: dict[str, Any] = {
        **prices, "capabilities": frozenset(row.capabilities), "tools": row.tools,
        "context_tokens": row.context_tokens, "note": row.note,
        "owner_price": row.source in ("owner", "catalog") and row.pricing in ("override", "free")
                       and (code is None or prices != {n: getattr(code, n) for n in PRICE_FACTS}),
    }
    if code is not None:
        return replace(code, **facts)
    if row.provider in SUBSCRIPTIONS:
        return ModelSpec(id=row.id, provider=row.provider, transport="agent", register=False, **facts)
    return ModelSpec(id=row.id, provider=row.provider, register=False, **facts)


def _overlay(spec: ProviderSpec, rows: list[ModelRow]) -> ProviderSpec:
    by_id = {r.id: r for r in rows}
    order = [*spec.models, *sorted(by_id.keys() - spec.models.keys())]
    models = {mid: spec_for(by_id[mid]) if mid in by_id else spec.models[mid] for mid in order
              if mid not in by_id or (by_id[mid].enabled and by_id[mid].verified)}
    defaults, rotation = {}, {}
    for cap, primary in spec.defaults.items():
        pool = [m for m in (primary, *spec.rotation.get(cap, ())) if m in models]
        if pool:           # a switched-off default hands its lane to the next model of the rotation
            defaults[cap] = pool[0]
    for cap, extra in spec.rotation.items():
        if (kept := tuple(m for m in extra if m in models)) or not extra:
            rotation[cap] = kept
    return replace(spec, models=models, defaults=defaults, rotation=rotation)


def _compatible_spec(provider: CompatibleProvider, position: int) -> ProviderSpec:
    return ProviderSpec(
        name=provider.name, adapter=OpenAICompatibleAdapter(provider.base_url),
        probe=ProbeSpec(f"{provider.base_url}/models"), native_tools=True,
        rank=_CUSTOM_RANK + position)


OWNER_OFF = "switched off by the owner"


def _off_reason(row: ModelRow) -> str:
    if row.verified:
        return OWNER_OFF
    return f"its probe failed: {row.probe_error}" if row.probe_error else "it has not passed a probe yet"


def apply(models: Iterable[ModelRow], providers: Iterable[CompatibleProvider] = ()) -> bool:
    """Make the registry follow the table. True when something changed. No rows = the code's list."""
    global _applied, _subscriptions
    rows, compatible = tuple(models), tuple(sorted(providers, key=lambda p: p.name))
    if _applied == (rows, compatible):
        return False
    for name in _custom:
        REGISTRY.pop(name, None)
    _custom.clear()
    _custom.update({p.name: p for p in compatible if p.name not in _CODE and p.name not in SUBSCRIPTIONS})
    bases = {**_CODE, **{p.name: _compatible_spec(p, i) for i, p in enumerate(_custom.values())}}
    by_provider: dict[str, list[ModelRow]] = {}
    for row in rows:
        by_provider.setdefault(row.provider, []).append(row)
    for name, base in bases.items():
        REGISTRY[name] = _overlay(base, by_provider[name]) if name in by_provider else base
    subs = [r for r in rows if r.provider in SUBSCRIPTIONS]
    # In the table's order: seeds keep the order of the settings, see services/model_refresh.py.
    _subscriptions = ([spec_for(r) for r in subs if r.enabled],
                      frozenset(r.id for r in subs if r.enabled and r.verified)) if subs else None
    DISABLED_MODELS.clear()
    DISABLED_MODELS.update({
        r.id: _off_reason(r) for r in rows
        if not r.enabled or (not r.verified and r.provider not in SUBSCRIPTIONS)})
    _applied = (rows, compatible)
    return True


def reset() -> None:
    """Back to the list in the code."""
    global _applied
    if _applied is not None:
        apply(())
        _applied = None


def subscription_table() -> tuple[list[ModelSpec], frozenset[str]] | None:
    """(listed subscription models, ids proven to work) from the table; None: use the settings."""
    return _subscriptions


def is_compatible_provider(name: str) -> bool:
    return name in _custom


def key_slot(provider: str) -> int | None:
    """The api_keys id that serves an added provider, when it borrows an existing key."""
    entry = _custom.get(provider)
    return entry.key_id if entry else None
