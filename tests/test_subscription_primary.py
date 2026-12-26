"""Subscription-first chat lanes: the job runs on codex-sub first, back to the API walk on failure."""
from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from aibroker.agent.events import ModelObserved, RunCompleted, RunFailed, RunTimedOut
from aibroker.agent.runs import append_event
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import (
    AgentLoginStatusRow,
    AgentRunRow,
    ApiKeyRow,
    DeepJobRow,
    ProjectRow,
    UsageLogRow,
)
from aibroker.services import (
    attempt,
    job_queue,
    llm_service,
    subscription_chain,
    subscription_primary,
)

MODEL = "codex-sub/gpt-6.1-sol"
PID = 990901
_REQ = {"messages": [{"role": "system", "content": "You triage chats."},
                     {"role": "user", "content": "chat 1: hi"}],
        "model": None, "max_tokens": 1500, "temperature": 0.7,
        "response_format": {"type": "json_object"}, "workflow": "triage"}


@pytest.fixture
def primary_on(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "SUBSCRIPTION_PRIMARY", json.dumps(
        {str(PID): {"model": MODEL, "capabilities": ["chat:smart"]}}))
    monkeypatch.setattr(s, "AGENT_SUBSCRIPTION_CODEX_ENABLED", True)
    monkeypatch.setattr(s, "AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF", True)
    monkeypatch.setattr(subscription_chain, "subscription_model_verified", lambda m: True)
    monkeypatch.setattr(subscription_chain, "project_allowed", lambda pid: True)
    monkeypatch.setattr(subscription_chain, "policy_violation", lambda *a: None)
    monkeypatch.setattr(subscription_primary, "wake_worker", AsyncMock())


def test_primary_model_matches_only_listed_project_and_lanes(primary_on, monkeypatch):
    assert subscription_primary.primary_model(PID, "chat:smart") == MODEL
    assert subscription_primary.primary_model(PID, "chat:fast") is None     # not listed
    assert subscription_primary.primary_model(PID, "chat:deep") is None
    assert subscription_primary.primary_model(2, "chat:smart") is None
    assert not subscription_primary.wants_subscription(PID, "chat:smart",
                                                       {"subscription_tried": {"outcome": "x"}})
    assert not subscription_primary.wants_subscription(PID, "chat:smart", {"key_tier": "paid"})
    assert subscription_primary.wants_subscription(PID, "chat:smart", dict(_REQ))
    monkeypatch.setattr(get_settings(), "SUBSCRIPTION_PRIMARY", "not json")
    assert subscription_primary.primary_model(PID, "chat:smart") is None


def test_off_by_default():
    assert get_settings().SUBSCRIPTION_PRIMARY == "{}"
    assert subscription_primary.primary_model(2, "chat:smart") is None


async def _project(scopes: list[str]) -> ProjectRow:
    async with get_session() as s:
        row = ProjectRow(id=PID, name=f"sp-{PID}", project_key_hash="h", project_key_prefix="pk_x",
                         allowed_scopes=scopes)
        s.add(row)
    return row


async def _running_job(job_id: int) -> DeepJobRow:
    started = datetime(2026, 11, 26, 13, 1)
    async with get_session() as s:
        s.add(DeepJobRow(id=job_id, project_id=PID, capability="chat:smart", status="running",
                         retry_count=0, request=dict(_REQ), started_at=started))
    return DeepJobRow(id=job_id, project_id=PID, capability="chat:smart", status="running",
                      retry_count=0, request=dict(_REQ), started_at=started)


async def test_hand_off_turns_the_job_into_a_codex_run_in_place(primary_on):
    project = await _project(["llm:chat", "llm:agent"])
    row = await _running_job(990901)
    assert await subscription_primary.hand_off(row, project, dict(_REQ))
    async with get_session() as s:
        job = await s.get(DeepJobRow, 990901)
        run = await s.get(AgentRunRow, 990901)
    assert (job.capability, job.status, job.started_at) == ("agent:codex", "pending", None)
    assert job.request["model"] == "gpt-6.1-sol" and "chat 1: hi" in job.request["prompt"]
    assert job.request["deadline_s"] == subscription_primary.PRIMARY_DEADLINE_S
    client = job.request["client_job"]
    assert client["model"] == MODEL and client["subscription_first"] is True
    assert client["no_shell"] is True                 # third-party chat text: no shell
    assert client["fallback_capability"] == "chat:smart" and client["fallback_request"] == _REQ
    assert run is not None and run.model == "gpt-6.1-sol" and run.account_id == "owner"
    subscription_primary.wake_worker.assert_awaited_once_with("agent:codex", 990901)


