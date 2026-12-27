"""Model catalog — what a caller may pin, and how a pin resolves.

Built from the provider registry (one ModelSpec per model), never hand-listed.

A pin is either a routing id (`gemini/gemini-2.5-flash`) or a bare canonical name
(`gpt-oss-120b`, served by several providers). Resolution is DETERMINISTIC: the
candidate (provider, model) pairs are ordered by `ProviderSpec.rank`, paid
providers last — never shuffled, never rotated. The walk then tries free-tier
keys of every candidate before any paid key (see services/llm_service).
"""
from __future__ import annotations

import difflib
from collections.abc import Callable
from dataclasses import dataclass

from aibroker.config import get_settings
from aibroker.providers.job_contract import job_request_contract
from aibroker.providers.model_scores import intelligence_index
from aibroker.providers.model_table import SUBSCRIPTIONS
from aibroker.providers.registry import (
    ModelSpec,
    all_models,
    disabled_reason,
    model_spec,
    spec_or_default,
)
from aibroker.providers.subscriptions import (
    subscription_model,
    subscription_model_evidence,
    subscription_model_verified,
    subscription_models,
    subscription_tools_accepted,
    subscription_tools_advertised,
)
from aibroker.routing.chains import CHAT_FAMILY

# Capabilities that are the same KIND of call: a model wired for one chat lane
# can legitimately be pinned on another (callers pin a specific gemini version).
_CHAT_FAMILY = CHAT_FAMILY


def capability_family(capability: str) -> str:
    return "chat" if capability in _CHAT_FAMILY else capability


def canonical_name(model_id: str) -> str:
    """`groq/openai/gpt-oss-120b` / `cloudflare/@cf/openai/gpt-oss-120b` ->
    `gpt-oss-120b`: last path segment, lower-cased, `:free` dropped."""
    tail = model_id.split("/", 1)[-1]
    return tail.rsplit("/", 1)[-1].lower().removesuffix(":free")


@dataclass(frozen=True, slots=True)
class PinTarget:
    provider: str
    model: str          # routing id to send to that provider


class UnknownModel(ValueError):
    """The pinned model is not in the catalog (or does not serve the capability)."""

    def __init__(self, model: str, suggestions: list[str], reason: str = "") -> None:
        self.model = model
        self.suggestions = suggestions
        text = reason or f"unknown model {model!r}"
        if suggestions:
            text += f"; did you mean: {', '.join(suggestions)}"
        text += " (GET /v1/models lists every pin-able id)"
        super().__init__(text)


def _serves(spec: ModelSpec, capability: str) -> bool:
    family = capability_family(capability)
    return any(capability_family(c) == family for c in spec.capabilities)


def _order(specs: list[ModelSpec]) -> list[ModelSpec]:
    return sorted(specs, key=lambda m: (spec_or_default(m.provider).paid,
                                        spec_or_default(m.provider).rank, m.id))


def pinnable_models() -> list[ModelSpec]:
    """Every model a caller can pin: wired for at least one capability."""
    return _order([m for m in [*all_models(), *subscription_models()] if m.capabilities])


def _suggest(model: str, pool: list[ModelSpec]) -> list[str]:
    names = {m.id: m.id for m in pool} | {canonical_name(m.id): canonical_name(m.id) for m in pool}
    return difflib.get_close_matches(model.lower(), [n.lower() for n in names], n=3, cutoff=0.5)


def resolve_pin(model: str, capability: str, chain: list[str]) -> list[PinTarget]:
    """Ordered (provider, model) targets for a pinned `model` on `capability`.

    `chain` is the capability's provider chain: a model whose provider is not in
    it cannot serve the lane. Raises UnknownModel (-> HTTP 400) with suggestions
    when nothing matches."""
    name = model.strip()
    exact = model_spec(name) or subscription_model(name)
    if exact is not None:
        matches = [exact]
    else:
        key = name.lower().removesuffix(":free")
        matches = [m for m in pinnable_models() if m.provider not in SUBSCRIPTIONS
                   if canonical_name(m.id) == key
                   or m.id.split("/", 1)[-1].lower().removesuffix(":free") == key]
    if not matches and (off := disabled_reason(name)):
        raise UnknownModel(model, [], f"model {model!r} is switched off: {off}")
    if not matches:
        raise UnknownModel(model, _suggest(name, pinnable_models()))
    servable = [m for m in matches if _serves(m, capability)]
    if not servable:
        raise UnknownModel(
            model, [], f"model {model!r} does not serve {capability}")
    served = [m for m in _order(servable) if m.provider in chain]
    if not served:
        raise UnknownModel(
            model, [], f"model {model!r} is not served by any provider of the "
                       f"{capability} chain ({', '.join(chain)})")
    return [PinTarget(m.provider, m.id) for m in served]


