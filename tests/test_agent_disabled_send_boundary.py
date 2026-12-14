"""Where the switch-off lands relative to the provider call: before anything is sent, after the
call is out, and on the claim -> call boundary. Real ledger and walk; only the provider is fake."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update

from aibroker.agent import events as ev
from aibroker.agent import executor
from aibroker.agent.fake import FakeAgentCLI
from aibroker.agent.registry import register_adapter
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.budget_models import BudgetReservationRow
from aibroker.db.media_models import MediaDispatchRow
from aibroker.db.models import ApiKeyRow, DeepJobRow, ProjectRow, UsageLogRow
from aibroker.db.vivix_models import VivixJobRow
from aibroker.providers import gemini_video
from aibroker.services import image_service, job_queue, llm_service, speech_jobs
from aibroker.services.media_dispatch import (
    RECONCILIATION_REQUIRED,
    UNKNOWN_OUTCOME,
    MediaDispatch,
)
from tests.test_agent_project_disabled import PID, _cap, _job, _project, _stored, _switch_off, _used
from tests.test_agent_worker import _adapters, _row, _run, cfg  # noqa: F401 - fixtures
from tests.test_media_dispatch import media_job as _media_job
from tests.test_media_resubmit_risk import mock_transport
from tests.test_routes_proxy import _make_project
from tests.test_speech_jobs import _TEST_WAV
from tests.test_speech_jobs import speech_job as _speech_job
from tests.test_vivix_billing import ledger as _ledger
from tests.test_vivix_jobs import BODY, client
from tests.test_vivix_jobs import binding as _binding
from tests.test_vivix_jobs import runtime as _runtime

media_job = _media_job
speech_job = _speech_job
binding = _binding
ledger = _ledger
runtime = _runtime

KINDS = {"chat": "chat:fast", "image": "image"}


@pytest.fixture
def walk(monkeypatch):
    """A paid chat or image job against the real walk and ledger. `on_pick` / `on_call` run at
    the key pick (the flag is visible before the call) and inside the provider call."""
    monkeypatch.setattr(get_settings(), "GLOBAL_DAILY_CAP_USD", 100)
    monkeypatch.setattr("aibroker.services.attempt.decrypt", lambda _: "FAKE")
    monkeypatch.setattr(llm_service, "chain_for", lambda cap: ["gemini"])
    monkeypatch.setattr(llm_service, "estimate_llm_cost", lambda *a, **k: 0.5)
    state = SimpleNamespace(on_pick=None, on_call=None, answer="hi", calls=0)

    async def pick(*a, **kw):
        if state.on_pick:
            await state.on_pick()
        async with get_session() as s:
            return await s.get(ApiKeyRow, 1)

    async def provider(**kw):
        state.calls += 1
        if state.on_call:
            await state.on_call()
        meta = {"model": kw["model"], "tokens_in": 1, "tokens_out": 1, "cost_usd": 0.25,
                "latency_ms": 5, "mime_type": "image/png", "cache_read_tokens": 0,
                "cache_write_tokens": 0}
        return (b"img" if "request" in kw else state.answer), meta

    monkeypatch.setattr(llm_service, "pick_and_reserve", pick)
    monkeypatch.setattr(llm_service, "call_llm", provider)
    monkeypatch.setattr(image_service, "pick_and_reserve", pick)
    monkeypatch.setattr(image_service, "generate_image", provider)
    return state


async def _paid_job(kind: str, *, active: bool = True, **over) -> DeepJobRow:
    await _project(active=active)
    async with get_session() as s:
        await s.execute(update(ProjectRow).values(
            daily_cost_cap_usd=10, allowed_scopes=["llm:chat", "llm:image"]))
        s.add(ApiKeyRow(id=1, provider="gemini", label="k", tier="paid", token_encrypted="FAKE",
                        account_id="a", scopes=["llm:chat", "llm:image"], daily_cost_cap_usd=10,
                        is_active=True, is_alive=True))
    return await _job(KINDS[kind], **over)


async def _money() -> tuple[list[str], list[float]]:
    async with get_session() as s:
        holds = (await s.scalars(select(BudgetReservationRow))).all()
        usage = (await s.scalars(select(UsageLogRow))).all()
    return [h.state for h in holds], [u.cost_usd for u in usage]


def _assert_nothing_sent(job: DeepJobRow) -> None:
    assert (job.status, job.error_message) == ("error", "project_disabled")


def _assert_sent_not_uncharged(job: DeepJobRow) -> None:
    assert job.status == "error"
    assert job.error_message.startswith("sent_call_not_retried: ")
    assert "may be billed" in job.error_message
    assert job.result_meta == {"error_class": "sent_call_not_retried"}


async def _vivix_row(state: str) -> None:
    async with get_session() as s:
        s.add(VivixJobRow(id="1", project_id=str(PID), account_id="a", version=0,
                          reserved_usd=Decimal("1.5"), settled_usd=Decimal(0),
                          body={"state": state}))


class TestDisabledBeforeSend:
    """Nothing went out: project_disabled, hold released, unit returned, no provider call."""

    @pytest.mark.parametrize("kind", sorted(KINDS))
    async def test_paid_job_makes_no_call_holds_nothing_and_returns_the_unit(self, walk, kind):
        await job_queue._execute(await _paid_job(kind, active=False))
        _assert_nothing_sent(await _stored())
        assert walk.calls == 0
        assert await _money() == ([], [])
        assert await _used() == 2

    async def test_prepared_speech_hold_is_released(self, speech_job, monkeypatch):
        row, picker = speech_job
        async with get_session() as s:
            key, project = await s.get(ApiKeyRow, 1), await s.get(ProjectRow, 1)
        await speech_jobs._SpeechDispatch(row, row.started_at, key, "m").prepare(project, 0.5)
        tts = AsyncMock()
        monkeypatch.setattr(speech_jobs, "synthesize_via_gemini", tts)
        await _cap(1)
        await _switch_off(1)
        await job_queue._execute(row)
        _assert_nothing_sent(await _stored())
        assert await _money() == (["released"], [])
        assert await _used(1) == 2
        picker.assert_not_awaited()
        tts.assert_not_awaited()

    async def test_prepared_vivix_hold_is_released(self):
        await _project()
        await _vivix_row("prepared")
        await job_queue._execute(await _job("video", request={"vivix": {}}))
        _assert_nothing_sent(await _stored())
        async with get_session() as s:
            assert (await s.get(VivixJobRow, "1")).reserved_usd == 0
        assert await _used() == 2


class TestDisabledAfterSend:
    """The call is out: the gate releases nothing and books nothing at $0, and no sent call is
    reported as a plain project_disabled."""

    @pytest.mark.parametrize("kind", sorted(KINDS))
    async def test_in_flight_answer_is_delivered_and_booked_at_real_cost(self, walk, kind):
        walk.on_call = _switch_off
        await job_queue._execute(await _paid_job(kind))
        job = await _stored()
        assert (job.status, job.error_message) == ("done", None)
        assert job.result_text and job.result_meta["cost_usd"] == 0.25
        assert await _money() == (["settled"], [0.25])
        assert walk.calls == 1 and await _used() == 3

    async def test_billed_but_rejected_answer_stays_booked_and_is_not_retried(self, walk):
        walk.on_call, walk.answer = _switch_off, "not json"    # billed InvalidJSON
        row = await _paid_job("chat")
        row.request = {**row.request, "response_format": {"type": "json_object"}}
        await job_queue._execute(row)
        _assert_sent_not_uncharged(await _stored())
        assert await _money() == (["settled"], [0.25])
        assert walk.calls == 1 and await _used() == 3

    @pytest.mark.parametrize("keys", [1, 2], ids=["last-key", "another-key"])
    @pytest.mark.parametrize("disabled", [False, True], ids=["active", "disabled"])
    @pytest.mark.parametrize("kind", sorted(KINDS))
    async def test_unanswered_call_is_booked_the_same_disabled_or_not(self, walk, monkeypatch,
                                                                      kind, disabled, keys):
        """A timeout is booked by the ordinary failed-attempt rule; the gate adds nothing."""
        requeue = AsyncMock()
        monkeypatch.setattr(job_queue, "_requeue_or_fail", requeue)
        monkeypatch.setattr("aibroker.services.attempt._penalize",
                            AsyncMock(return_value="error"))
        for module in (llm_service, image_service):
            monkeypatch.setattr(module, "_max_keys",
                                lambda provider: keys if disabled else 1)

        async def time_out():
            if disabled:
                await _switch_off()
            raise TimeoutError("no answer")

        walk.on_call = time_out
        await job_queue._execute(await _paid_job(kind))
        holds, costs = await _money()
        assert holds in (["released"], ["settled"]) and costs == [0.0] * len(costs)
        assert walk.calls == 1 and await _used() == 3
        if disabled:           # ended at once, never requeued into a plain project_disabled
            _assert_sent_not_uncharged(await _stored())
            requeue.assert_not_awaited()
        else:
            requeue.assert_awaited_once()

    async def test_job_of_an_interrupted_worker_is_not_reported_as_uncharged(self, walk):
        await job_queue._execute(await _paid_job("chat", active=False, worker_deaths=1))
        _assert_sent_not_uncharged(await _stored())
        assert walk.calls == 0 and await _used() == 3

    async def test_in_flight_speech_answer_is_delivered_and_booked(self, speech_job, monkeypatch):
        row, _ = speech_job

        async def tts(**_):
            await _switch_off(1)
            return _TEST_WAV, {"mime_type": "audio/wav", "cost_usd": 0.01, "latency_ms": 10}

        monkeypatch.setattr(speech_jobs, "synthesize_via_gemini", tts)
        await job_queue._execute(row)
        assert (await _stored()).status == "done"
        assert await _money() == (["settled"], [0.01])

    async def test_unanswered_speech_call_keeps_its_hold(self, speech_job, monkeypatch):
        row, _ = speech_job

        async def tts(**_):
            await _switch_off(1)
            raise TimeoutError("no answer")

        monkeypatch.setattr(speech_jobs, "synthesize_via_gemini", tts)
        await _cap(1)
        await job_queue._execute(row)
        assert (await _stored()).error_message == "speech_outcome_unknown"
        assert await _money() == (["held"], [])
        assert await _used(1) == 3

    @pytest.mark.parametrize(("failure", "error", "phase"), [
        ("known_id_poll_failure", RECONCILIATION_REQUIRED, "submitted"),
        ("lost_create_response", UNKNOWN_OUTCOME, "unknown"),
    ])
    async def test_sent_video_keeps_its_hold_until_reconciliation(self, media_job, monkeypatch,
                                                                  failure, error, phase):
        calls = mock_transport(monkeypatch, failure)
        original = gemini_video._send

        async def switch_off_then_send(*args):
            await _switch_off(1)
            return await original(*args)

        monkeypatch.setattr(gemini_video, "_send", switch_off_then_send)
        await job_queue._execute(await _stored())
        job = await _stored()
        assert job.status == "error" and job.error_message.startswith(error)
        async with get_session() as s:
            assert (await s.get(MediaDispatchRow, 1)).phase == phase
        assert await _money() == (["held"], [])
        assert [m for m, _ in calls] == ["POST"]

    @pytest.mark.parametrize("state", ["submitting", "submitted", "unknown", "terminal"])
    async def test_sent_vivix_keeps_its_hold_until_reconciliation(self, state):
        await _project()
        await _vivix_row(state)
        await job_queue._execute(await _job("video", request={"vivix": {}}))
        job = await _stored()
        assert (job.status, job.error_message) == (
            "error", "Vivix submission requires reconciliation")
        async with get_session() as s:
            held = await s.get(VivixJobRow, "1")
        assert (held.body["state"], held.reserved_usd) == (state, Decimal("1.5"))
        assert await _used() == 3

    async def test_agent_run_in_flight_is_not_interrupted(self, cfg):  # noqa: F811
        rid = await _run()
        run, _ = await _row(rid)

        class SwitchedOffWhileRunning(FakeAgentCLI):
            async def start(self, spec):
                await _switch_off(run.project_id)
                async for item in super().start(spec):
                    yield item

        register_adapter("agent:codex",
                         lambda: SwitchedOffWhileRunning([ev.RunCompleted(final_text="ok")]))
        assert await executor.execute_run(rid, cfg) == "completed"
        assert (await _row(rid))[1].status == "done"


class TestDisabledAtTheClaimCallBoundary:
    """After the claim check passed: visible before the call -> no call; once out -> as sent."""

    @pytest.mark.parametrize("kind", sorted(KINDS))
    async def test_flag_visible_before_the_call_means_no_call(self, walk, kind):
        walk.on_pick = _switch_off
        await job_queue._execute(await _paid_job(kind))
        _assert_nothing_sent(await _stored())
        assert walk.calls == 0
        assert await _money() == ([], [])
        assert await _used() == 2

    @pytest.mark.parametrize("kind", sorted(KINDS))
    async def test_flag_flipping_once_the_call_is_out_keeps_the_booking(self, walk, kind):
        walk.on_call = _switch_off
        await job_queue._execute(await _paid_job(kind))
        assert (await _stored()).status == "done"
        assert await _money() == (["settled"], [0.25])
        assert await _used() == 3

    async def test_speech_switched_off_before_the_send(self, speech_job, monkeypatch):
        row, picker = speech_job
        key = picker.return_value
        tts = AsyncMock()
        monkeypatch.setattr(speech_jobs, "synthesize_via_gemini", tts)

        async def pick(*a, **kw):
            await _switch_off(1)
            return key

        monkeypatch.setattr(speech_jobs, "pick_and_reserve", pick)
        await _cap(1)
        await job_queue._execute(row)
        _assert_nothing_sent(await _stored())
        tts.assert_not_awaited()
        assert await _used(1) == 2

    @pytest.mark.parametrize("point", ["before_dispatch_load", "before_the_post"])
    async def test_video_switched_off_before_the_send(self, media_job, monkeypatch, point):
        calls = mock_transport(monkeypatch, "none")
        await _cap(1)
        if point == "before_dispatch_load":
            real = job_queue.media_quarantine

            async def quarantine(*a, **kw):
                await _switch_off(1)
                return await real(*a, **kw)

            monkeypatch.setattr(job_queue, "media_quarantine", quarantine)
        else:
            monkeypatch.setattr(job_queue, "_run_video_job", _switch_off_at_begin(monkeypatch))
        await job_queue._execute(await _stored())
        _assert_nothing_sent(await _stored())
        assert calls == []
        assert sum((await _money())[1]) == 0      # no hold left, nothing charged
        assert "held" not in (await _money())[0]
        assert await _used(1) == 2

    async def test_vivix_switched_off_before_the_submission(self, runtime):
        key, pid = await _make_project(["llm:video"])
        job_id = client.post("/v1/video/jobs", json=BODY, headers={
            "X-Project-Key": key, "Idempotency-Key": "boundary-1"}).json()["job_id"]
        authorize = runtime.authorize

        async def switch_off_then_authorize(*a):
            await _switch_off(pid)
            return await authorize(*a)

        runtime.authorize = switch_off_then_authorize
        async with get_session() as s:
            row = await s.get(DeepJobRow, job_id)
            row.status, row.started_at = "running", datetime(2026, 12, 14, 1, 0)
        await job_queue._execute(await _stored(job_id))
        _assert_nothing_sent(await _stored(job_id))
        assert runtime.calls == []


def _switch_off_at_begin(monkeypatch):
    real = MediaDispatch.begin

    async def begin(self):
        await _switch_off(1)
        return await real(self)

    monkeypatch.setattr(MediaDispatch, "begin", begin)
    return job_queue._run_video_job