async def test_no_hand_off_without_agent_scope_or_with_tools(primary_on):
    project = await _project(["llm:chat"])
    row = await _running_job(990902)
    assert not await subscription_primary.hand_off(row, project, dict(_REQ))
    project.allowed_scopes = ["llm:chat", "llm:agent"]
    assert not await subscription_primary.hand_off(
        row, project, {**_REQ, "tools": [{"type": "function", "function": {"name": "x"}}]})
    async with get_session() as s:
        assert (await s.get(DeepJobRow, 990902)).capability == "chat:smart"


@pytest.mark.parametrize("event", [
    RunFailed(error_class="quota_exhausted", message="limit reached"),
    RunTimedOut(limit="deadline"),
])
async def test_a_failed_subscription_run_goes_back_to_the_api_walk(primary_on, event):
    project = await _project(["llm:chat", "llm:agent"])
    row = await _running_job(990903)
    assert await subscription_primary.hand_off(row, project, dict(_REQ))
    await append_event(990903, event)
    async with get_session() as s:
        job = await s.get(DeepJobRow, 990903)
    assert (job.capability, job.status, job.error_message) == ("chat:smart", "pending", None)
    assert job.request["messages"] == _REQ["messages"]
    assert job.request["subscription_tried"]["model"] == MODEL
    assert not subscription_primary.wants_subscription(PID, "chat:smart", job.request)


async def test_a_reverted_run_drops_the_failed_attempts_model(primary_on):
    project = await _project(["llm:chat", "llm:agent"])
    row = await _running_job(990930)
    assert await subscription_primary.hand_off(row, project, dict(_REQ))
    await append_event(990930, ModelObserved(model="claude-sonnet-5-5", kind="response",
                                             source="claude.assistant"))
    await append_event(990930, RunFailed(error_class="quota_exhausted", message="limit reached"))
    async with get_session() as s:
        job = await s.get(DeepJobRow, 990930)
    assert job.status == "pending"
    assert "model_observations" not in (job.result_meta or {})


@pytest.mark.parametrize(("meta", "route", "kept"), [
    (None, None, None),
    ({"first_started_at": "t", "model_observations": [{}], "observations_truncated": True},
     None, {"first_started_at": "t"}),
    ({"first_started_at": "t", "model_observations": [{}]}, {"queue": "q", "steps": []},
     {"first_started_at": "t"}),
])
def test_revert_keeps_the_rest_of_result_meta(meta, route, kept):
    client = {"subscription_first": True, "fallback_request": dict(_REQ), "provider": "codex-sub",
              "fallback_capability": "chat:smart", "model": MODEL, "route": route}
    job = DeepJobRow(id=1, project_id=PID, capability="agent:codex", status="running",
                     request={}, result_meta=meta)
    assert subscription_primary.revert_to_api(job, client, "failed", "quota_exhausted: x",
                                              datetime(2026, 12, 22))
    if route is None:
        assert job.result_meta == kept
    else:
        assert {k: v for k, v in job.result_meta.items() if k != "route"} == kept
        assert job.result_meta["route"]["queue"] == "q"


async def test_a_completed_subscription_run_finishes_the_job(primary_on):
    project = await _project(["llm:chat", "llm:agent"])
    row = await _running_job(990904)
    assert await subscription_primary.hand_off(row, project, dict(_REQ))
    await append_event(990904, RunCompleted(final_text='{"action": "reply_now"}'))
    async with get_session() as s:
        job = await s.get(DeepJobRow, 990904)
    assert (job.capability, job.status) == ("agent:codex", "done")
    assert job.result_text == '{"action": "reply_now"}'