def price_info(spec: ModelSpec) -> dict[str, object]:
    """Price summary for the listing. litellm-priced models are read lazily from
    litellm's map; a missing entry reports `kind: "unknown"` rather than guessing."""
    info: dict[str, object] = {"kind": spec.pricing}
    if spec.pricing == "litellm":
        try:
            import litellm
            mi = litellm.get_model_info(spec.id)
            inp, out = mi.get("input_cost_per_token"), mi.get("output_cost_per_token")
            info["input_usd_per_mtok"] = round(inp * 1e6, 6) if inp is not None else None
            info["output_usd_per_mtok"] = round(out * 1e6, 6) if out is not None else None
        except Exception:  # noqa: BLE001 — not in litellm's map
            info["kind"] = "unknown"
    elif spec.pricing == "override":
        info["input_usd_per_mtok"] = spec.input_usd_per_mtok
        info["output_usd_per_mtok"] = spec.output_usd_per_mtok
    elif spec.pricing == "per_minute":
        info["usd_per_minute"] = spec.usd_per_minute
    elif spec.pricing == "per_character":
        info["usd_per_kchar"] = spec.usd_per_kchar
    elif spec.pricing == "subscription":
        info["input_usd_per_mtok"] = 0.0
        info["output_usd_per_mtok"] = 0.0
        info["subscription_fee_excluded"] = True
    return info


def input_modalities(spec: ModelSpec) -> list[str] | None:
    """Input types accepted by the Broker on this model's configured lanes."""
    if "vision" in spec.capabilities:
        return ["text", "image", *(k for k in ("video", "pdf") if k in spec.media_inputs)]
    if "image" in spec.capabilities:
        return ["text", "image"]
    if "live" in spec.capabilities:
        return ["audio", *(["video"] if "video" in spec.media_inputs else [])]
    if "transcription" in spec.capabilities:
        return ["audio"]
    if "speech" in spec.capabilities:
        return ["text"]
    if "video" in spec.capabilities:
        return ["text", "image"]
    if spec.pricing == "subscription" or "embedding" in spec.capabilities or any(
        capability_family(cap) == "chat" for cap in spec.capabilities
    ):
        return ["text"]
    return None


def output_modalities(spec: ModelSpec) -> list[str] | None:
    """Output types the Broker returns on this model's lanes: ["text", "image"] only for a Codex
    model whose image generation was verified live (PNG in the job's `files`)."""
    from aibroker.providers.subscriptions import subscription_image_output_verified

    if spec.pricing == "subscription" and subscription_image_output_verified(spec.id):
        return ["text", "image"]
    if "speech" in spec.capabilities or "live" in spec.capabilities:
        return ["audio"]
    if "video" in spec.capabilities:
        return ["video"]
    if "image" in spec.capabilities:
        return ["image"]
    if spec.pricing == "subscription" or "transcription" in spec.capabilities or any(
        capability_family(cap) == "chat" for cap in spec.capabilities
    ):
        return ["text"]
    return None


def supports_tools(spec: ModelSpec, project_id: int | None = None) -> bool | None:
    """Native tools require both a Broker-enabled adapter and model support."""
    from aibroker.services.tool_contract import TOOL_PROVIDERS

    if spec.provider in SUBSCRIPTIONS:
        return subscription_tools_advertised(spec.id, project_id)
    if (spec.provider not in TOOL_PROVIDERS or spec.transport != "litellm"
            or not any(capability_family(cap) == "chat" for cap in spec.capabilities)):
        return False
    if spec.tools is not None:
        return spec.tools
    try:
        import litellm
        value = litellm.get_model_info(spec.id).get("supports_function_calling")
    except Exception:  # noqa: BLE001 - absent from the model map means unverified
        return None
    return value if isinstance(value, bool) else None


def listing(project_id: int | None = None,
            codex_auth_available: bool = True,
            offered: Callable[[str], bool | None] = lambda _: None) -> list[dict[str, object]]:
    """The GET /v1/models payload rows (OpenAI-style `data` entries). `offered`: whether an account
    offers a subscription model now (agent/offered_models.py), None when unknown. It never changes
    `available`: clients refuse saved settings by that field."""
    rows = []
    evidence = subscription_model_evidence()
    for m in pinnable_models():
        tool_support = supports_tools(m, project_id)
        request_tools = tool_support
        if m.pricing == "subscription":
            request_tools = subscription_tools_accepted(m.id, project_id)
        also = [o.id for o in pinnable_models()
                if o.id != m.id and canonical_name(o.id) == canonical_name(m.id)]
        rows.append({
            "id": m.id,
            "object": "model",
            "owned_by": m.provider,
            "source": "broker",
            "billing_type": "subscription" if m.pricing == "subscription" else "api",
            "name": canonical_name(m.id),
            # Artificial Analysis Intelligence Index: exact name+version match only, else null.
            "intelligence_index": intelligence_index(canonical_name(m.id)),
            "capabilities": sorted(m.capabilities),
            "supports_tools": tool_support,
            "job_request": job_request_contract(m, request_tools),
            "modalities": input_modalities(m),
            "output_modalities": output_modalities(m),
            "also_served_by": also,
            "price": price_info(m),
            **({"offered": offered(m.id),
                "available": subscription_model_verified(m.id) and
               (m.provider != "codex-sub" or
                (get_settings().AGENT_SUBSCRIPTION_CODEX_ENABLED and codex_auth_available)) and
               (m.provider != "opencode-sub" or get_settings().opencode_runs)}
               if m.pricing == "subscription" else {}),
            **({"tested": m.id in evidence, "evidence": evidence.get(m.id)}
               if m.pricing == "subscription" else {}),
        })
    return rows

