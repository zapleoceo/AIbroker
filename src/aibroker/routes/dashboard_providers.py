"""Provider registry and inventory shared by both owner interfaces."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from aibroker.providers.registry import default_models, spec_or_default
from aibroker.routes import dashboard_queries as q
from aibroker.routes import dashboard_views as views
from aibroker.routes.dashboard_data import _fetch_keys, _fetch_tokens_today
from aibroker.routing.chains import usable_scopes_for_provider


def provider_catalogue() -> list[dict[str, Any]]:
    """One entry per routable provider — drives the add-key drawer's provider
    picker, its scope boxes and its 'models the broker will use' hint."""
    out = []
    for p, models in default_models().items():
        usable = sorted(usable_scopes_for_provider(p))
        if not usable:
            continue          # in no chain (mistral since 2026-09-12): a key could never be picked
        caps = list(models)
        scope = ("llm:embed" if "embedding" in caps else
                 "llm:vision" if caps == ["vision"] else
                 "llm:deep" if caps == ["chat:deep"] else "llm:chat")
        out.append({"provider": p, "capabilities": caps,
                    "default_scope": scope if scope in usable else usable[0],
                    "default_tier": spec_or_default(p).required_key_tier or "free",
                    "scopes": usable, "models": models})
    order = ["cerebras", "groq", "gemini", "cohere", "openrouter", "deepseek", "openai",
             "anthropic", "voyage", "sambanova", "nvidia", "cloudflare", "zai", "local"]
    out.sort(key=lambda e: order.index(e["provider"]) if e["provider"] in order else 99)
    return out


async def provider_inventory(tz: ZoneInfo, now: datetime) -> tuple[list[dict], list[dict]]:
    """Build the provider and key view for a calendar day."""
    keys, tokens_today, act, act_1h, observed, cooldowns = await q.gather(
        _fetch_keys(), _fetch_tokens_today(tz), q.key_activity(now - timedelta(days=1)),
        q.provider_activity(now - timedelta(hours=1)),
        q.observed_model_stats(now - timedelta(days=7)), q.model_cooldowns(now))
    rows = views.build_key_rows(keys, tokens_today, act, now, cooldowns)
    cards = views.build_providers(views.group_by_provider(rows, act_1h), observed)
    return rows, cards