@pytest.mark.parametrize(("req", "expect_handoff"), [
    (dict(_REQ), True),
    ({**_REQ, "subscription_tried": {"outcome": "failed"}}, False),   # second pass: API walk
])
async def test_dispatcher_tries_the_subscription_first(primary_on, req, expect_handoff):
    await _project(["llm:chat", "llm:agent"])
    row = DeepJobRow(id=1, project_id=PID, capability="chat:smart", status="running",
                     retry_count=0, request=req)
    walked = []

    async def fake_run_chat(**kw):
        walked.append(kw["key_tier"])

    with patch.object(job_queue, "run_chat", fake_run_chat), \
         patch.object(subscription_primary, "hand_off", AsyncMock(return_value=True)) as hand, \
         patch.object(job_queue, "_requeue_or_fail", AsyncMock()):
        await job_queue._execute(row)
    assert hand.await_count == (1 if expect_handoff else 0)
    if expect_handoff:
        assert hand.await_args.kwargs["route"] == {"queue": "chat-smart", "version": 0, "steps": [], "chosen": None}
    assert walked == ([] if expect_handoff else ["auto"])     # the normal walk, order unchanged


async def test_quota_exhaustion_fails_over_instead_of_waiting(monkeypatch):
    from types import SimpleNamespace

    from aibroker.agent import executor

    finished = []

    async def fake_finish(run_id, terminal, totals, mode=None, lease=None):
        finished.append((run_id, terminal))
        return "failed"

    parked = AsyncMock()
    monkeypatch.setattr(executor, "_finish", fake_finish)
    monkeypatch.setattr(executor, "park_for_quota", parked)
    run = SimpleNamespace(run_id=7, quota_waits=0)
    job = SimpleNamespace(created_at=datetime(2026, 11, 26, 13, 1),
                          request={"deadline_s": 300, "client_job": {"subscription_first": True}})
    out = await executor._wait_for_quota(
        run, job, RunFailed(error_class="quota_exhausted", message="limit", reset_at=None),
        {}, "subscription", SimpleNamespace(quota_backoff_base_s=60, quota_backoff_cap_s=3600))
    assert out == "failed" and finished[0][1].error_class == "quota_exhausted"
    parked.assert_not_awaited()


async def test_a_cancelled_job_is_not_handed_off(primary_on):
    from sqlalchemy import update

    project = await _project(["llm:chat", "llm:agent"])
    row = await _running_job(990905)
    async with get_session() as s:
        await s.execute(update(DeepJobRow).where(DeepJobRow.id == 990905)
                        .values(cancel_requested=True))
    assert not await subscription_primary.hand_off(row, project, dict(_REQ))
    async with get_session() as s:
        assert (await s.get(DeepJobRow, 990905)).capability == "chat:smart"


def test_a_pinned_api_model_keeps_its_api_path(primary_on):
    assert not subscription_primary.wants_subscription(
        PID, "chat:smart", {**_REQ, "model": "gemini/gemini-3.6-flash"})


async def test_overdue_pending_runs_go_back_to_the_api_walk(primary_on):
    from datetime import timedelta

    project = await _project(["llm:chat", "llm:agent"])
    row = await _running_job(990906)
    assert await subscription_primary.hand_off(row, project, dict(_REQ))
    async with get_session() as s:
        created = (await s.get(DeepJobRow, 990906)).created_at
    later = created + timedelta(seconds=subscription_primary.PRIMARY_DEADLINE_S + 5)
    assert await subscription_primary.expire_overdue(now=later) == 1
    async with get_session() as s:
        job = await s.get(DeepJobRow, 990906)
    assert (job.capability, job.status) == ("chat:smart", "pending")
    assert job.request["subscription_tried"]["outcome"] == "timed_out"
    assert await subscription_primary.expire_overdue(now=later) == 0


async def test_a_failure_after_a_cancel_request_does_not_revert(primary_on):
    from sqlalchemy import update

    project = await _project(["llm:chat", "llm:agent"])
    row = await _running_job(990907)
    assert await subscription_primary.hand_off(row, project, dict(_REQ))
    async with get_session() as s:
        await s.execute(update(AgentRunRow).where(AgentRunRow.run_id == 990907)
                        .values(cancel_requested=True))
    await append_event(990907, RunFailed(error_class="cli_error", message="boom"))
    async with get_session() as s:
        job = await s.get(DeepJobRow, 990907)
    assert job.capability == "agent:codex" and job.status == "error"


async def test_the_kept_request_is_dropped_when_the_run_completes(primary_on):
    project = await _project(["llm:chat", "llm:agent"])
    row = await _running_job(990908)
    assert await subscription_primary.hand_off(row, project, dict(_REQ))
    await append_event(990908, RunCompleted(final_text="{}"))
    async with get_session() as s:
        job = await s.get(DeepJobRow, 990908)
    assert "fallback_request" not in job.request["client_job"]
    assert job.request["client_job"]["subscription_first"] is True


