"""A queued job of a deactivated project never reaches a provider, on every worker path."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import update

from aibroker.agent import events as ev
from aibroker.agent import executor, worker
from aibroker.agent.fake import FakeAgentCLI
from aibroker.agent.registry import register_adapter
from aibroker.agent.runs import append_event, end_disabled_run
from aibroker.db import get_session
from aibroker.db.budget_models import BudgetReservationRow
from aibroker.db.media_models import MediaDispatchRow
from aibroker.db.models import ApiKeyRow, DeepJobRow, ProjectRow
from aibroker.db.vivix_models import VivixJobRow
from aibroker.providers.registry import model_for
from aibroker.routing import reserve_cost
from aibroker.services import job_queue, llm_service, speech_jobs, subscription_primary
from aibroker.services.attempt import Attempt, run_attempt
from aibroker.services.deep_jobs import AUDIO_FIELD
from aibroker.services.media_dispatch import RECONCILIATION_REQUIRED, UNKNOWN_OUTCOME
from aibroker.services.project_gate import (
    ProjectDisabled,
    is_disabled,
    project_enabled,
    queued_job,
)
from tests.test_agent_worker import _adapters, _row, _run, _types, cfg  # noqa: F401 - fixtures
from tests.test_media_dispatch import media_job as _media_job
from tests.test_speech_jobs import speech_job as _speech_job
from tests.test_subscription_primary import primary_on  # noqa: F401 - fixture

media_job = _media_job
speech_job = _speech_job

PID = 990901          # the project `primary_on` routes to the subscription first
_CHAT = {"messages": [{"role": "user", "content": "hi"}], "model": None, "max_tokens": 64,
         "temperature": 0.7, "response_format": None, "workflow": "t"}
_REQUESTS = {
    "chat:fast": _CHAT, "chat:smart": _CHAT, "structured": _CHAT, "vision": _CHAT,
    "transcription": {**_CHAT, AUDIO_FIELD: "YXVkaW8="},
    "image": {**_CHAT, "image": {"prompt": "x"}},
    "video": {**_CHAT, "video": {"prompt": "x"}},
}


async def _project(*, active: bool = False, used: int = 3) -> None:
    async with get_session() as s:
        s.add(ProjectRow(id=PID, name="gate-fixture", project_key_hash="h", project_key_prefix="p",
                         allowed_scopes=["llm:chat", "llm:agent", "llm:video"], is_active=active,
                         total_request_cap=10, total_requests_used=used))


async def _job(capability: str, **over) -> DeepJobRow:
    fields = {"id": 1, "project_id": PID, "capability": capability, "status": "running",
              "started_at": datetime(2026, 11, 26, 13, 1), "request": dict(_REQUESTS[capability]),
              **over}
    async with get_session() as s:
        s.add(DeepJobRow(**fields))
    return await _stored(fields["id"])


async def _stored(job_id: int = 1) -> DeepJobRow:
    async with get_session() as s:
        return await s.get(DeepJobRow, job_id)


async def _used(pid: int = PID) -> int:
    async with get_session() as s:
        return (await s.get(ProjectRow, pid)).total_requests_used


async def _switch_off(pid: int = PID) -> None:
    async with get_session() as s:
        await s.execute(update(ProjectRow).where(ProjectRow.id == pid).values(is_active=False))


def _walks(monkeypatch) -> list[AsyncMock]:
    mocks = []
    for name in ("run_chat", "run_transcribe", "run_image", "run_video", "execute_vivix"):
        mock = AsyncMock(return_value=None)
        monkeypatch.setattr(job_queue, name, mock)
        mocks.append(mock)
    return mocks


def _assert_disabled(row: DeepJobRow) -> None:
    assert (row.status, row.error_message) == ("error", "project_disabled")
    assert row.result_meta == {"error_class": "project_disabled"}
    assert row.completed_at is not None


# ─── LLM dispatcher ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("capability", sorted(_REQUESTS))
async def test_dispatcher_ends_a_disabled_projects_job_without_a_call(monkeypatch, capability):
    await _project()
    walks = _walks(monkeypatch)
    await job_queue._execute(await _job(capability))
    row = await _stored()
    _assert_disabled(row)
    assert not row.request.get(AUDIO_FIELD)
    assert all(not m.await_count for m in walks)
    assert await _used() == 2          # never attempted: the request-cap unit comes back


async def test_a_requeued_job_ends_but_keeps_its_request_cap_unit(monkeypatch):
    await _project()
    walks = _walks(monkeypatch)
    await job_queue._execute(await _job("chat:fast", retry_count=1))
    _assert_disabled(await _stored())
    assert all(not m.await_count for m in walks)
    assert await _used() == 3


async def test_only_a_gone_or_switched_off_project_is_refused():
    """A deleted project takes its jobs with it (FK cascade); the check refuses it anyway.
    NULL is what the agent workers' masked view returns: unknown, not refused."""
    assert is_disabled(None) and is_disabled(ProjectRow(is_active=False))
    assert not is_disabled(ProjectRow(is_active=True))
    assert not is_disabled(ProjectRow(is_active=None))
    assert not await project_enabled(PID)


