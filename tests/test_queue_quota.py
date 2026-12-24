"""A queue job whose subscriptions are all out of quota says so and names the earliest reset."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from aibroker.agent.events import RunFailed, RunTimedOut
from aibroker.agent.runs import append_event
from aibroker.db import get_session
from aibroker.db.models import (
    AgentLoginStatusRow,
    AgentRunEventRow,
    AgentRunRow,
    DeepJobRow,
    ProjectRow,
)
from aibroker.services import job_queue, subscription_chain
from tests.test_job_queue import ON_SQLITE
from tests.test_queue_subscription_steps import (  # noqa: F401 - subscriptions is a fixture
    subscription_account_block,
    subscriptions,
)
from tests.test_subscription_only import (  # noqa: F401 - api is a fixture
    BODY,
    CODE,
    FREE,
    QUEUE,
    SUBS,
    _claim,
    _get,
    _set_steps,
    api,
    client,
)

CLAUDE, CODEX = ("claude-b", "agent:claude"), ("owner", "agent:codex")
NOW = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
SOON, LATER = NOW + timedelta(hours=11), NOW + timedelta(days=3)
REAL_ACCOUNT = subscription_chain._account
OFFICE = {"messages": BODY["messages"], "no_paid": True}


@pytest.fixture
def queue(api, monkeypatch):  # noqa: F811
    monkeypatch.setattr(subscription_chain, "account_block", subscription_account_block)
    monkeypatch.setattr(subscription_chain, "policy_for", lambda _: SimpleNamespace(
        ordered_accounts=lambda _: ("claude-b",)))
    return api


async def _pause(pool: tuple[str, str], until: datetime, *, confirmed: bool) -> None:
    """A parked run of another client: `confirmed` when the CLI named the reset, else a short backoff."""
    account, capability = pool
    async with get_session() as s:
        project = await s.scalar(select(func.max(ProjectRow.id)))
        job = DeepJobRow(project_id=project, capability=capability, status="pending", request={})
        s.add(job)
        await s.flush()
        run = job.id
        s.add(AgentRunRow(run_id=run, project_id=project, capability=capability, task_id="t", account_id=account))
        await s.flush()
        s.add(AgentRunEventRow(run_id=run, seq=1, ts=NOW - timedelta(minutes=5), type="run.waiting_quota", payload={
            "pool_account_id": account, "pool_capability": capability, "not_before": until.isoformat(),
            "reset_reported": confirmed, "reason": "You've hit your usage limit."}))


async def _measured(percent: float, resets_at: datetime, provider="codex-sub", account="owner") -> None:
    async with get_session() as s:
        s.add(AgentLoginStatusRow(
            provider=provider, account_id=account, logged_in=True, checked_at=NOW,
            changed_at=NOW - timedelta(days=9), quota_reading={
                "measured_at": (NOW - timedelta(minutes=5)).isoformat(),
                "windows": [{"window": "week", "percent_used": percent,
                             "resets_at": resets_at.replace(tzinfo=UTC).isoformat()}]}))


def _submit(api, body: dict) -> int:  # noqa: F811
    reply = client.post(f"/v1/jobs?queue={QUEUE}", headers=api.headers, json=body)
    assert reply.status_code == 202, reply.text
    return reply.json()["job_id"]


async def _expired(api, body: dict = OFFICE) -> dict:  # noqa: F811
    """The answer a client polls after the deadline of the queue has passed."""
    job_id = _submit(api, body)
    async with get_session() as s:
        (await s.get(DeepJobRow, job_id)).created_at = NOW - timedelta(seconds=301)
    await _claim(job_id)
    return client.get(f"/v1/jobs/{job_id}", headers=api.headers).json()


def _at(answer: dict) -> datetime:
    return datetime.fromisoformat(answer["retry_at"]).astimezone(UTC).replace(tzinfo=None)


@pytest.mark.parametrize("body", [OFFICE, BODY])
async def test_both_paused_name_the_earliest_real_reset(queue, body):
    """24.12.2026: Codex was paused for minutes only, its week ends in three days."""
    await _pause(CLAUDE, SOON + timedelta(seconds=5), confirmed=True)
    await _pause(CODEX, NOW + timedelta(minutes=20), confirmed=False)
    await _measured(100.0, LATER)
    answer = await _expired(queue, body)
    assert (answer["status"], answer["error_code"], _at(answer)) == ("error", "quota_exhausted", SOON)
    assert "deadline elapsed" in answer["error"] and "out of quota until" in answer["error"]
    assert answer["route"]["queue"] == QUEUE
    queue.run_chat.assert_not_awaited()


async def test_a_backoff_is_not_reported_as_the_reset(queue):
    await _pause(CLAUDE, SOON, confirmed=True)
    await _pause(CODEX, NOW + timedelta(minutes=20), confirmed=False)
    answer = await _expired(queue)
    assert (answer["error_code"], answer["retry_at"]) == ("quota_exhausted", None)
    assert "reset time is unknown" in answer["error"]


@pytest.mark.parametrize("body, code", [(OFFICE, "internal_error"), (BODY, CODE)])
@pytest.mark.parametrize("paused", [(), (CLAUDE,), (CODEX,)])
async def test_a_free_subscription_keeps_the_earlier_error(queue, body, code, paused):
    for pool in paused:
        await _pause(pool, SOON, confirmed=True)
    answer = await _expired(queue, body)
    assert (answer["error_code"], answer["retry_at"]) == (code, None)
    assert answer["error"] == f"route queue {QUEUE}: deadline elapsed"


async def test_a_queue_with_an_api_step_keeps_the_earlier_error(queue):
    await _pause(CLAUDE, SOON, confirmed=True)
    await _pause(CODEX, SOON, confirmed=True)
    await _set_steps([*SUBS, FREE])
    assert (await _expired(queue))["error_code"] == "internal_error"


@pytest.mark.parametrize("event, code", [
    (RunFailed(error_class="quota_exhausted", message="You've hit your usage limit."), "quota_exhausted"),
    (RunFailed(error_class="cli_error", message="boom"), CODE), (RunTimedOut(limit="deadline"), CODE)])
async def test_a_leg_refused_by_the_quota_counts_as_spent(queue, event, code):
    """The pause of Codex was over, this job itself met the limit. A crash of the same leg is a real failure."""
    await _pause(CLAUDE, SOON + timedelta(seconds=5), confirmed=True)
    job_id = _submit(queue, BODY)
    assert (await _claim(job_id)).capability == "agent:codex"
    await append_event(job_id, event)
    await _measured(100.0, LATER)
    async with get_session() as s:
        (await s.get(DeepJobRow, job_id)).created_at = NOW - timedelta(seconds=301)
    await _claim(job_id)
    answer = client.get(f"/v1/jobs/{job_id}", headers=queue.headers).json()
    assert answer["error_code"] == code
    assert answer["retry_at"] is None if code == CODE else _at(answer) == SOON


@pytest.mark.skipif(ON_SQLITE, reason="cancel and media checks of the last retry: Postgres only")
@pytest.mark.parametrize("body", [OFFICE, BODY])
async def test_the_last_retry_names_the_quota_too(queue, body):
    await _pause(CLAUDE, SOON, confirmed=True)
    await _pause(CODEX, LATER, confirmed=True)
    job_id = _submit(queue, body)
    await _claim(job_id, job_queue._MAX_RETRIES)
    job = await _get(job_id)
    assert job.status == "error" and "gave up after" in job.error_message
    assert job.result_meta["error_class"] == "quota_exhausted"


@pytest.fixture
def two_logins(queue, monkeypatch):
    """Two Claude logins, the account of a run is chosen by the real code."""
    async def account(project_id, provider, proven=frozenset()):
        return await REAL_ACCOUNT(project_id, provider, proven)
    monkeypatch.setattr(subscription_chain, "_account", account)
    monkeypatch.setattr(subscription_chain, "policy_for", lambda _: SimpleNamespace(
        ordered_accounts=lambda _: ("claude-b", "claude-c")))
    return queue


async def _refused_by_claude(api) -> dict:  # noqa: F811
    job_id = _submit(api, BODY)
    assert (await _claim(job_id)).capability == "agent:claude"
    async with get_session() as s:
        assert (await s.get(AgentRunRow, job_id)).account_id == "claude-b"
    await append_event(job_id, RunFailed(error_class="quota_exhausted", message="You've hit your usage limit."))
    async with get_session() as s:
        (await s.get(DeepJobRow, job_id)).created_at = NOW - timedelta(seconds=301)
    await _claim(job_id)
    return client.get(f"/v1/jobs/{job_id}", headers=api.headers).json()


async def test_a_free_second_login_is_not_a_spent_quota(two_logins):
    await _pause(CODEX, SOON, confirmed=True)
    answer = await _refused_by_claude(two_logins)
    assert (answer["status"], answer["error_code"], answer["retry_at"]) == ("error", CODE, None)


async def test_the_refused_login_and_the_paused_one_are_a_spent_quota(two_logins):
    await _pause(CODEX, LATER, confirmed=True)
    await _pause(("claude-c", "agent:claude"), SOON, confirmed=True)
    answer = await _refused_by_claude(two_logins)
    assert (answer["error_code"], answer["retry_at"]) == ("quota_exhausted", None)  # claude-b did not say when


async def test_the_login_that_resets_first_gives_the_time(two_logins):
    """claude-b has a short backoff, so it would be picked, but its week ends in three days."""
    hour = NOW + timedelta(hours=1)
    await _pause(CODEX, LATER, confirmed=True)
    await _pause(CLAUDE, NOW + timedelta(minutes=20), confirmed=False)
    await _measured(100.0, LATER, "claude-sub", "claude-b")
    await _pause(("claude-c", "agent:claude"), hour + timedelta(seconds=5), confirmed=True)
    assert await REAL_ACCOUNT(1, "claude-sub") == "claude-b"
    assert _at(await _expired(two_logins)) == hour


async def test_an_unreadable_quota_state_still_ends_the_job(queue, monkeypatch):
    async def broken(*_a, **_k):
        raise RuntimeError("database")
    monkeypatch.setattr(subscription_chain, "account_block", broken)
    assert (await _expired(queue))["error_code"] == "internal_error"
