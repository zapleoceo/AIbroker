"""CONSERVATIVE_RESERVATIONS: the pre-call hold counts dense text and low-bitrate
audio; routing estimates and booked costs stay as they were."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import aibroker.providers.gemini_live as gl
import aibroker.services.llm_service as svc
from aibroker.config import Settings, get_settings
from aibroker.providers.context_limits import (
    conservative_text_tokens,
    estimate_prompt_tokens,
    reservation_prompt_tokens,
)
from aibroker.providers.cost import (
    _estimate_audio_seconds,
    estimate_transcription_cost,
    whisper_cost,
)
from aibroker.routing import CostGuardError

LIVE = "gemini/gemini-3.8-live"
ASR = "openai/whisper-1"


def _flag(monkeypatch, on: bool) -> None:
    monkeypatch.setattr(get_settings(), "CONSERVATIVE_RESERVATIONS", on)


def _user(content):
    return [{"role": "user", "content": content}]


def test_the_flag_is_on_by_default():
    assert Settings.model_fields["CONSERVATIVE_RESERVATIONS"].default is True


# ─── text ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("char", "tokens"), [
    ("x", 1000),    # ASCII stays at 4 chars/token
    ("ж", 2000),    # Cyrillic: 2 chars/token
    ("é", 2000),
    ("語", 4000),   # CJK: a token per character
    ("한", 4000),
    ("ก", 4000),
    ("🙂", 4000),
])
def test_text_tokens_by_script(char, tokens):
    assert conservative_text_tokens(char * 4000) == tokens


def test_reservation_tokens_cover_every_part_of_the_prompt():
    messages = [
        {"role": "system", "content": "ж" * 400},
        {"role": "user", "content": [{"type": "text", "text": "語" * 400},
                                     {"type": "image_url", "image_url": {"url": "data:x"}}]},
        {"role": "assistant", "content": None,
         "tool_calls": [{"function": {"arguments": "ж" * 400}}]},
    ]
    legacy = estimate_prompt_tokens(messages)
    # 200 system + 400 CJK + 250 image proxy + 200 tool-call arguments, at least
    assert reservation_prompt_tokens(messages) >= 1050 > legacy


def test_ascii_reservation_equals_the_legacy_estimate():
    messages = _user("hello world " * 100)
    assert reservation_prompt_tokens(messages) == estimate_prompt_tokens(messages)


def test_tool_declarations_are_never_counted_below_the_legacy_rate():
    ascii_tools = [{"name": "f", "description": "d" * 600}]
    size = len(json.dumps(ascii_tools, ensure_ascii=False))
    assert reservation_prompt_tokens([], ascii_tools) == size // 3 + 1
    cjk_tools = [{"name": "f", "description": "語" * 600}]
    assert reservation_prompt_tokens([], cjk_tools) >= 600


# ─── audio ──────────────────────────────────────────────────────────────


def test_audio_hold_assumes_16_kbps(monkeypatch):
    minute_at_16k = 120_000
    _flag(monkeypatch, True)
    assert estimate_transcription_cost(ASR, minute_at_16k) == pytest.approx(
        whisper_cost(ASR, 60))
    _flag(monkeypatch, False)
    assert estimate_transcription_cost(ASR, minute_at_16k) == pytest.approx(
        whisper_cost(ASR, 30))


def test_booked_duration_fallback_is_unchanged(monkeypatch):
    _flag(monkeypatch, True)
    assert _estimate_audio_seconds(120_000) == 30


# ─── live ───────────────────────────────────────────────────────────────


def test_live_hold_rebills_instructions_and_tools_every_turn():
    bare = gl.estimate_live_cost(LIVE, 60)
    tools = [{"name": "hang_up", "description": "ж" * 100}]
    held = gl.estimate_live_cost(LIVE, 60, system="ж" * 2000, tools=tools)
    text = 1000 + reservation_prompt_tokens([], tools)
    assert held - bare == pytest.approx(6 * text * 0.75 / 1e6)   # a turn per 10 s
    # a started turn counts whole
    assert (gl.estimate_live_cost(LIVE, 61, system="ж" * 2000)
            - gl.estimate_live_cost(LIVE, 61)) == pytest.approx(7 * 1000 * 0.75 / 1e6)


def test_live_hold_without_instructions_is_unchanged():
    assert gl.estimate_live_cost(LIVE, 60, system="", tools=None) == pytest.approx(
        (60 * 32 * 3.0 + 60 * 25 * 12.0) / 1e6)


# ─── chat: the hold grows, routing does not ─────────────────────────────


async def _held_input_tokens(monkeypatch, text: str, tools=None) -> tuple[int, list[int]]:
    """(tokens priced into the hold, tokens seen by the size filter) of one chat."""
    priced: list[int] = []
    routed: list[int] = []

    async def fake_pick(provider, **kw):
        return SimpleNamespace(id=1, label="k", tier="paid", provider=provider,
                               token_encrypted="x", account_id=None)

    async def fake_reserve(**kw):
        raise CostGuardError("project", 0.5, 0.5, 0.001)

    async def fake_record(**kw):
        return 1

    async def fake_audit(**kw):
        return None

    async def fake_filter(chain, est_tokens, capability):
        routed.append(est_tokens)
        return chain

    def fake_estimate(model, tokens_in, tokens_out):
        priced.append(tokens_in)
        return 0.001

    monkeypatch.setattr(svc, "pick_and_reserve", fake_pick)
    monkeypatch.setattr("aibroker.services.attempt.reserve_cost", fake_reserve)
    monkeypatch.setattr("aibroker.services.attempt.record_usage", fake_record)
    monkeypatch.setattr("aibroker.services.attempt.audit", fake_audit)
    monkeypatch.setattr(svc, "_size_filtered", fake_filter)
    monkeypatch.setattr(svc, "model_for", lambda p, c: f"{p}/model")
    monkeypatch.setattr(svc, "chain_for", lambda cap: ["deepseek"])
    monkeypatch.setattr(svc, "estimate_llm_cost", fake_estimate)
    await svc.run_chat(
        project=SimpleNamespace(id=7, name="p"), capability="chat:fast",
        messages=_user(text), model=None, max_tokens=64, temperature=0.7,
        response_format=None, workflow="w", key_tier="paid", tools=tools,
    )
    return priced[0], routed


@pytest.mark.parametrize(("on", "held"), [(True, 200), (False, 100)])
async def test_chat_hold_follows_the_flag(monkeypatch, on, held):
    _flag(monkeypatch, on)
    priced, routed = await _held_input_tokens(monkeypatch, "щ" * 400)
    assert priced == held
    assert routed == [100]