def test_lane_share_and_queue_timeout_defaults_and_overrides(primary_on, monkeypatch):
    assert subscription_primary.max_concurrent(PID) == subscription_primary.DEFAULT_MAX_CONCURRENT
    assert subscription_primary.queue_timeout_s(PID) == subscription_primary.DEFAULT_QUEUE_TIMEOUT_S
    monkeypatch.setattr(get_settings(), "SUBSCRIPTION_PRIMARY", json.dumps(
        {str(PID): {"model": MODEL, "capabilities": ["chat:smart"], "max_concurrent": 3,
                    "queue_timeout_s": 45}}))
    assert subscription_primary.max_concurrent(PID) == 3
    assert subscription_primary.queue_timeout_s(PID) == 45
    monkeypatch.setattr(get_settings(), "SUBSCRIPTION_PRIMARY", json.dumps(
        {str(PID): {"model": MODEL, "capabilities": ["chat:smart"], "max_concurrent": 0}}))
    assert subscription_primary.max_concurrent(PID) == subscription_primary.DEFAULT_MAX_CONCURRENT


async def test_a_full_lane_share_sends_the_job_straight_to_the_api_walk(primary_on, monkeypatch):
    monkeypatch.setattr(get_settings(), "SUBSCRIPTION_PRIMARY", json.dumps(
        {str(PID): {"model": MODEL, "capabilities": ["chat:smart"], "max_concurrent": 1}}))
    project = await _project(["llm:chat", "llm:agent"])
    first = await _running_job(990911)
    assert await subscription_primary.hand_off(first, project, dict(_REQ))
    second = await _running_job(990912)
    assert not await subscription_primary.hand_off(second, project, dict(_REQ))
    async with get_session() as s:
        assert (await s.get(DeepJobRow, 990912)).capability == "chat:smart"


async def test_a_run_waiting_too_long_for_a_slot_goes_back_to_the_api_walk(primary_on):
    from datetime import timedelta

    project = await _project(["llm:chat", "llm:agent"])
    row = await _running_job(990913)
    assert await subscription_primary.hand_off(row, project, dict(_REQ))
    async with get_session() as s:
        handed = (await s.get(DeepJobRow, 990913)).run_after
    soon = handed + timedelta(seconds=subscription_primary.DEFAULT_QUEUE_TIMEOUT_S - 5)
    assert await subscription_primary.expire_overdue(now=soon) == 0
    late = handed + timedelta(seconds=subscription_primary.DEFAULT_QUEUE_TIMEOUT_S + 1)
    assert await subscription_primary.expire_overdue(now=late) == 1
    async with get_session() as s:
        job = await s.get(DeepJobRow, 990913)
    assert (job.capability, job.status) == ("chat:smart", "pending")


@pytest.mark.parametrize("table", [
    "{}",                                                                      # turned off
    json.dumps({"2": {"model": MODEL, "capabilities": ["chat:smart"]}}),       # project removed
    json.dumps({str(PID): {"model": MODEL, "capabilities": ["chat:fast"]}}),   # lane removed
], ids=["emptied", "project-removed", "lane-removed"])
async def test_turning_it_off_does_not_strand_a_handed_off_job(primary_on, monkeypatch, table):
    project = await _project(["llm:chat", "llm:agent"])
    row = await _running_job(990914)
    assert await subscription_primary.hand_off(row, project, dict(_REQ))
    async with get_session() as s:
        handed = (await s.get(DeepJobRow, 990914)).run_after
    monkeypatch.setattr(get_settings(), "SUBSCRIPTION_PRIMARY", table)
    late = handed + timedelta(seconds=subscription_primary.DEFAULT_QUEUE_TIMEOUT_S + 1)
    assert await subscription_primary.expire_overdue(now=late) == 1
    async with get_session() as s:
        job = await s.get(DeepJobRow, 990914)
    assert (job.capability, job.status) == ("chat:smart", "pending")
    assert job.request["messages"] == _REQ["messages"]


async def test_the_sweep_leaves_other_agent_runs_alone():
    queued_at = datetime(2026, 11, 26, 13, 1)
    await _project(["llm:chat"])
    async with get_session() as s:
        for job_id, client_job in ((990915, None), (990916, {"capability": "chat:smart"})):
            s.add(DeepJobRow(id=job_id, project_id=PID, capability="agent:codex",
                             status="pending", retry_count=0, run_after=queued_at,
                             created_at=queued_at, request={"client_job": client_job}))
    assert await subscription_primary.expire_overdue(now=queued_at + timedelta(days=1)) == 0
    assert await _capability_of(990915) == await _capability_of(990916) == "agent:codex"


