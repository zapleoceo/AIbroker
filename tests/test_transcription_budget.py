"""A spent project/global budget on the transcription lane: the walk goes on with free keys,
and a queued job ends with the normal budget message and alert instead of burning retries."""
from __future__ import annotations

import base64
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from aibroker.db import get_session
from aibroker.db.models import ApiKeyRow, DeepJobRow, ProjectRow
from aibroker.routing.cost_guard import CostGuardError
from aibroker.services import job_queue, llm_service
from aibroker.services.deep_jobs import AUDIO_FIELD
from aibroker.services.llm_service import TranscribeBudgetExhausted, run_transcribe

PROJECT = SimpleNamespace(id=1, name="p")


def _key(tier: str, kid: int):
    return SimpleNamespace(id=kid, provider="groq", label="k", tier=tier,
                           token_encrypted="enc", account_id=None)


async def _add_key(kid: int, tier: str, *, scopes=("llm:audio",), alive: bool = True):
    async with get_session() as s:
        s.add(ApiKeyRow(id=kid, provider="groq", label=f"k{kid}", tier=tier,
                        scopes=list(scopes), token_encrypted="enc", is_alive=alive))


class _Walk:
    """run_transcribe over one mixed provider: the paid key is over the project budget,
    `free_key` is what a free-only pick returns."""

    def __init__(self, free_key=None, window: str = "daily", call=None):
        blocked = CostGuardError(kind="project", limit=1.0, used=1.0, attempted=0.1,
                                 window=window)

        async def pick(provider, *, require_tier=None, **kw):
            return free_key if require_tier == "free" else _key("paid", 1)

        async def reserve(*, api_key, **kw):
            if api_key.tier == "paid":
                raise blocked

        self.call = call or AsyncMock(return_value=("hello", {"cost_usd": 0.0, "latency_ms": 1}))
        self._patches = [
            patch.object(llm_service, "chain_for", lambda _: ["groq"]),
            patch.object(llm_service, "model_for", lambda p, c: "groq/whisper-large-v3"),
            patch.object(llm_service, "pick_and_reserve", pick),
            patch.object(llm_service, "estimate_transcription_cost", lambda *a: 0.1),
            patch.object(llm_service, "transcribe", self.call),
            patch("aibroker.services.attempt.reserve_cost", reserve),
            patch("aibroker.services.attempt.record_usage", AsyncMock(return_value=5)),
            patch("aibroker.services.attempt.audit", AsyncMock()),
            patch("aibroker.services.attempt.decrypt", lambda _: "plain"),
            patch("aibroker.services.attempt._penalize", AsyncMock(return_value="rate_limit")),
            patch("aibroker.services.attempt.affinity.note_success", AsyncMock()),
        ]

    def __enter__(self):
        self._stack = ExitStack()
        for p in self._patches:
            self._stack.enter_context(p)
        return self

    def __exit__(self, *exc):
        return self._stack.__exit__(*exc)


async def _run(key_tier: str = "auto"):
    return await run_transcribe(project=PROJECT, audio=b"x", filename="a.ogg",
                                workflow=None, key_tier=key_tier)


async def test_spent_budget_still_serves_from_a_free_key():
    with _Walk(free_key=_key("free", 2)) as walk:
        out = await _run()
    assert out.text == "hello"
    walk.call.assert_awaited_once()


async def test_spent_budget_without_any_free_key_is_final():
    await _add_key(1, "paid")
    await _add_key(2, "free", scopes=["llm:chat"])    # cannot transcribe
    await _add_key(3, "free", alive=False)            # dead, not merely cooling
    with _Walk(), pytest.raises(TranscribeBudgetExhausted, match="daily budget cap") as err:
        await _run()
    assert err.value.retryable is False and err.value.window == "daily"