async def test_a_stale_claim_returns_no_request_cap_unit():
    await _project()
    row = await _job("chat:fast")
    row.started_at = datetime(2026, 11, 26, 12, 0)     # reclaimed by another worker since
    await job_queue._execute(row)
    assert (await _stored()).status == "running"
    assert await _used() == 3


async def test_an_active_project_is_unaffected(monkeypatch):
    await _project(active=True)
    walk = AsyncMock(return_value=None)
    monkeypatch.setattr(job_queue, "run_chat", walk)
    monkeypatch.setattr(job_queue, "_requeue_or_fail", AsyncMock())
    await job_queue._execute(await _job("chat:fast"))
    walk.assert_awaited_once()
    assert (await _stored()).status == "running"
    assert await _used() == 3


async def test_the_walk_checks_again_before_an_attempt(monkeypatch):
    await _project(active=True)
    call = AsyncMock()

    async def walk(**kw):
        await _switch_off()
        await run_attempt(Attempt(
            key=ApiKeyRow(id=1, provider="groq", tier="free", token_encrypted="x"),
            project=kw["project"], provider="groq", model="groq/x", capability="chat:fast",
            workflow=None, estimated_cost=0.0, call=call))

    monkeypatch.setattr(job_queue, "run_chat", walk)
    await job_queue._execute(await _job("chat:fast"))
    _assert_disabled(await _stored())
    call.assert_not_awaited()
    assert await _used() == 2


async def test_the_attempt_check_is_for_queued_jobs_only():
    await _project()
    attempt = Attempt(key=ApiKeyRow(id=1, provider="groq", tier="free", token_encrypted="x"),
                      project=ProjectRow(id=PID), provider="groq", model="groq/x",
                      capability="chat:fast", workflow=None, estimated_cost=0.0, call=AsyncMock(),
                      reserve=False)
    with queued_job(), pytest.raises(ProjectDisabled):
        await run_attempt(attempt)
    attempt.call.assert_not_awaited()
    from aibroker.services.project_gate import check_queued_attempt
    await check_queued_attempt(PID)        # a synchronous route: auth already guards it


async def test_no_subscription_hand_off_for_a_disabled_project(primary_on, monkeypatch):  # noqa: F811
    await _project()
    hand = AsyncMock(return_value=True)
    monkeypatch.setattr(subscription_primary, "hand_off", hand)
    await job_queue._execute(await _job("chat:smart"))
    _assert_disabled(await _stored())
    hand.assert_not_awaited()


async def test_a_handed_off_run_ends_disabled_and_does_not_go_back_to_the_api(
        primary_on, cfg, monkeypatch):  # noqa: F811
    await _project(active=True)
    row = await _job("chat:smart")
    async with get_session() as s:
        project = await s.get(ProjectRow, PID)
    assert await subscription_primary.hand_off(row, project, dict(_CHAT))
    await _switch_off()
    spy = Mock()
    monkeypatch.setattr(executor, "make_adapter", spy)
    assert await executor.execute_run(1, cfg) == "failed"
    job = await _stored()
    assert (job.capability, job.status) == ("agent:codex", "error")
    assert job.error_message.startswith("project_disabled")
    assert "fallback_request" not in job.request["client_job"]
    spy.assert_not_called()
    assert await _used() == 2


