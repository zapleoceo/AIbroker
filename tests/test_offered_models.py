"""The models the subscription accounts offer, shown where a model is chosen, without touching routes."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from aibroker.agent.model_listing import LISTING_CURRENT_FOR
from aibroker.agent.offered_models import Offers, current_offers
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.model_models import BrokerModelRow
from aibroker.db.models import AgentLoginStatusRow
from aibroker.db.queue_models import RouteQueueRow, RouteQueueVersionRow
from aibroker.providers.catalog import listing
from aibroker.providers.registry import disabled_reason
from aibroker.providers.subscriptions import (
    VIDEO_MODEL,
    VIDEO_PROJECT,
    VIDEO_QUEUE,
    VIDEO_RESERVE,
    subscription_models,
    verified_subscription_ids,
)
from aibroker.services import model_refresh, route_queues
from tests.test_model_table import PATH, _row, console  # noqa: F401 - the console fixture

SOL, GONE = "codex-sub/gpt-6.1-sol", "codex-sub/gpt-5.6-sol"


async def _offer(provider="codex-sub", account="owner", models=("gpt-6.1-sol", "gpt-6.3-astra"), *,
                 age=timedelta(0), logged_in=True, email="a@example.com"):
    now = datetime.now(UTC).replace(tzinfo=None)
    async with get_session() as db:
        await db.merge(AgentLoginStatusRow(
            provider=provider, account_id=account, logged_in=logged_in, email=email, checked_at=now,
            changed_at=now - timedelta(days=1),
            model_discovery=None if models is None else {"listing": {
                "checked_at": (now - age).isoformat(), "models": list(models)}}))


async def _offered(model):
    return (await current_offers()).offered(model)


async def test_only_a_current_list_says_that_a_model_is_not_offered(db):
    assert await _offered(SOL) is None                                  # nobody signed in
    await _offer()
    assert (await _offered(SOL), await _offered(GONE)) == (True, False)
    assert await _offered("claude-sub/claude-opus-5-5") is None
    for silent in ({"age": LISTING_CURRENT_FOR + timedelta(minutes=1)}, {"models": None},
                   {"email": None}, {"logged_in": False}):
        await _offer(**silent)
        assert (await _offered(SOL), await _offered(GONE)) == (None, None), silent


async def test_one_account_is_enough_and_a_silent_one_leaves_the_rest_unknown(db):
    opus, haiku = "claude-sub/claude-opus-5-5", "claude-sub/claude-haiku-5-5"
    await _offer("claude-sub", "owner", ["claude-opus-5-5"])
    await _offer("claude-sub", "claude-2", ["claude-haiku-5-5"])
    assert (await _offered(opus), await _offered(haiku)) == (True, True)
    await _offer("claude-sub", "claude-2", None)
    assert (await _offered(opus), await _offered(haiku)) == (True, None)
    await _offer("claude-sub", "claude-2", logged_in=False)
    assert await _offered(haiku) is False


def test_a_saved_model_stays_available_when_no_account_offers_it(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_SUBSCRIPTION_CODEX_ENABLED", True)
    monkeypatch.setattr(get_settings(), "AGENT_SUBSCRIPTION_MODELS",
                        '{"codex-sub":["gpt-6.1-sol","gpt-5.6-sol","gpt-6-sol"]}')
    monkeypatch.setattr(get_settings(), "AGENT_SUBSCRIPTION_VERIFIED_MODELS",
                        '{"codex-sub":["gpt-6.1-sol","gpt-5.6-sol"]}')

    def shown(offers):
        rows = {r["id"]: r for r in listing(offered=offers.offered)}
        return [(rows[m]["offered"], rows[m]["available"]) for m in (SOL, GONE, "codex-sub/gpt-6-sol")]

    offers = Offers(frozenset({SOL, "codex-sub/gpt-6-sol"}), frozenset({"codex-sub"}))
    # offered is not proven: the third model stays unavailable until it is verified
    assert shown(offers) == [(True, True), (False, True), (True, False)]
    assert shown(Offers()) == [(None, True), (None, True), (None, False)]


async def test_a_new_offered_model_is_shown_and_changes_no_route(console):  # noqa: F811
    before = [m.id for m in subscription_models()], verified_subscription_ids()
    await _offer()
    models = {m["id"]: m for m in (await console.get(PATH)).json()["models"]}
    new = models[VIDEO_MODEL]
    assert (new["source"], new["offered"], new["enabled"], new["usable"]) == ("account", True, False, False)
    assert new["probe"] == {"status": "never", "reason": None, "at": None} and new["can_probe"]
    assert models[SOL]["offered"] is True and models[GONE]["offered"] is False
    assert models["claude-sub/claude-sonnet-5-5"]["offered"] is None
    assert next(m for m in models.values() if m["provider"] == "gemini")["offered"] is None
    assert await _row(VIDEO_MODEL) is None                              # reading writes nothing
    await model_refresh.refresh()
    assert ([m.id for m in subscription_models()], verified_subscription_ids()) == before
    assert disabled_reason(VIDEO_MODEL) is None


async def test_the_owner_probes_an_offered_model_without_typing_it(console):  # noqa: F811
    body = {"id": VIDEO_MODEL}
    assert (await console.post(f"{PATH}/probe", json=body)).status_code == 404     # nobody offers it
    await _offer()
    assert (await console.patch(PATH, json={**body, "enabled": True})).status_code == 409
    assert await _row(VIDEO_MODEL) is None
    queued = (await console.post(f"{PATH}/probe", json=body)).json()
    assert (queued["source"], queued["probe"]["status"], queued["enabled"]) == ("owner", "queued", False)


@pytest.mark.parametrize("verified,steps", [(False, 2), (True, None)])
async def test_an_unproven_row_leaves_the_video_queue_whole(console, verified, steps):  # noqa: F811
    async with get_session() as db:
        db.add(BrokerModelRow(id=VIDEO_MODEL, provider="codex-sub", source="owner", pricing="subscription",
                              capabilities=["chat:fast"], enabled=False, verified=verified))
    await model_refresh.refresh()
    assert disabled_reason(VIDEO_MODEL)
    queue = RouteQueueRow(name=VIDEO_QUEUE, kind="request_type", owner_project_id=VIDEO_PROJECT, active_version=1)
    version = RouteQueueVersionRow(
        name=VIDEO_QUEUE, version=1, status="active", capability="vision", deadline_ms=90_000,
        json_required=False, data_policy="no_personal", steps=[
            {"provider": "codex-sub", "model": VIDEO_MODEL, "timeout_ms": 60_000},
            {"provider": "gemini", "model": VIDEO_RESERVE, "tier": "free", "timeout_ms": 30_000}])
    if steps:
        assert len(route_queues._from_rows(queue, version).steps) == steps
    else:                                                               # the owner's own switch
        with pytest.raises(route_queues.QueueInvalid):
            route_queues._from_rows(queue, version)


async def test_an_unreadable_status_table_is_unknown(db, monkeypatch):
    def broken():
        raise OSError("down")
    monkeypatch.setattr("aibroker.agent.offered_models.get_session", broken)
    assert await current_offers() == Offers()
    async with get_session() as session:
        assert list(await session.scalars(select(AgentLoginStatusRow))) == []
