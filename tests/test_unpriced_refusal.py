"""A paid call on a model with no price would reserve and book $0, so no cost cap
would ever apply to it: it is refused before any provider request
(REFUSE_UNPRICED_PAID_CALLS, on by default). Free-tier keys are not affected."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from aibroker.config import get_settings
from aibroker.providers.cost import has_known_price
from aibroker.providers.registry import models_for
from aibroker.routing.chains import CAPABILITY_CHAINS
from aibroker.services import attempt as att
from aibroker.services import llm_service as svc
from aibroker.services.attempt import Attempt, Flow, UnpricedModelError, run_attempt

UNPRICED = "anthropic/claude-not-priced-1"


# --- what counts as a price ----------------------------------------------------


@pytest.mark.parametrize("model", [
    UNPRICED,                  # LiteLLM answers 0/0 for it instead of failing
    "openai/gpt-not-priced",   # not in LiteLLM's map at all
    "nobody/model",
])
def test_unknown_model_has_no_price(model):
    assert not has_known_price(model)


@pytest.mark.parametrize("model", [
    "anthropic/claude-sonnet-5",                # LiteLLM map
    "deepseek/deepseek-flash",                  # registry override
    "gemini/gemini-3.8-flash-tts",              # override kept out of LiteLLM's map
    "groq/whisper-large-v3-turbo",              # per minute
    "openrouter/google/gemma-4-31b-it:free",    # declared free
    "local/qwen3vl",                            # self-hosted
])
def test_priced_or_declared_free_model_has_a_price(model):
    assert has_known_price(model)


def test_every_walked_model_has_a_price():
    """A chain model without a price would now fail on a paid key."""
    walked = {m for cap, chain in CAPABILITY_CHAINS.items()
              for provider in chain for m in models_for(provider, cap)}
    assert sorted(m for m in walked if not has_known_price(m)) == []


def test_refusal_is_the_default():
    assert get_settings().REFUSE_UNPRICED_PAID_CALLS is True


# --- the one key attempt -------------------------------------------------------


def _key(tier: str, key_id: int = 4):
    return SimpleNamespace(id=key_id, label=f"k{key_id}", tier=tier, provider="anthropic",
                           token_encrypted="x", account_id=None)


@pytest.fixture
def rig(monkeypatch):
    mocks = SimpleNamespace(record=AsyncMock(return_value=99),
                            reserve=AsyncMock(return_value="rid"),
                            release=AsyncMock(return_value=None))
    monkeypatch.setattr(att, "record_usage", mocks.record)
    monkeypatch.setattr(att, "reserve_cost", mocks.reserve)
    monkeypatch.setattr(att, "release_cost", mocks.release)
    monkeypatch.setattr(att, "decrypt", lambda t: "plain")
    monkeypatch.setattr(att.affinity, "note_success", AsyncMock())
    return mocks


def _call():
    return AsyncMock(return_value=("text", {"model": UNPRICED, "tokens_in": 1, "tokens_out": 1,
                                            "cost_usd": 0.0, "latency_ms": 1}))


def _attempt(key, call, **kw) -> Attempt:
    return Attempt(key=key, project=SimpleNamespace(id=1, name="p"), provider="anthropic",
                   model=UNPRICED, capability="chat:smart", workflow="w", call=call, **kw)


async def test_paid_call_on_an_unpriced_model_is_refused_before_any_request(rig):
    call = _call()
    res = await run_attempt(_attempt(_key("paid"), call))
    assert res.flow is Flow.NEXT_KEY
    assert isinstance(res.error, UnpricedModelError)
    assert UNPRICED in str(res.error) and "no price" in str(res.error)
    call.assert_not_awaited()
    rig.reserve.assert_not_awaited()
    row = rig.record.await_args.kwargs
    assert (row["status"], row["error_kind"], row["http_status"], row["cost_usd"]) == (
        "error", "UnpricedModel", None, 0.0)


@pytest.mark.parametrize("tier", ["free", "trial"])
async def test_a_key_that_costs_nothing_is_not_affected(rig, tier):
    call = _call()
    res = await run_attempt(_attempt(_key(tier), call))
    assert res.flow is Flow.SUCCESS
    call.assert_awaited_once()


async def test_flag_off_keeps_the_old_behaviour(rig, monkeypatch):
    monkeypatch.setattr(get_settings(), "REFUSE_UNPRICED_PAID_CALLS", False)
    call = _call()
    res = await run_attempt(_attempt(_key("paid"), call))
    assert res.flow is Flow.SUCCESS
    call.assert_awaited_once()


async def test_an_already_submitted_recovery_is_not_refused(rig):
    """reserve=False: the provider was called before; refusing would only lose the result."""
    call = _call()
    res = await run_attempt(_attempt(_key("paid"), call, reserve=False))
    assert res.flow is Flow.SUCCESS


# --- the walks -----------------------------------------------------------------


def _walk(monkeypatch, keys: dict):
    """One-provider walk on an unpriced model; `keys` maps require_tier -> key."""
    picks: list[str | None] = []

    async def fake_pick(provider, scope, **kw):
        picks.append(kw.get("require_tier"))
        return keys.get(kw.get("require_tier"))

    monkeypatch.setattr(svc, "pick_and_reserve", fake_pick)
    monkeypatch.setattr(svc, "model_for", lambda p, c: UNPRICED)
    monkeypatch.setattr(svc, "rotation_for", lambda p, c: ())
    monkeypatch.setattr(svc, "chain_for", lambda cap: ["anthropic"])
    monkeypatch.setattr(svc, "_max_keys", lambda p: 3)
    return picks


async def _chat():
    return await svc.run_chat(
        project=SimpleNamespace(id=1, name="p"), capability="chat:smart",
        messages=[{"role": "user", "content": "hi"}], model=None,
        max_tokens=16, temperature=0.1, response_format=None, workflow=None)


async def test_chat_falls_back_to_a_free_key_of_the_same_provider(rig, monkeypatch):
    picks = _walk(monkeypatch, {None: _key("paid", 1), "free": _key("free", 2)})
    monkeypatch.setattr(svc, "call_llm", _call())
    out = await _chat()
    assert out.text == "text" and out.key_label == "k2"
    assert picks == [None, "free"]


async def test_chat_with_only_paid_keys_fails_naming_the_model(rig, monkeypatch):
    _walk(monkeypatch, {None: _key("paid", 1)})
    call = _call()
    monkeypatch.setattr(svc, "call_llm", call)
    out = await _chat()
    assert isinstance(out, svc.RequestRejected)
    assert UNPRICED in out.message
    call.assert_not_awaited()


async def test_embed_tries_only_free_keys_after_a_refusal(rig, monkeypatch):
    picks = _walk(monkeypatch, {None: _key("paid", 1)})
    monkeypatch.setattr(svc, "resolve_pin", lambda *a: [SimpleNamespace(model=UNPRICED)])
    with pytest.raises(svc.EmbedFailed, match=UNPRICED):
        await svc.run_embed(project=SimpleNamespace(id=1, name="p"), provider="anthropic",
                            inputs=["x"], model=UNPRICED, workflow=None)
    assert picks == [None, "free"]


@pytest.mark.parametrize(("key_tier", "expected"), [("auto", [None, "free"]), ("paid", ["paid"])])
async def test_transcription_refusal_names_the_model(rig, monkeypatch, key_tier, expected):
    picks = _walk(monkeypatch, {None: _key("paid", 1), "paid": _key("paid", 1)})
    with pytest.raises(svc.TranscribeFailed, match=UNPRICED):
        await svc.run_transcribe(project=SimpleNamespace(id=1, name="p"), audio=b"a",
                                 filename="a.ogg", workflow=None, key_tier=key_tier)
    assert picks == expected