async def test_a_failed_claimed_hand_off_reverted_to_the_api_walk_ends_disabled(
        primary_on, cfg, monkeypatch):  # noqa: F811
    await _project(active=True)
    row = await _job("chat:smart")
    async with get_session() as s:
        project = await s.get(ProjectRow, PID)
    assert await subscription_primary.hand_off(row, project, dict(_CHAT))
    assert await worker.claim_agent_runs("agent:codex", 1) == [1]
    await _switch_off()                                  # after the claim, the run then fails
    await append_event(1, ev.RunFailed(error_class="cli_error", message="boom"))
    reverted = await _stored()
    assert (reverted.capability, reverted.status) == ("chat:smart", "pending")
    async with get_session() as s:                        # the dispatcher's claim
        job = await s.get(DeepJobRow, 1)
        job.status, job.started_at = "running", datetime(2026, 11, 26, 14, 0)
    picker = AsyncMock()
    monkeypatch.setattr(llm_service, "pick_and_reserve", picker)
    await job_queue._execute(await _stored())
    _assert_disabled(await _stored())
    picker.assert_not_awaited()
    assert await _used() == 3          # the subscription was tried: the unit is kept


# ─── speech, video, Vivix: money holds ───────────────────────────────────────


@pytest.mark.parametrize(("sent", "hold_state"), [(False, "released"), (True, "held")])
async def test_speech_hold_follows_the_send_fence(speech_job, sent, hold_state):
    row, picker = speech_job
    async with get_session() as s:
        key, project = await s.get(ApiKeyRow, 1), await s.get(ProjectRow, 1)
    dispatch = speech_jobs._SpeechDispatch(row, row.started_at, key, "fixture-speech-model")
    await dispatch.prepare(project, 0.5)
    if sent:
        await dispatch.begin()
    await _switch_off(1)
    await _cap(1)
    await job_queue._execute(row)
    assert await _used(1) == (3 if sent else 2)
    async with get_session() as s:
        hold = await s.get(BudgetReservationRow, dispatch.reservation_id)
    job = await _stored()
    assert job.status == "error"
    assert job.error_message == ("speech_outcome_unknown" if sent else "project_disabled")
    assert hold.state == hold_state
    picker.assert_not_awaited()


async def test_a_queued_speech_job_of_a_disabled_project_never_picks_a_key(speech_job):
    row, picker = speech_job
    await _switch_off(1)
    await job_queue._execute(row)
    job = await _stored()
    assert (job.status, job.error_message) == ("error", "project_disabled")
    picker.assert_not_awaited()


@pytest.mark.parametrize(("provider_id", "error"), [
    (None, UNKNOWN_OUTCOME), ("op-1", RECONCILIATION_REQUIRED)])
async def test_a_sent_video_keeps_its_hold_and_reconciliation(media_job, monkeypatch,
                                                              provider_id, error):
    project, key, dispatch = media_job
    await dispatch.load()
    rid = await reserve_cost(api_key=key, project=project, estimated_cost=0.4)
    dispatch.bind(key, rid, model_for("gemini", "video"))
    await dispatch.begin()
    if provider_id:
        await dispatch.receipt(provider_id)
    await _switch_off(1)
    walks = _walks(monkeypatch)
    await job_queue._execute(await _stored())
    job = await _stored()
    assert job.status == "error" and job.error_message.startswith(error)
    async with get_session() as s:
        assert (await s.get(BudgetReservationRow, rid)).state == "held"
        assert (await s.get(MediaDispatchRow, 1)).phase == ("submitted" if provider_id else "unknown")
    assert all(not m.await_count for m in walks)


@pytest.mark.parametrize(("state", "new_state", "reserved", "used"), [
    ("prepared", "cancelled", Decimal(0), 2),
    ("submitted", "submitted", Decimal("1.5"), 3),
    ("unknown", "unknown", Decimal("1.5"), 3),
])
async def test_vivix_hold_is_released_only_when_never_submitted(monkeypatch, state, new_state,
                                                                reserved, used):
    await _project()
    async with get_session() as s:
        s.add(VivixJobRow(id="1", project_id=str(PID), account_id="a", version=0,
                          reserved_usd=Decimal("1.5"), settled_usd=Decimal(0),
                          body={"state": state}))
    walks = _walks(monkeypatch)
    await job_queue._execute(await _job("video", request={**_CHAT, "vivix": {}}))
    job = await _stored()
    if state == "prepared":
        _assert_disabled(job)
    else:
        assert job.error_message == "Vivix submission requires reconciliation"
    async with get_session() as s:
        held = await s.get(VivixJobRow, "1")
    assert (held.body["state"], held.reserved_usd) == (new_state, reserved)
    assert all(not m.await_count for m in walks)
    assert await _used() == used