async def test_zero_cap_says_paid_models_are_not_allowed():
    project = ProjectRow(id=PROJECT.id, name="zero", daily_cost_cap_usd=0.0)
    with _Walk(), pytest.raises(TranscribeBudgetExhausted) as err:
        await run_transcribe(project=project, audio=b"x", filename="a.ogg", workflow=None)
    assert "daily budget cap reached" in str(err.value)
    assert "paid models are not allowed" in str(err.value) and "UTC" not in str(err.value)


async def test_spent_budget_with_a_busy_free_key_is_retryable():
    await _add_key(2, "free")
    with _Walk(window="monthly"), \
         pytest.raises(TranscribeBudgetExhausted, match="monthly budget cap") as err:
        await _run()
    assert err.value.retryable is True and err.value.window == "monthly"


async def test_spent_budget_with_a_failing_free_key_is_retryable():
    await _add_key(2, "free")
    failing = AsyncMock(side_effect=RuntimeError("429"))
    with _Walk(free_key=_key("free", 2), call=failing), \
         pytest.raises(TranscribeBudgetExhausted) as err:
        await _run()
    assert err.value.retryable is True


async def test_spent_budget_on_a_paid_only_request_is_final():
    await _add_key(2, "free")
    with _Walk(free_key=_key("free", 2)) as walk, \
         pytest.raises(TranscribeBudgetExhausted) as err:
        await _run(key_tier="paid")
    assert err.value.retryable is False
    walk.call.assert_not_awaited()


# ─── the queued job ──────────────────────────────────────────────────────────


async def _execute(pid: int, run, retry_count: int = 0):
    async with get_session() as s:
        s.add(ProjectRow(id=pid, name=f"asr-cap-{pid}", project_key_hash="h",
                         project_key_prefix="pk_a", allowed_scopes=["llm:audio"]))
    row = DeepJobRow(id=1, project_id=pid, capability="transcription", status="running",
                     retry_count=retry_count,
                     request={AUDIO_FIELD: base64.b64encode(b"x").decode()})
    with patch.object(job_queue, "run_transcribe", run), \
         patch.object(job_queue, "_finish", AsyncMock()) as finish, \
         patch.object(job_queue, "_requeue_or_fail", AsyncMock()) as requeue, \
         patch.object(job_queue, "alert", AsyncMock()) as alert:
        await job_queue._execute(row)
    return finish, requeue, alert


def _assert_ended_on_budget(pid, finish, requeue, alert, window: str):
    requeue.assert_not_awaited()
    assert finish.await_args.kwargs["status"] == "error"
    assert finish.await_args.kwargs["error_message"] == llm_service.cap_message(window)
    assert alert.await_args.args[0] == f"budget:{pid}"
    assert window in alert.await_args.args[1]
    assert alert.await_args.kwargs["throttle_min"] == 24 * 60


@pytest.mark.parametrize("window", ["daily", "monthly"])
async def test_job_ends_at_once_when_nothing_free_can_serve(window):
    run = AsyncMock(side_effect=TranscribeBudgetExhausted(window, retryable=False))
    result = await _execute(990301, run)
    _assert_ended_on_budget(990301, *result, window)


async def test_job_is_retried_while_a_free_key_is_only_temporarily_missing():
    run = AsyncMock(side_effect=TranscribeBudgetExhausted("daily", retryable=True))
    finish, requeue, alert = await _execute(990302, run)
    requeue.assert_awaited_once()
    finish.assert_not_awaited()
    alert.assert_not_awaited()


async def test_job_out_of_retries_ends_with_the_budget_message_and_alert():
    run = AsyncMock(side_effect=TranscribeBudgetExhausted("daily", retryable=True))
    result = await _execute(990303, run, retry_count=job_queue._MAX_RETRIES)
    _assert_ended_on_budget(990303, *result, "daily")


async def test_job_without_a_key_right_now_is_still_retried():
    finish, requeue, alert = await _execute(990304, AsyncMock(return_value=None))
    requeue.assert_awaited_once()
    finish.assert_not_awaited()
    alert.assert_not_awaited()
