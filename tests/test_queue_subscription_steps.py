"""Office queue PR2: a route queue's leading subscription steps run through the subscription
hand-off, each within its own step budget; a failed or exhausted subscription leaves the queue's
API steps to answer."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from aibroker.agent import policy
from aibroker.agent.adapter import AgentRunSpec
from aibroker.agent.claude_tool_turn import build_tool_argv
from aibroker.agent.client_tools import clear_pending_call, publish_call, submit_result, take_result
from aibroker.agent.events import ModelObserved, RunCompleted, RunFailed, RunTimedOut
from aibroker.agent.runs import append_event
from aibroker.config import Settings, get_settings
from aibroker.db import get_session
from aibroker.db.models import ApiKeyRow, DeepJobRow, ProjectRow, UsageLogRow
from aibroker.routes import management_observability
from aibroker.routing.queues import QueueStep, QueueVersion
from aibroker.services import job_queue, llm_service, subscription_chain, subscription_primary
from aibroker.services.subscription_chain import account_block as subscription_account_block

CODEX, CLAUDE = "codex-sub/gpt-6.2-astra", "claude-sub/claude-sonnet-5-5"
TERRA, HAIKU = "codex-sub/gpt-6.1-terra", "claude-sub/claude-haiku-5-5"
PID = 990951
REQ = {"messages": [{"role": "user", "content": "plan the day"}], "model": None, "max_tokens": 500,
       "temperature": 0.2, "response_format": None, "workflow": "dispatcher", "queue": "agent.office"}


def _office(**kw) -> QueueVersion:
    steps = (QueueStep("codex-sub", model=CODEX, timeout_ms=20_000),
             QueueStep("claude-sub", model=CLAUDE, timeout_ms=15_000),
             QueueStep("gemini", tier="free", timeout_ms=10_000),
             QueueStep("gemini", tier="paid", timeout_ms=10_000))
    base = {"name": "agent.office", "version": 1, "capability": "chat:smart", "steps": steps,
            "deadline_ms": 55_000, "kind": "agent"}
    return QueueVersion(**{**base, **kw})


def _office_with_haiku() -> QueueVersion:
    return _office(steps=(QueueStep("codex-sub", model=TERRA, timeout_ms=20_000),
                           QueueStep("claude-sub", model=HAIKU, timeout_ms=8000, follow_latest=True),
                           QueueStep("gemini", tier="free", timeout_ms=10_000)),
                   deadline_ms=38_000)


@pytest.fixture
def subscriptions(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "AGENT_SUBSCRIPTION_CODEX_ENABLED", True)
    monkeypatch.setattr(s, "AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF", True)
    monkeypatch.setattr(s, "AGENT_PAID_CONTINUATION_VERIFIED_OFF", True)
    monkeypatch.setattr(subscription_chain, "subscription_model_verified", lambda m: True)
    monkeypatch.setattr(subscription_chain, "project_allowed", lambda pid: True)
    monkeypatch.setattr(subscription_chain, "policy_violation", lambda *a: None)
    monkeypatch.setattr(subscription_chain, "account_block", AsyncMock(return_value=None))

    async def account(project_id, provider):
        return "owner" if provider == "codex-sub" else "claude-b"
    monkeypatch.setattr(subscription_chain, "_account", account)
    monkeypatch.setattr(subscription_primary, "wake_worker", AsyncMock())


async def _job(job_id: int, request=None, capability="chat:smart"):
    async with get_session() as s:
        if await s.get(ProjectRow, PID) is None:
            s.add(ProjectRow(id=PID, name="office", project_key_hash="h", project_key_prefix="p",
                             allowed_scopes=["llm:chat", "llm:agent"]))
    async with get_session() as s:   # the project is committed first: Postgres enforces the foreign key
        s.add(DeepJobRow(id=job_id, project_id=PID, capability=capability, status="running",
                         retry_count=0, request=dict(request or REQ), started_at=datetime.now(UTC).replace(tzinfo=None)))
    async with get_session() as s:
        return await s.get(DeepJobRow, job_id), await s.get(ProjectRow, PID)


MODELS = (CODEX, CLAUDE)
BUDGETS = {CODEX: 20, CLAUDE: 15}


def _sniffer_request(**overrides):
    tools = [{"type": "function", "function": {"name": name, "parameters": {
        "type": "object", "properties": {}, "required": [], "additionalProperties": False,
    }}} for name in ("catalog_search", "catalog_coverage")]
    return {**REQ, "queue": "agent.sniffer", "key_tier": "free", "tools": tools,
            "tool_choice": "auto", **overrides}


@pytest.mark.parametrize("success", [True, False])
async def test_sniffer_subscription_turn_keeps_tools_and_no_shell(subscriptions, monkeypatch, success):
    monkeypatch.setattr(get_settings(), "SNIFFER_SUBSCRIPTION_PROJECT_ID", PID)
    monkeypatch.setattr(subscription_primary, "subscription_tools_accepted",
                        lambda model, project: model == CODEX and project == PID)
    request = _sniffer_request()
    row, project = await _job(990971, request, "chat:sales")
    assert subscription_primary.wants_subscription(PID, row.capability, request, MODELS)
    route = {"queue": "agent.sniffer", "version": 3, "steps": [], "chosen": None}
    assert await subscription_primary.hand_off(
        row, project, request, models=(CLAUDE, CODEX), route=route)
    async with get_session() as s:
        job = await s.get(DeepJobRow, row.id)
        assert job.capability == "agent:codex" and job.status == "pending"
        client = job.request["client_job"]
        assert client["tools"] == request["tools"] and client["tool_choice"] == "required"
        assert client["no_shell"] is True
        assert client["sniffer_direct_tools"] is True
        assert client["fallback_request"]["key_tier"] == "free"
        job.status = "running"
    await publish_call(row.id, "call_1", "catalog_search", {})
    if success:
        assert await submit_result(row.id, PID, "call_1", True, "read result")
        assert await take_result(row.id, "call_1") == (True, "read result", False)
        await append_event(row.id, ModelObserved(
            model="response-model", kind="response", source="test"))
        await append_event(row.id, RunCompleted(final_text="answer"))
    else:
        await clear_pending_call(row.id)
        await append_event(row.id, RunFailed(error_class="worker_error", message="test"))
    async with get_session() as s:
        job = await s.get(DeepJobRow, row.id)
        actual = job.result_meta["route"]
        assert actual["version"] == 3 and actual["queue"] == "agent.sniffer"
        selected = {"provider": "codex-sub", "model": CODEX}
        assert actual["chosen"] == (selected if success else None)
        step, = actual["steps"]
        assert step["outcome"] == ("ok" if success else "failed") and step["ms"] >= 0
        assert step["model"] == CODEX
        if success:
            assert job.status == "done" and job.result_text == "answer"
            assert job.result_meta["model_served"] == "response-model"
            assert job.result_meta["finish_reason"] == "stop"
        else:
            assert job.status == "error"


@pytest.mark.parametrize("accepted", [True, False])
async def test_sniffer_tools_go_to_claude_after_a_failed_codex(subscriptions, monkeypatch, accepted):
    monkeypatch.setattr(get_settings(), "SNIFFER_SUBSCRIPTION_PROJECT_ID", PID)
    monkeypatch.setattr(subscription_primary, "subscription_tools_accepted",
                        lambda model, project: project == PID and (model == CODEX or accepted))
    request = _sniffer_request(subscription_tried_models=[CODEX])
    row, project = await _job(990975, request, "chat:sales")
    assert await subscription_primary.hand_off(row, project, request, models=MODELS) is accepted
    if not accepted:
        return
    async with get_session() as s:
        job = await s.get(DeepJobRow, row.id)
        assert job.capability == "agent:claude"
        client = job.request["client_job"]
        assert client["model"] == CLAUDE and client["tools"] == request["tools"]
        assert client["tool_choice"] == "required"
        assert "sniffer_direct_tools" not in client
        assert job.request["allowed_tools"] == []
        spec = AgentRunSpec(
            run_id=row.id, capability=job.capability, prompt=job.request["prompt"], workspace=".",
            account_id="owner", client_tools=client["tools"], tool_choice=client["tool_choice"])
    argv = build_tool_argv(spec)
    assert argv[argv.index("--tools") + 1] == ""      # no shell, no files: only the two caller tools
    assert "mcp__broker__catalog_search" in " ".join(argv)


@pytest.mark.parametrize(("value", "ids"), [
    ("2", {2}), (2, {2}), ("0", set()), ("2,7", {2, 7}), (" 2 , 7 ", {2, 7}),
])
def test_claude_handoff_setting_lists_projects(monkeypatch, value, ids):
    admitted = Settings(CLAUDE_HANDOFF_PROJECT_ID=value).CLAUDE_HANDOFF_PROJECT_ID
    monkeypatch.setattr(get_settings(), "CLAUDE_HANDOFF_PROJECT_ID", admitted)
    refusal = "Claude subscription handoff is not enabled for this project"
    open_to = {pid for pid in (2, 7, 27) if subscription_chain._route_closed(
        ProjectRow(id=pid, name="p"), CLAUDE) != refusal}
    assert open_to == ids


@pytest.mark.parametrize("value", ["", "2,", "2;7", "-1", "two"])
def test_claude_handoff_setting_refuses_junk(value):
    with pytest.raises(ValueError):
        Settings(CLAUDE_HANDOFF_PROJECT_ID=value)


@pytest.mark.parametrize("override", [
    {"queue": "agent.office"}, {"key_tier": "paid"}, {"tools": []},
    {"tool_choice": "required"},
    {"tools": [{"type": "function", "function": {"name": "catalog_search"}}]},
])
def test_sniffer_named_subscription_grant_is_exact(monkeypatch, override):
    monkeypatch.setattr(get_settings(), "SNIFFER_SUBSCRIPTION_PROJECT_ID", PID)
    request = _sniffer_request()
    assert not subscription_primary.wants_subscription(PID + 1, "chat:sales", request, MODELS)
    assert not subscription_primary.wants_subscription(PID, "chat:smart", request, MODELS)
    assert not subscription_primary.wants_subscription(PID, "chat:sales", request, None)
    assert not subscription_primary.wants_subscription(
        PID, "chat:sales", _sniffer_request(**override), MODELS)


async def test_the_first_subscription_step_runs_within_its_own_budget(subscriptions, monkeypatch):
    row, project = await _job(990951)
    # deadline_s counts from created_at, which the DB truncates to whole seconds: freeze both ends
    frozen = datetime(2026, 12, 19, 13, 0)

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return frozen.replace(tzinfo=tz)

    monkeypatch.setattr(subscription_primary, "datetime", _Clock)
    row.created_at = frozen
    assert await subscription_primary.hand_off(row, project, dict(REQ), models=MODELS, budgets=BUDGETS)
    async with get_session() as s:
        job = await s.get(DeepJobRow, 990951)
    assert job.capability == "agent:codex" and job.status == "pending"
    req = job.request
    assert (req["wall_timeout_s"], req["idle_timeout_s"], req["deadline_s"]) == (20, 20, 20)
    assert req["client_job"]["model"] == CODEX
    assert req["client_job"]["queue_timeout_s"] <= 20          # waiting for a slot is part of the step
    assert req["client_job"]["fallback_request"]["queue"] == "agent.office"


async def test_handoff_is_bounded_by_the_job_deadline(subscriptions):
    row, project = await _job(990959)
    row.created_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=49)
    assert await subscription_primary.hand_off(
        row, project, dict(REQ), models=MODELS, budgets=BUDGETS, queue_deadline_s=55,
    )
    async with get_session() as s:
        job = await s.get(DeepJobRow, row.id)
    assert 0 < job.request["wall_timeout_s"] <= 6
    assert job.request["deadline_s"] <= 55
    assert 0 < job.request["client_job"]["queue_timeout_s"] <= 6


async def test_discovered_subscription_handoff_keeps_exact_id_and_worker_proof_marker(
    subscriptions, monkeypatch,
):
    discovered = "codex-sub/gpt-7.2-terra"
    monkeypatch.setattr(policy, "policy_for", lambda _: policy.ProjectPolicy(
        frozenset({"family:codex-sub/terra"}), frozenset({"owner"})))
    monkeypatch.setattr(subscription_chain, "_account", AsyncMock(return_value="owner"))
    row, project = await _job(990961)
    assert await subscription_primary.hand_off(
        row, project, dict(REQ), models=(discovered,), budgets={discovered: 10},
        proofs={discovered: {"owner"}}, queue_deadline_s=45,
    )
    async with get_session() as s:
        job = await s.get(DeepJobRow, row.id)
    assert job.request["account_id"] == "owner"
    assert job.request["client_job"]["worker_verified_model"] is True
    assert job.request["client_job"]["model"] == discovered
    assert job.request["client_job"]["no_shell"] is True
    assert job.request["wall_timeout_s"] == 10


async def test_haiku_reserve_cannot_reset_the_queue_deadline_after_a_codex_attempt(subscriptions):
    queue = _office_with_haiku()
    req = {**REQ, "subscription_tried_models": [TERRA]}
    row, project = await _job(990960, req)
    row.created_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=33)
    steps = list(queue.steps[:2])
    models, budgets = subscription_chain.queue_subscription_routes(project, steps, frozenset({TERRA}))
    assert await subscription_primary.hand_off(row, project, req, models=models, budgets=budgets,
                                               queue_deadline_s=queue.deadline_ms / 1000)
    async with get_session() as s:
        job = await s.get(DeepJobRow, row.id)
    assert job.request["client_job"]["model"] == HAIKU
    assert job.request["deadline_s"] <= 38
    assert 0 < job.request["wall_timeout_s"] <= 5


@pytest.mark.parametrize("admitted", [0, PID + 1, PID, f"{PID + 1},{PID}"])
async def test_claude_handoff_project_scope_keeps_billing_checks(subscriptions, monkeypatch, admitted):
    _, project = await _job(990974)
    settings = get_settings()
    monkeypatch.setattr(settings, "CLAUDE_HANDOFF_PROJECT_ID", admitted)
    monkeypatch.setattr(subscription_chain, "policy_for", lambda _: policy.ProjectPolicy(
        models=frozenset({"claude-sonnet-5-5"}), accounts=frozenset({"owner"})))
    assert subscription_chain.route_configured(project, CLAUDE) is (str(PID) in str(admitted).split(","))
    assert subscription_chain.route_configured(project, CODEX)
    choice = await subscription_chain.choose(project, (CLAUDE,), frozenset(),
                                             has_room=AsyncMock(return_value=True))
    assert bool(choice.candidate) is (str(PID) in str(admitted).split(","))
    monkeypatch.setattr(settings, "AGENT_PAID_CONTINUATION_VERIFIED_OFF", False)
    assert not subscription_chain.route_configured(project, CLAUDE)


async def test_queue_timeout_then_subscription_success_keeps_both_legs(subscriptions, monkeypatch):
    row, project = await _job(990973)
    route = job_queue._route_meta(_office(), [])
    assert await subscription_primary.hand_off(row, project, dict(REQ), models=MODELS,
                                               budgets=BUDGETS, route=route)
    await append_event(row.id, RunTimedOut())
    async with get_session() as s:
        current = await s.get(DeepJobRow, row.id)
        current.status, current.started_at = "running", datetime.now(UTC).replace(tzinfo=None)
    monkeypatch.setattr(job_queue, "_job_queue_version", AsyncMock(return_value=(_office(), None)))
    await job_queue._execute(current)
    await append_event(row.id, RunCompleted(final_text="ok"))
    async with get_session() as s:
        result = await s.get(DeepJobRow, row.id)
        assert result.status == "done"
        route = result.result_meta["route"]
        assert route["chosen"] == {"provider": "claude-sub", "model": CLAUDE}
        assert [(s["model"], s["outcome"]) for s in route["steps"]] == [(CODEX, "timeout"), (CLAUDE, "ok")]
        assert result.result_meta.get("model_served") is None


async def test_haiku_skip_is_visible_in_the_successful_sol_receipt(subscriptions, monkeypatch):
    sol = "codex-sub/gpt-6.2-sol"
    queue = _office(name="agent.office.pm", version=7,
                    steps=(QueueStep("claude-sub", model=HAIKU, timeout_ms=8_000),
                           QueueStep("codex-sub", model=sol, timeout_ms=20_000),
                           QueueStep("claude-sub", model=CLAUDE, timeout_ms=15_000)))
    row, _ = await _job(990988, {**REQ, "queue": queue.name})
    monkeypatch.setattr(job_queue, "_job_queue_version", AsyncMock(return_value=(queue, None)))
    monkeypatch.setattr(subscription_chain, "subscription_model_verified", lambda model: model != HAIKU)

    await job_queue._execute(row)
    await append_event(row.id, RunCompleted(final_text="ok"))
    detail = await management_observability._request_detail(f"job-{row.id}")
    route = detail.job.route.model_dump(mode="json")

    assert (route["queue"], route["version"]) == (queue.name, 7)
    assert route["chosen"] == {"provider": "codex-sub", "model": sol}
    assert [(step["model"], step["outcome"]) for step in route["steps"]] == [(sol, "ok")]
    assert route["skipped_steps"] == [
        {"provider": "claude-sub", "model": HAIKU, "timeout_ms": 8_000,
         "reason": "subscription_model_unverified"},
    ]


async def test_exhausted_codex_goes_to_claude_then_to_the_api_steps(subscriptions):
    row, project = await _job(990952)
    route = job_queue._route_meta(_office(), [])
    assert await subscription_primary.hand_off(row, project, dict(REQ), models=MODELS,
                                               budgets=BUDGETS, route=route)
    await append_event(990952, RunFailed(error_class="quota_exhausted", message="limit"))
    async with get_session() as s:
        job = await s.get(DeepJobRow, 990952)
    assert (job.capability, job.status) == ("chat:smart", "pending")           # back to the queue
    assert job.request["subscription_tried_models"] == [CODEX] and job.request["queue"] == "agent.office"

    failed, = job.result_meta["route"]["steps"]
    assert failed["model"] == CODEX and failed["outcome"] == "failed"
    assert job.result_meta["route"]["chosen"] is None
    row2, project = await _job(990953, job.request)
    assert subscription_primary.wants_subscription(PID, "chat:smart", job.request, MODELS)
    assert await subscription_primary.hand_off(row2, project, dict(job.request), models=MODELS, budgets=BUDGETS)
    async with get_session() as s:
        second = await s.get(DeepJobRow, 990953)
    assert second.capability == "agent:claude" and second.request["client_job"]["model"] == CLAUDE
    assert second.request["wall_timeout_s"] == 15               # its own step's budget, not codex's
    assert second.request["account_id"] == "claude-b"           # account chosen by the Claude rotation

    both = {**REQ, "subscription_tried_models": [CODEX, CLAUDE]}
    assert not subscription_primary.wants_subscription(PID, "chat:smart", both, MODELS)
    row3, project = await _job(990954, both)
    assert not await subscription_primary.hand_off(row3, project, dict(both), models=MODELS, budgets=BUDGETS)


async def _dispatch(queue, req, hand):
    row = DeepJobRow(id=1, project_id=PID, capability="chat:smart", status="running", retry_count=0,
                     request=req, created_at=datetime.now(UTC).replace(tzinfo=None))
    walked: list = []

    async def fake_walk(q, trace, **kw):
        walked.append(q.name)

    with patch.object(job_queue, "_job_queue_version", AsyncMock(return_value=(queue, None))), \
         patch.object(job_queue, "_walk_on_queue", fake_walk), \
         patch.object(subscription_primary, "hand_off", hand), \
         patch.object(job_queue, "_requeue_or_fail", AsyncMock()):
        await job_queue._execute(row)
    return walked


async def test_the_dispatcher_hands_a_queue_job_to_its_subscription_steps(subscriptions):
    await _job(990955)
    hand = AsyncMock(return_value=True)
    walked = await _dispatch(_office(), dict(REQ), hand)
    assert hand.await_count == 1 and walked == []               # handed off: no API walk now
    kw = hand.await_args.kwargs
    assert kw["models"] == MODELS and kw["budgets"] == BUDGETS


async def test_when_no_subscription_can_serve_the_queue_walks_its_api_steps(subscriptions):
    await _job(990956)
    hand = AsyncMock(return_value=False)
    walked = await _dispatch(_office(), dict(REQ), hand)
    assert hand.await_count == 1 and walked == ["agent.office"]


async def test_a_queue_without_subscription_steps_never_uses_the_hand_off(subscriptions, monkeypatch):
    monkeypatch.setattr(get_settings(), "SUBSCRIPTION_PRIMARY", json.dumps(
        {str(PID): {"model": CODEX, "capabilities": ["chat:smart"]}}))      # the project list is ignored
    plain = _office(steps=(QueueStep("gemini", tier="free", timeout_ms=10_000),
                           QueueStep("groq", timeout_ms=10_000)))
    await _job(990957)
    hand = AsyncMock(return_value=True)
    walked = await _dispatch(plain, dict(REQ), hand)
    assert hand.await_count == 0 and walked == ["agent.office"]


@pytest.mark.parametrize(("case", "expected_calls"), [
    ("free", ["free"]), ("capped", []), ("paid", ["paid"]), ("expired", []),
    ("closed_reserve", ["free"]), ("closed_reserve_deadline", []),
])
async def test_api_fallback_respects_tiers_budget_and_original_deadline(
    subscriptions, monkeypatch, case, expected_calls,
):
    """Run the dispatcher, API walk and accounting path with only the provider boundary faked."""
    monkeypatch.setattr(get_settings(), "ROUTE_QUEUES_ENABLED", True)
    req = {**REQ, "subscription_tried_models": [CODEX, CLAUDE]}
    queue = _office()
    closed_reserve = case in ("closed_reserve", "closed_reserve_deadline")
    if closed_reserve:
        queue = _office_with_haiku()
        req["subscription_tried_models"] = [TERRA]
        monkeypatch.setattr(get_settings(), "AGENT_PAID_CONTINUATION_VERIFIED_OFF", False)
        monkeypatch.setattr(subscription_chain, "account_block", subscription_account_block)
    expired = case in ("expired", "closed_reserve_deadline")
    failed = {"provider": "codex-sub", "model": CODEX, "outcome": "failed", "ms": 124}
    if case in ("free", "paid"):
        req["subscription_tried"] = {"model": CODEX, "outcome": "failed"}
    row, _ = await _job(990958, req)
    if case in ("free", "paid"):
        prior = _office(version=2) if case == "paid" else queue
        row.result_meta = {"route": job_queue._route_meta(prior, [failed])}
    if expired:
        row.created_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=queue.run_deadline_ms / 1000 + 1)
    calls = []
    async with get_session() as s:
        on_postgres = s.get_bind().dialect.name == "postgresql"
        project = await s.get(ProjectRow, PID)
        project.daily_cost_cap_usd = 0.001 if case == "capped" else 1.0
        for tier in ("free", "paid") if case == "free" or closed_reserve else ("paid",):
            s.add(ApiKeyRow(provider="gemini", label=tier, tier=tier, token_encrypted=tier,
                            scopes=["llm:chat"]))

    async def call(**kwargs):
        tier = kwargs["api_key"]
        calls.append(tier)
        return "fixture answer", {
            "model": kwargs["model"], "tokens_in": 1, "tokens_out": 1,
            "cost_usd": float(tier == "paid") / 100,
            "latency_ms": 1, "cache_read_tokens": 0, "cache_write_tokens": 0,
        }

    async def pick_fixture_key(provider, scope, *, require_tier, **kwargs):
        # Only SQLite substitutes the PostgreSQL selector.
        async with get_session() as s:
            return await s.scalar(select(ApiKeyRow).where(
                ApiKeyRow.provider == provider, ApiKeyRow.tier == require_tier,
            ))

    monkeypatch.setattr(job_queue, "_job_queue_version", AsyncMock(return_value=(queue, None)))
    monkeypatch.setattr(job_queue, "alert", AsyncMock())
    if not on_postgres:
        monkeypatch.setattr(llm_service, "pick_and_reserve", pick_fixture_key)
    monkeypatch.setattr(llm_service, "call_llm", call)
    monkeypatch.setattr(llm_service, "estimate_llm_cost", lambda *args: 0.01)
    monkeypatch.setattr("aibroker.services.attempt.decrypt", lambda tier: tier)

    await job_queue._execute(row)
    async with get_session() as s:
        current = await s.get(DeepJobRow, row.id)
        assert current.status == ("done" if expected_calls else "error")
        if case in ("free", "paid"):
            route = current.result_meta["route"]
            assert route["chosen"]["provider"] == "gemini"
            assert route["version"] == 1
            attempts = [step for step in route["steps"] if step["provider"] == "codex-sub"]
            assert (attempts == [failed]) == (case == "free")
        if expired:
            assert "deadline elapsed" in current.error_message
        elif case == "capped":
            assert "daily budget cap reached" in current.error_message
        project_costs = list((await s.scalars(
            select(UsageLogRow.cost_usd).where(
                UsageLogRow.project_id == PID, UsageLogRow.cost_usd > 0
            )
        )).all())
        if on_postgres and case != "capped":
            selected_tiers = set((await s.scalars(
                select(ApiKeyRow.tier).where(ApiKeyRow.last_used_at.is_not(None))
            )).all())
            assert selected_tiers == set(expected_calls)
        if on_postgres and case == "paid":
            paid = await s.scalar(select(ApiKeyRow).where(ApiKeyRow.tier == "paid"))
            assert paid.daily_cost_used_usd == pytest.approx(0.01)
    assert calls == expected_calls
    assert project_costs == ([0.01] if case == "paid" else [])


@pytest.mark.parametrize("changed", [False, True])
async def test_api_then_subscription_resume_in_owner_order(subscriptions, monkeypatch, changed):
    queue = _office(steps=(QueueStep("gemini", tier="free", timeout_ms=5000),
                           QueueStep("codex-sub", model=CODEX, timeout_ms=10000),
                           QueueStep("gemini", tier="paid", timeout_ms=5000),
                           QueueStep("claude-sub", model=CLAUDE, timeout_ms=10000)))
    row, _ = await _job(990982 + int(changed))
    attempts = []

    async def api(*, queue, trace, **kwargs):
        step, = queue.steps
        attempts.append(step.tier)
        trace.append({"provider": step.provider, "model": step.tier, "outcome": "no_key", "ms": 0})

    monkeypatch.setattr(job_queue, "_job_queue_version", AsyncMock(return_value=(queue, None)))
    monkeypatch.setattr(job_queue, "run_chat", api)
    await job_queue._execute(row)
    assert attempts == ["free"]
    await append_event(row.id, RunTimedOut())
    async with get_session() as s:
        current = await s.get(DeepJobRow, row.id)
        assert current.request["_queue_next"] == 2
        current.status, current.started_at = "running", datetime.now(UTC).replace(tzinfo=None)
        previous_route = current.result_meta["route"]
    if changed:
        monkeypatch.setattr(job_queue, "_job_queue_version", AsyncMock(return_value=(_office(version=2), None)))
    await job_queue._execute(current)
    if not changed:
        await append_event(row.id, RunCompleted(final_text="ok"))
    async with get_session() as s:
        result = await s.get(DeepJobRow, row.id)
        if changed:
            assert result.status == "error" and attempts == ["free"]
            assert result.result_meta["route"] == previous_route
        else:
            assert result.status == "done" and attempts == ["free", "paid"]
            route = result.result_meta["route"]
            assert [step["model"] for step in route["steps"]] == ["free", CODEX, "paid", CLAUDE]


async def test_owner_order_stops_before_next_step(subscriptions, monkeypatch):
    queue = _office(steps=(QueueStep("gemini"), QueueStep("groq"), QueueStep("codex-sub", model=CODEX)))
    row, project = await _job(990984)
    stop = AsyncMock(return_value=False)
    run = AsyncMock(return_value=object())
    monkeypatch.setattr(job_queue, "_walk_on_queue", run)
    hand = AsyncMock(return_value=False)
    monkeypatch.setattr(subscription_primary, "hand_off", hand)

    async def walk(deadline=float("inf")):
        return await job_queue._walk_ordered(row, queue, REQ, [], [], deadline, project=project, should_stop=stop)

    assert await walk(0) is None
    run.assert_not_called()
    assert await walk() is run.return_value
    assert run.await_args.args[0].steps == queue.steps[:2]
    hand.assert_not_called()
    stop.return_value = True
    assert await walk() is job_queue.CANCELLED
    stop.return_value = False
    run.return_value = job_queue.CONTENT_FAILED
    assert await walk() is job_queue.CONTENT_FAILED
    hand.assert_awaited_once()