# ─── agent worker ────────────────────────────────────────────────────────────


class _Spy(FakeAgentCLI):
    started = 0

    def start(self, spec):
        type(self).started += 1
        return super().start(spec)


def _spy(cap: str = "agent:codex") -> type[_Spy]:
    cls = type("Spy", (_Spy,), {"started": 0})
    register_adapter(cap, lambda: cls([ev.RunCompleted(final_text="ok")]))
    return cls


async def _cap(pid: int) -> None:
    async with get_session() as s:
        await s.execute(update(ProjectRow).where(ProjectRow.id == pid)
                        .values(total_request_cap=10, total_requests_used=3))


@pytest.mark.parametrize("capability", ["agent:codex", "agent:claude"])
async def test_agent_run_of_a_disabled_project_never_starts_the_cli(cfg, capability):  # noqa: F811
    rid = await _run(cap=capability)
    run, _ = await _row(rid)
    await _cap(run.project_id)
    await _switch_off(run.project_id)
    spy = _spy(capability)
    assert await executor.execute_run(rid, cfg) == "failed"
    assert await _types(rid) == ["run.failed"]
    run, job = await _row(rid)
    assert (job.status, job.result_meta["error_class"]) == ("error", "project_disabled")
    assert spy.started == 0 and await _used(run.project_id) == 2


async def test_the_claiming_agent_worker_ends_it_too(cfg, monkeypatch):  # noqa: F811
    rid = await _run()
    async with get_session() as s:
        (await s.get(DeepJobRow, rid)).status = "pending"
    run, _ = await _row(rid)
    await _switch_off(run.project_id)
    spy = _spy()
    monkeypatch.setattr(worker, "worker_capabilities", lambda: ("agent:codex",))
    assert await worker.drain_agent_once(cfg) == 1
    assert (await _row(rid))[1].error_message.startswith("project_disabled")
    assert spy.started == 0


async def test_disabled_while_the_run_starts_is_caught_before_the_cli(cfg, monkeypatch):  # noqa: F811
    rid = await _run()
    run, _ = await _row(rid)
    await _switch_off(run.project_id)
    monkeypatch.setattr(executor, "project_enabled", AsyncMock(return_value=True))
    spy = _spy()
    assert await executor.execute_run(rid, cfg) == "failed"
    assert (await _types(rid))[-1] == "run.failed"
    assert (await _row(rid))[1].error_message.startswith("project_disabled")
    assert spy.started == 0


async def test_the_dispatcher_sweep_ends_pending_runs_a_worker_cannot_judge(cfg):  # noqa: F811
    queued, running, parked, live = await _run(), await _run(), await _run(), await _run()
    pids = {}
    for rid, status in ((queued, "pending"), (running, "running"), (parked, "pending"),
                        (live, "pending")):
        async with get_session() as s:
            job = await s.get(DeepJobRow, rid)
            job.status, job.retry_count = status, int(rid == parked)
        pids[rid] = (await _row(rid))[0].project_id
        await _cap(pids[rid])
    for rid in (queued, running, parked):
        await _switch_off(pids[rid])
    await job_queue._sweep_disabled_agent_runs()
    for rid in (queued, parked):
        assert (await _row(rid))[1].error_message.startswith("project_disabled")
    assert (await _row(running))[1].status == "running"       # claimed: not the sweep's
    assert (await _row(live))[1].status == "pending"
    assert [await _used(pids[r]) for r in (queued, running, parked, live)] == [2, 3, 3, 3]


async def test_a_failing_sweep_never_breaks_the_dispatcher(monkeypatch):
    monkeypatch.setattr(job_queue, "fail_disabled_project_runs",
                        AsyncMock(side_effect=RuntimeError("db down")))
    await job_queue._sweep_disabled_agent_runs()


async def test_a_run_claimed_under_the_sweep_is_left_to_the_worker():
    rid = await _run()                                        # already running
    run, _ = await _row(rid)
    assert not await end_disabled_run(rid, run.project_id, never_started=True,
                                      only_if_pending=True)


async def test_agent_run_of_an_active_project_is_unaffected(cfg):  # noqa: F811
    rid = await _run()
    spy = _spy()
    assert await executor.execute_run(rid, cfg) == "completed"
    assert spy.started == 1
    assert (await _row(rid))[1].status == "done"