# --- preflight: a subscription that cannot serve is never handed a job -------------------------------


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def _login(logged_in: bool, age: timedelta = timedelta(0)) -> None:
    at = _utcnow() - age
    async with get_session() as s:
        await s.merge(AgentLoginStatusRow(provider="codex-sub", account_id="owner",
                                          logged_in=logged_in, checked_at=at, changed_at=at))


async def _capability_of(job_id: int) -> str:
    async with get_session() as s:
        return (await s.get(DeepJobRow, job_id)).capability


async def test_no_hand_off_while_the_billing_gate_would_refuse_the_run(primary_on, monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF", False)
    project = await _project(["llm:chat", "llm:agent"])
    row = await _running_job(990921)
    assert not await subscription_primary.hand_off(row, project, dict(_REQ))
    assert await _capability_of(990921) == "chat:smart"
    subscription_primary.wake_worker.assert_not_awaited()


async def test_no_hand_off_while_the_account_is_logged_out(primary_on):
    await _login(False)
    project = await _project(["llm:chat", "llm:agent"])
    row = await _running_job(990922)
    assert not await subscription_primary.hand_off(row, project, dict(_REQ))
    assert await _capability_of(990922) == "chat:smart"


@pytest.mark.parametrize(("logged_in", "age"), [
    (True, timedelta(0)),
    (False, timedelta(hours=2)),     # a silent worker is not a known logout; the queue timeout covers it
])
async def test_hand_off_when_no_logout_is_known(primary_on, logged_in, age):
    await _login(logged_in, age)
    project = await _project(["llm:chat", "llm:agent"])
    row = await _running_job(990923)
    assert await subscription_primary.hand_off(row, project, dict(_REQ))


@pytest.mark.parametrize(("reset_in", "expect_handoff"), [
    (timedelta(hours=3), False),
    (timedelta(hours=-1), True),      # the pause is over
])
async def test_no_hand_off_while_the_account_is_paused_on_quota(primary_on, reset_in,
                                                               expect_handoff):
    project = await _project(["llm:chat", "llm:agent"])
    first = await _running_job(990924)
    assert await subscription_primary.hand_off(first, project, dict(_REQ))
    await append_event(990924, RunFailed(error_class="quota_exhausted", message="limit reached",
                                         reset_at=(_utcnow() + reset_in).isoformat()))
    second = await _running_job(990925)
    assert await subscription_primary.hand_off(second, project, dict(_REQ)) is expect_handoff
    assert (await _capability_of(990925) == "agent:codex") is expect_handoff


@pytest.mark.parametrize("broken", ["quota_resets", "get_session"])
async def test_an_unanswerable_preflight_check_leaves_the_job_on_the_api_walk(primary_on,
                                                                             monkeypatch, broken):
    def boom(*a, **k):
        raise SQLAlchemyError("store down")

    monkeypatch.setattr(subscription_chain, broken, boom)
    project = await _project(["llm:chat", "llm:agent"])
    row = await _running_job(990926)
    assert not await subscription_primary.hand_off(row, project, dict(_REQ))
    assert await _capability_of(990926) == "chat:smart"


async def test_a_blocked_account_means_the_api_walk_at_once(primary_on):
    await _login(False)
    await _project(["llm:chat", "llm:agent"])
    row = DeepJobRow(id=2, project_id=PID, capability="chat:smart", status="running",
                     retry_count=0, request=dict(_REQ))
    walked = []

    async def fake_run_chat(**kw):
        walked.append(kw["capability"])

    with patch.object(job_queue, "run_chat", fake_run_chat), \
         patch.object(job_queue, "_requeue_or_fail", AsyncMock()):
        await job_queue._execute(row)
    assert walked == ["chat:smart"]


def test_compose_gives_the_dispatcher_the_codex_billing_gate():
    """The handoff runs in the api process: without the variable there, every handoff is refused."""
    text = (Path(__file__).resolve().parent.parent / "docker-compose.yml").read_text("utf-8")
    api = re.search(r"^  api:\n(.*?)(?=^  monitor:\n)", text.replace("\r\n", "\n"), re.S | re.M)
    assert api
    assert ("\n      AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF: "
            "${AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF:-false}\n") in api.group(1)


# --- a returned job runs under the same budget and routing rules as any queued job ------------------


@pytest.fixture
def api_walk(primary_on, monkeypatch):
    """The real walk, budget admission and booking. Only the Postgres key picker, the decrypt, the
    provider call and the clock-dependent peak price are stubbed. The picker offers a paid key
    first wherever the walk does not demand a tier."""
    walk = SimpleNamespace(keys={}, picks=[], sent=[])

    async def pick(provider, scope=None, require_tier=None, **kw):
        walk.picks.append((provider, scope, require_tier, kw.get("project_id"),
                           tuple(kw.get("models") or ())))
        tiers = [require_tier] if require_tier else ["paid", "free"]
        return next((walk.keys[provider, t] for t in tiers if (provider, t) in walk.keys), None)

    async def call(**kw):
        walk.sent.append(kw["api_key"])
        return '{"ok": 1}', {"model": kw["model"], "tokens_in": 1, "tokens_out": 1,
                             "cost_usd": 0.0, "latency_ms": 1}

    monkeypatch.setattr(llm_service, "pick_and_reserve", pick)
    monkeypatch.setattr(llm_service, "call_llm", call)
    monkeypatch.setattr(llm_service, "peak_multiplier", lambda *a: 1.0)
    monkeypatch.setattr(llm_service.affinity, "lookup_route", AsyncMock(return_value=None))
    monkeypatch.setattr(attempt, "decrypt", lambda token: token)
    monkeypatch.setattr(job_queue, "alert", AsyncMock())
    return walk


async def _add_keys(walk, *keys: tuple[str, str]) -> None:
    async with get_session() as s:
        for n, (provider, tier) in enumerate(keys):
            row = ApiKeyRow(id=990950 + n, provider=provider, label=f"{tier}-{provider}",
                            tier=tier, scopes=["llm:chat"], token_encrypted=f"{tier}:{provider}")
            s.add(row)
            walk.keys[provider, tier] = row


_PAID = [("gemini", "paid"), ("deepseek", "paid"), ("sambanova", "paid"), ("anthropic", "paid")]


async def _returned_job(job_id: int, monkeypatch, **project_rules) -> None:
    """A job handed off, then returned because the project left SUBSCRIPTION_PRIMARY."""
    project = await _project(["llm:chat", "llm:agent"])
    async with get_session() as s:
        stored = await s.get(ProjectRow, PID)
        for name, value in project_rules.items():
            setattr(stored, name, value)
    assert await subscription_primary.hand_off(await _running_job(job_id), project, dict(_REQ))
    async with get_session() as s:
        handed = (await s.get(DeepJobRow, job_id)).run_after
    monkeypatch.setattr(get_settings(), "SUBSCRIPTION_PRIMARY", "{}")
    late = handed + timedelta(seconds=subscription_primary.DEFAULT_QUEUE_TIMEOUT_S + 1)
    assert await subscription_primary.expire_overdue(now=late) == 1


async def _dispatch_claimed(job_id: int, retry_count: int = 0) -> DeepJobRow:
    async with get_session() as s:
        row = await s.get(DeepJobRow, job_id)
        row.status, row.retry_count = "running", retry_count
        row.started_at = datetime(2026, 11, 26, 13, 5)
    await job_queue._execute(row)
    async with get_session() as s:
        return await s.get(DeepJobRow, job_id)


@pytest.mark.parametrize("cap", ["daily_cost_cap_usd", "monthly_cost_cap_usd"])
async def test_a_returned_job_never_takes_a_paid_key_the_project_cap_forbids(api_walk, monkeypatch,
                                                                            cap):
    await _add_keys(api_walk, *_PAID, ("sambanova", "free"))
    await _returned_job(990931, monkeypatch, **{cap: 0})
    job = await _dispatch_claimed(990931)
    assert job.status == "done" and job.result_meta["key_label"] == "free-sambanova"
    assert api_walk.sent == ["free:sambanova"]
    assert api_walk.picks[0][:3] == ("gemini", "llm:chat", None)   # a paid key was on offer


@pytest.mark.parametrize(("cap", "window"), [("daily_cost_cap_usd", "daily"),
                                             ("monthly_cost_cap_usd", "monthly")])
async def test_a_returned_job_with_no_free_key_ends_in_the_normal_budget_refusal(
        api_walk, monkeypatch, cap, window):
    await _add_keys(api_walk, *_PAID)
    await _returned_job(990932, monkeypatch, **{cap: 0})
    job = await _dispatch_claimed(990932, retry_count=job_queue._MAX_RETRIES)
    assert (job.status, job.error_message) == (
        "error", llm_service.cap_message(window, free_only=True))
    assert api_walk.sent == []


async def test_a_returned_job_of_a_deleted_project_is_refused_without_a_key(api_walk, monkeypatch):
    await _add_keys(api_walk, *_PAID, ("gemini", "free"))
    await _returned_job(990933, monkeypatch)
    async with get_session() as s:
        row = await s.get(DeepJobRow, 990933)
        row.status, row.started_at = "running", datetime(2026, 11, 26, 13, 5)
    async with get_session() as s:
        await s.delete(await s.get(ProjectRow, PID))   # Postgres also cascades the job away
    finish = AsyncMock()
    monkeypatch.setattr(job_queue, "_finish", finish)
    await job_queue._execute(row)
    finish.assert_awaited_once_with(990933, status="error",
                                    error_message="project_disabled",
                                    result_meta={"error_class": "project_disabled"},
                                    expect_started_at=row.started_at)
    assert api_walk.picks == api_walk.sent == []


@pytest.mark.parametrize("rules", [{}, {"daily_cost_cap_usd": 0}], ids=["uncapped", "capped"])
async def test_a_returned_job_is_walked_exactly_like_a_queued_one(api_walk, monkeypatch, rules):
    await _add_keys(api_walk, *_PAID, ("sambanova", "free"))
    await _returned_job(990934, monkeypatch, **rules)
    await _running_job(990935)                        # never handed off
    returned = await _dispatch_claimed(990934)
    walked = (list(api_walk.picks), list(api_walk.sent))
    api_walk.picks.clear()
    api_walk.sent.clear()
    queued = await _dispatch_claimed(990935)
    assert (api_walk.picks, api_walk.sent) == walked
    assert (queued.status, queued.error_message) == (returned.status, returned.error_message)


@pytest.mark.parametrize("emptied", [True, False], ids=["emptied", "still-configured"])
async def test_a_disabled_projects_handoff_ends_instead_of_reaching_the_api(api_walk, monkeypatch,
                                                                              emptied):
    await _add_keys(api_walk, *_PAID, ("gemini", "free"))
    project = await _project(["llm:chat", "llm:agent"])
    assert await subscription_primary.hand_off(await _running_job(990936), project, dict(_REQ))
    async with get_session() as s:
        (await s.get(ProjectRow, PID)).is_active = False
        handed = (await s.get(DeepJobRow, 990936)).run_after
    if emptied:
        monkeypatch.setattr(get_settings(), "SUBSCRIPTION_PRIMARY", "{}")
    late = handed + timedelta(seconds=subscription_primary.DEFAULT_QUEUE_TIMEOUT_S + 1)
    assert await subscription_primary.expire_overdue(now=late) == 1
    async with get_session() as s:
        job = await s.get(DeepJobRow, 990936)
        run = await s.get(AgentRunRow, 990936)
        usage = (await s.scalars(select(UsageLogRow))).all()
    assert (job.capability, job.status) == ("agent:codex", "error")
    assert job.error_message == job.result_meta["error_class"] == "project_disabled"
    assert "fallback_request" not in job.request["client_job"] and run.outcome == "failed"
    assert usage == [] and api_walk.picks == api_walk.sent == []
    assert await subscription_primary.expire_overdue(now=late) == 0


async def test_a_missing_projects_handoff_is_not_returned_to_the_api(primary_on):
    project = await _project(["llm:chat", "llm:agent"])
    assert await subscription_primary.hand_off(await _running_job(990937), project, dict(_REQ))
    async with get_session() as s:
        handed = (await s.get(DeepJobRow, 990937)).run_after
    async with get_session() as s:
        await s.delete(await s.get(ProjectRow, PID))   # Postgres also cascades the job away
    late = handed + timedelta(seconds=subscription_primary.DEFAULT_QUEUE_TIMEOUT_S + 1)
    await subscription_primary.expire_overdue(now=late)
    async with get_session() as s:
        job = await s.get(DeepJobRow, 990937)
    assert job is None or (job.capability, job.status) == ("agent:codex", "error")
