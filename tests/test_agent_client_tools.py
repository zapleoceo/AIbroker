"""Durable client tool handoff: ownership, schema, replay, and terminal state."""
from __future__ import annotations

import asyncio
import os
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from test_agent_codex_app_server import TOOL, _Adapter, _Dyn, _Process

from aibroker.agent import events as ev
from aibroker.agent.accounts import quota_resets
from aibroker.agent.adapter import AgentRunSpec
from aibroker.agent.client_tools import (
    ClientToolConflict,
    publish_call,
    submit_result,
    take_result,
)
from aibroker.agent.codex_app_server import run_tool_turn
from aibroker.agent.executor import (
    ExecConfig,
    _stream,
    exec_config_from_settings,
    execute_run,
)
from aibroker.agent.fake import FakeAgentCLI
from aibroker.agent.lock import Lease, StaleLease
from aibroker.agent.registry import clear_adapters, register_adapter
from aibroker.agent.runs import append_event
from aibroker.auth import generate_project_key, hash_project_key
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AgentRunRow, DeepJobRow, ProjectRow
from aibroker.providers import subscriptions
from aibroker.routes import proxy

TOOLS = [{"type": "function", "function": {"name": "lookup",
          "parameters": {"type": "object", "properties": {"id": {"type": "integer"}},
                         "required": ["id"]}}}]


async def _job() -> int:
    key = generate_project_key()
    async with get_session() as s:
        s.add(ProjectRow(id=91, name="tool-test", project_key_hash=hash_project_key(key),
                         project_key_prefix=key[:12], allowed_scopes=["llm:agent"],
                         is_active=True, notes=""))
        s.add(ProjectRow(id=92, name="other-tool-test", project_key_hash=hash_project_key(key),
                         project_key_prefix=key[:12], allowed_scopes=["llm:agent"],
                         is_active=True, notes=""))
        await s.flush()
        row = DeepJobRow(project_id=91, capability="agent:codex", status="running",
                         request={"model": "gpt-6.1-sol", "account_id": "owner",
                                  "client_job": {"tools": TOOLS, "tool_choice": "auto"}})
        s.add(row)
        await s.flush()
        s.add(AgentRunRow(run_id=row.id, project_id=91, capability="agent:codex",
                          task_id="tool-fixture", account_id="owner",
                          model="gpt-6.1-sol"))
        return row.id


@pytest.mark.skipif("sqlite" in os.environ.get("DATABASE_URL", ""), reason="row locks need Postgres")
async def test_usage_recorded_at_the_same_moment_keeps_the_call():
    job_id = await _job()
    for n in range(12):
        await asyncio.gather(append_event(job_id, ev.Usage(total_tokens=1, reasoning_tokens=1)),
                             publish_call(job_id, f"c{n}", "lookup", {"id": n}))
        assert await submit_result(job_id, 91, f"c{n}", True, "ok")
        assert await take_result(job_id, f"c{n}") == (True, "ok", False)
    async with get_session() as s:
        assert (await s.get(DeepJobRow, job_id)).result_meta["usage_observed"]["total_tokens"] == 12


async def test_client_tool_result_is_owned_and_idempotent(monkeypatch):
    job_id = await _job()
    with pytest.raises(ClientToolConflict, match="schema"):
        await publish_call(job_id, "bad", "lookup", {"id": "string"})
    await publish_call(job_id, "c1", "lookup", {"id": 3})
    with pytest.raises(LookupError):
        await submit_result(job_id, 92, "c1", True, "ok")
    with pytest.raises(ClientToolConflict, match="call id"):
        await submit_result(job_id, 91, "other", True, "ok")
    with pytest.raises(ValueError, match="limit"):
        await submit_result(job_id, 91, "c1", True, "x" * 65537)
    assert await take_result(job_id, "c1") is None
    assert await submit_result(job_id, 91, "c1", True, "ok") is True
    assert await submit_result(job_id, 91, "c1", True, "ok") is False
    with pytest.raises(ClientToolConflict, match="different"):
        await submit_result(job_id, 91, "c1", True, "changed")
    assert await take_result(job_id, "c1") == (True, "ok", False)
    assert await submit_result(job_id, 91, "c1", True, "ok") is False
    with pytest.raises(ClientToolConflict, match="already pending"):
        await publish_call(job_id, "c1", "lookup", {"id": 3})
    monkeypatch.setattr(proxy, "project_allowed", lambda _id: True)
    monkeypatch.setattr(proxy, "policy_violation", lambda *_: None)
    ctx = SimpleNamespace(project=SimpleNamespace(id=92), has_scope=lambda _: True)
    with pytest.raises(HTTPException) as exc:
        await proxy.jobs_tool_result(job_id, proxy.ClientToolResultIn(
            call_id="c1", success=True, content="ok"), ctx=ctx)
    assert exc.value.status_code == 404


async def test_pending_job_exposes_only_declared_call_and_deadline_blocks_result(monkeypatch):
    job_id = await _job()
    await publish_call(job_id, "c1", "lookup", {"id": 3})
    async with get_session() as s:
        row = await s.get(DeepJobRow, job_id)
        response = proxy._job_response(row)
        assert response.status == "pending" and response.finish_reason == "tool_calls"
        assert response.tool_calls == [{"id": "c1", "type": "function",
                                        "function": {"name": "lookup", "arguments": '{"id":3}'}}]
        meta = dict(row.result_meta)
        meta["client_tool"] = {**meta["client_tool"], "deadline": "2000-01-01T00:00:00"}
        row.result_meta = meta
    with pytest.raises(ClientToolConflict, match="expired"):
        await submit_result(job_id, 91, "c1", True, "too late")
    with pytest.raises(ClientToolConflict, match="expired"):
        await take_result(job_id, "c1")


def test_legacy_canary_alias_follows_catalog_without_project_restriction(monkeypatch):
    settings = SimpleNamespace(AGENT_SUBSCRIPTION_CODEX_TOOLS_CANARY_PROJECT_IDS="12",
                               AGENT_SUBSCRIPTION_CODEX_TOOLS_CANARY_MODELS='["codex-sub/gpt-6.1-sol"]')
    monkeypatch.setattr(subscriptions, "get_settings", lambda: settings)
    monkeypatch.setattr(subscriptions, "subscription_model_verified", lambda model: model == "codex-sub/gpt-6.1-sol")
    assert subscriptions.subscription_tool_model_canary("codex-sub/gpt-6.1-sol", 12)
    assert subscriptions.subscription_tool_model_canary("codex-sub/gpt-6.1-sol", 11)
    assert not subscriptions.subscription_tool_model_canary("codex-sub/gpt-6-luna", 12)
    settings.AGENT_SUBSCRIPTION_CODEX_TOOLS_CANARY_PROJECT_IDS = "12,12"
    assert subscriptions.subscription_tool_model_canary("codex-sub/gpt-6.1-sol", 12)


async def test_sixty_four_tool_calls_are_allowed_and_next_is_refused() -> None:
    job_id = await _job()
    for number in range(64):
        call_id = f"limit-{number}"
        await publish_call(job_id, call_id, "lookup", {"id": number})
        assert await submit_result(job_id, 91, call_id, True, "ok")
        assert await take_result(job_id, call_id) == (True, "ok", False)
    with pytest.raises(ClientToolConflict, match="limit reached"):
        await publish_call(job_id, "limit-64", "lookup", {"id": 64})


async def _expire(job_id: int) -> None:
    async with get_session() as s:
        row = await s.get(DeepJobRow, job_id)
        meta = dict(row.result_meta)
        meta["client_tool"] = {**meta["client_tool"], "deadline": "2000-01-01T00:00:00"}
        row.result_meta = meta


async def test_take_result_returns_ready_result_after_deadline():
    job_id = await _job()
    await publish_call(job_id, "c1", "lookup", {"id": 3})
    assert await submit_result(job_id, 91, "c1", True, "ok") is True
    await _expire(job_id)       # the worker's ~1s poll lands after the deadline
    assert await take_result(job_id, "c1") == (True, "ok", False)


async def test_poll_hides_expired_pending_call():
    job_id = await _job()
    await publish_call(job_id, "c1", "lookup", {"id": 3})
    await _expire(job_id)
    async with get_session() as s:
        response = proxy._job_response(await s.get(DeepJobRow, job_id))
    assert response.status == "pending"
    assert response.tool_calls is None and response.finish_reason is None
    assert response.poll_after_s is not None


class _Idle:
    """Adapter that never emits: the run is parked in a tool wait when its lease is lost."""

    async def start(self, spec):
        await asyncio.Event().wait()
        yield  # pragma: no cover

    async def cancel(self):
        return None


async def test_lease_loss_withdraws_pending_call():
    job_id = await _job()
    await publish_call(job_id, "c1", "lookup", {"id": 3})
    lease = Lease("owner", "s", job_id, 1)
    lease.lost.set()
    spec = AgentRunSpec(run_id=job_id, capability="agent:codex", prompt="p",
                        workspace=".", account_id="owner")
    with pytest.raises(StaleLease):
        await _stream(job_id, _Idle(), spec, {}, 60.0, 60.0, exec_config_from_settings(), lease)
    async with get_session() as s:
        assert proxy._job_response(await s.get(DeepJobRow, job_id)).tool_calls is None
    with pytest.raises(ClientToolConflict):
        await submit_result(job_id, 91, "c1", True, "ok")


async def test_cancel_during_tool_wait_yields_cancelled_outcome(monkeypatch, tmp_path):
    job_id = await _job()
    home = tmp_path / "codex-home"
    home.mkdir()
    spec = AgentRunSpec(run_id=job_id, capability="agent:codex", prompt="Find id 7",
                        workspace=str(tmp_path), account_id="owner", model="gpt-6.1-sol",
                        client_tools=[TOOL], tool_choice="required")

    async def spawn(*args, **kwargs):
        return _Process()

    async def publish_then_cancel(run_id, call_id, name, arguments, fences):
        await publish_call(run_id, call_id, name, arguments, fences)
        async with get_session() as s:
            (await s.get(AgentRunRow, run_id)).cancel_requested = True

    monkeypatch.setattr("aibroker.agent.codex_app_server.asyncio.create_subprocess_exec", spawn)
    monkeypatch.setattr("aibroker.agent.codex_app_server.publish_call", publish_then_cancel)
    monkeypatch.setattr("aibroker.agent.codex_app_server.permission_overrides",
                        lambda home, workspace: [])   # the POSIX path checks are not under test

    class Adapter(_Adapter):
        def start(self, run):
            # The fake subprocess needs an inert logical cwd; TMP can be inside the repository.
            return run_tool_turn(self, replace(run, workspace="/isolated-client-tool-test"))

    cfg = replace(exec_config_from_settings(), cancel_poll_s=60.0)   # only the tool wait can notice
    terminal, _ = await _stream(job_id, Adapter(home), spec, {}, 60.0, 60.0, cfg)
    assert ev.OUTCOME_BY_TYPE[terminal.type] == "cancelled", terminal.model_dump()


async def test_usage_limit_of_a_tool_run_pauses_the_account_and_keeps_usage(
        monkeypatch, tmp_path):
    """The executor sees the App Server tool path exactly like the plain path: the run parks,
    the account is paused until the reported reset and the turn's tokens are on the run."""
    job_id = await _job()
    async with get_session() as s:
        job = await s.get(DeepJobRow, job_id)
        job.request = {**job.request, "prompt": "Find id 7", "client_job": {
            **job.request["client_job"], "model": "gpt-6.1-sol",
            "provider": "openai-chatgpt-subscription"}}
    home = tmp_path / "codex-home"
    home.mkdir()
    limit = "You've hit your usage limit. Try again in 30 minutes."
    process = _Process()
    process.stdin = _Dyn(process.stdout, lambda m: [
        {"id": 3, "result": {"turn": {"id": "turn-1"}}},
        {"method": "thread/tokenUsage/updated", "params": {
            "threadId": "thread-1", "turnId": "turn-1", "tokenUsage": {"total": {
                "inputTokens": 40, "outputTokens": 12, "cachedInputTokens": 8}}}},
        {"method": "turn/completed", "params": {"threadId": "thread-1", "turn": {
            "id": "turn-1", "status": "failed",
            "error": {"message": limit, "codexErrorInfo": "usageLimitExceeded"}}}},
    ] if m.get("method") == "turn/start" else [])

    async def spawn(*args, **kwargs):
        return process

    monkeypatch.setattr("aibroker.agent.codex_app_server.asyncio.create_subprocess_exec", spawn)
    monkeypatch.setattr("aibroker.agent.codex_app_server.permission_overrides",
                        lambda home, workspace: [])   # the POSIX path checks are not under test

    class Cli(FakeAgentCLI):
        def start(self, run):
            return run_tool_turn(_Adapter(home), replace(run, workspace="/isolated-client-tool-test"))

    register_adapter("agent:codex", lambda: Cli([]))
    # the route, canary and project gates are not under test
    monkeypatch.setattr(get_settings(), "AGENT_SUBSCRIPTION_CODEX_ENABLED", True)
    monkeypatch.setattr("aibroker.agent.executor.subscription_tools_accepted", lambda *_a: True)
    monkeypatch.setattr("aibroker.agent.executor._access_problem", lambda _run: None)
    cfg = ExecConfig(workspace_root=str(tmp_path / "ws"), cancel_poll_s=0.05, env={},
                     codex_paid_continuation_verified_off=True)
    try:
        assert await execute_run(job_id, cfg) == "waiting_quota"
    finally:
        clear_adapters()
    async with get_session() as s:
        run = await s.get(AgentRunRow, job_id)
    assert (run.usage_input_tokens, run.usage_output_tokens,
            run.usage_cache_read_tokens) == (40, 12, 8)
    assert "owner" in await quota_resets(["owner"], "agent:codex")


async def test_lease_loss_keeps_accepted_ready_result():
    job_id = await _job()
    await publish_call(job_id, "c1", "lookup", {"id": 3})
    assert await submit_result(job_id, 91, "c1", True, "ok") is True
    lease = Lease("owner", "s", job_id, 1)
    lease.lost.set()
    spec = AgentRunSpec(run_id=job_id, capability="agent:codex", prompt="p",
                        workspace=".", account_id="owner")
    with pytest.raises(StaleLease):
        await _stream(job_id, _Idle(), spec, {}, 60.0, 60.0, exec_config_from_settings(), lease)
    assert await submit_result(job_id, 91, "c1", True, "ok") is False   # idempotent retry
    assert await take_result(job_id, "c1") == (True, "ok", False)


async def test_lease_loss_still_raises_when_withdrawing_the_call_fails(monkeypatch, caplog):
    job_id = await _job()
    await publish_call(job_id, "c1", "lookup", {"id": 3})

    async def broken(run_id):
        raise RuntimeError("db down")

    monkeypatch.setattr("aibroker.agent.executor.clear_pending_call", broken)
    lease = Lease("owner", "s", job_id, 1)
    lease.lost.set()
    spec = AgentRunSpec(run_id=job_id, capability="agent:codex", prompt="p",
                        workspace=".", account_id="owner")
    with caplog.at_level("ERROR"), pytest.raises(StaleLease):
        await _stream(job_id, _Idle(), spec, {}, 60.0, 60.0, exec_config_from_settings(), lease)
    assert any("could not withdraw the pending client tool" in r.message and r.exc_info
               for r in caplog.records)


@pytest.mark.parametrize("wait_s", [90, 300])
async def test_tool_call_deadline_follows_agent_tool_wait_s(monkeypatch, wait_s):
    from datetime import UTC, datetime

    monkeypatch.setattr(get_settings(), "AGENT_TOOL_WAIT_S", wait_s)
    job_id = await _job()
    before = datetime.now(UTC).replace(tzinfo=None)
    await publish_call(job_id, "c1", "lookup", {"id": 3})
    async with get_session() as s:
        deadline = datetime.fromisoformat(
            (await s.get(DeepJobRow, job_id)).result_meta["client_tool"]["deadline"])
    assert wait_s - 5 <= (deadline - before).total_seconds() <= wait_s + 5


LANDING = [{"type": "function", "function": {"name": "final_result", "parameters": {
    "type": "object", "additionalProperties": False, "required": ["css", "body", "concept_note"],
    "properties": {"css": {"type": "string", "maxLength": 40000},
                   "body": {"type": "string", "maxLength": 60000},
                   "concept_note": {"type": "string", "maxLength": 400}}}}}]


def test_schema_violation_names_the_rule_but_never_a_value():
    from aibroker.agent.client_tools import schema_violation
    secret = "SYNTHETIC-SECRET-VALUE " * 30                          # 690 chars, over 400
    args = {"css": "a", "body": "b", "concept_note": secret, "extra_key": "v"}
    detail = schema_violation(LANDING, "final_result", args)
    assert "concept_note: maxLength 400 (got len 690)" in detail
    assert "<root>: additionalProperties" in detail
    assert "SYNTHETIC" not in detail and "extra_key" not in detail
    assert "required" in schema_violation(LANDING, "final_result", {"css": "a", "body": "b"})
    assert "type string (got type int)" in schema_violation(
        LANDING, "final_result", {"css": 1, "body": "b", "concept_note": "c"})
    assert schema_violation(LANDING, "nope", {}) == "undeclared tool 'nope'"


async def test_publish_call_rejection_carries_the_schema_detail(monkeypatch):
    job_id = await _job()
    with pytest.raises(ClientToolConflict, match=r"outside the declared schema \[InvalidToolArguments\]: id: type integer \(got type str\)"):
        await publish_call(job_id, "c1", "lookup", {"id": "string"})


async def test_wrong_or_undeclared_tool_fails_closed_without_a_retry():
    from aibroker.agent.client_tools import ClientToolInvalidArguments
    job_id = await _job()
    with pytest.raises(ClientToolConflict, match=r"\[UnknownToolCall\]") as caught:
        await publish_call(job_id, "c1", "nope", {"id": 1})
    assert not isinstance(caught.value, ClientToolInvalidArguments)


async def test_a_tool_other_than_the_forced_one_fails_closed_without_a_retry():
    from aibroker.agent.client_tools import ClientToolInvalidArguments
    job_id = await _job()
    other = {"type": "function", "function": {"name": "other", "parameters": {"type": "object"}}}
    async with get_session() as s:
        job = await s.get(DeepJobRow, job_id)
        job.request = {**job.request, "client_job": {
            "tools": [*TOOLS, other],
            "tool_choice": {"type": "function", "function": {"name": "lookup"}}}}
    with pytest.raises(ClientToolConflict, match=r"\[UnexpectedToolCall\]") as caught:
        await publish_call(job_id, "c1", "other", {})
    assert not isinstance(caught.value, ClientToolInvalidArguments)


async def test_publish_call_rejection_logs_label_and_rule_without_values(caplog):
    import logging
    job_id = await _job()
    with caplog.at_level(logging.WARNING, logger="aibroker.agent.client_tools"), \
            pytest.raises(ClientToolConflict):
        await publish_call(job_id, "c1", "lookup", {"id": "SYNTHETIC-SECRET-VALUE"})
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "label=InvalidToolArguments" in text and "id: type integer" in text
    assert "SYNTHETIC" not in text


def test_schema_violation_never_shows_a_model_chosen_key():
    from aibroker.agent.client_tools import schema_violation
    tools = [{"type": "function", "function": {"name": "t", "parameters": {
        "type": "object", "properties": {"m": {"type": "object",
                                               "additionalProperties": {"type": "integer"}}},
        "additionalProperties": {"type": "integer"},
        "patternProperties": {"^LEAK": {"type": "integer"}}}}}]
    args = {"LEAKED-KEY-sk-abc123": "x", "LEAK2": "y", "m": {"MODELKEY": "v"}}
    detail = schema_violation(tools, "t", args)
    assert "LEAK" not in detail and "MODELKEY" not in detail and "sk-" not in detail
    assert "*: type integer (got type str)" in detail and "m/*: type integer" in detail


def test_schema_violation_stops_after_three_errors_on_a_large_argument():
    import time

    from aibroker.agent.client_tools import schema_violation
    tools = [{"type": "function", "function": {"name": "t", "parameters": {
        "type": "object", "properties": {"a": {"type": "array", "items": {"type": "string"}}}}}}]
    started = time.monotonic()
    detail = schema_violation(tools, "t", {"a": list(range(30000))})
    assert time.monotonic() - started < 0.5
    assert detail.count("type string") == 3 and detail.startswith("a/0:")
    no_params = [{"type": "function", "function": {"name": "t"}}]
    assert schema_violation(no_params, "t", {}) == "tool has no parameters schema"


async def _terminal_job(terminal_tools: list[str]) -> int:
    job_id = await _job()
    async with get_session() as s:
        job = await s.get(DeepJobRow, job_id)
        job.request = {**job.request, "client_job": {**job.request["client_job"],
                                                     "terminal_tools": terminal_tools}}
    return job_id


async def test_terminal_is_refused_for_a_tool_not_declared_terminal():
    plain = await _job()
    await publish_call(plain, "c1", "lookup", {"id": 3})
    with pytest.raises(ClientToolConflict, match="declared terminal output tool"):
        await submit_result(plain, 91, "c1", True, "ok", terminal=True)
    assert await take_result(plain, "c1") is None          # the refusal left the call waiting


async def test_terminal_result_for_a_declared_terminal_tool_is_idempotent():
    job_id = await _terminal_job(["lookup"])
    await publish_call(job_id, "t1", "lookup", {"id": 3})
    with pytest.raises(ClientToolConflict, match="call id"):
        await submit_result(job_id, 91, "other", True, "ack", terminal=True)
    assert await submit_result(job_id, 91, "t1", True, "ack", terminal=True) is True
    assert await submit_result(job_id, 91, "t1", True, "ack", terminal=True) is False
    with pytest.raises(ClientToolConflict, match="different"):
        await submit_result(job_id, 91, "t1", True, "ack")          # same body, flag dropped
    assert await take_result(job_id, "t1") == (True, "ack", True)
    assert await submit_result(job_id, 91, "t1", True, "ack", terminal=True) is False
    async with get_session() as s:
        history = (await s.get(DeepJobRow, job_id)).result_meta["client_tool_history"]
    assert history[-1]["call_id"] == "t1" and history[-1]["terminal"] is True


async def test_a_non_terminal_result_on_a_terminal_tool_still_works_as_before():
    job_id = await _terminal_job(["lookup"])
    await publish_call(job_id, "c1", "lookup", {"id": 3})
    assert await submit_result(job_id, 91, "c1", True, "ok") is True
    assert await take_result(job_id, "c1") == (True, "ok", False)
    async with get_session() as s:
        history = (await s.get(DeepJobRow, job_id)).result_meta["client_tool_history"]
    assert "terminal" not in history[-1]


async def test_tool_results_endpoint_passes_terminal_and_refuses_it_on_a_plain_tool(monkeypatch):
    monkeypatch.setattr(proxy, "project_allowed", lambda _id: True)
    monkeypatch.setattr(proxy, "policy_violation", lambda *_: None)
    ctx = SimpleNamespace(project=SimpleNamespace(id=91), has_scope=lambda _: True)
    job_id = await _terminal_job(["lookup"])
    await publish_call(job_id, "t1", "lookup", {"id": 3})
    body = proxy.ClientToolResultIn(call_id="t1", success=True, content="ack", terminal=True)
    assert await proxy.jobs_tool_result(job_id, body, ctx=ctx) == {"accepted": True}
    assert await take_result(job_id, "t1") == (True, "ack", True)
    assert proxy.ClientToolResultIn(call_id="x", success=True, content="").terminal is False


def test_terminal_tools_must_name_declared_tools_of_a_subscription_job():
    from pydantic import ValidationError
    tool = {"type": "function", "function": {"name": "final_result", "description": "d",
                                             "parameters": {"type": "object"}}}
    base = {"messages": [{"role": "user", "content": "hi"}], "tools": [tool],
            "tool_choice": "required"}
    ok = proxy.ChatRequest.model_validate(
        {**base, "model": "codex-sub/gpt-6.1-sol", "terminal_tools": ["final_result"]})
    assert ok.terminal_tools == ["final_result"]
    for bad in ({"model": "codex-sub/gpt-6.1-sol", "terminal_tools": ["other"]},
                {"model": "codex-sub/gpt-6.1-sol", "terminal_tools": ["final_result"] * 2},
                {"model": "gemini/gemini-3.5-flash-lite", "terminal_tools": ["final_result"]}):
        with pytest.raises(ValidationError, match="terminal_tools"):
            proxy.ChatRequest.model_validate({**base, **bad})
    with pytest.raises(ValidationError, match="terminal_tools"):
        proxy.ChatRequest.model_validate({"model": "codex-sub/gpt-6.1-sol",
                                          "messages": base["messages"],
                                          "terminal_tools": ["final_result"]})


def test_terminal_tools_join_the_payload_hash_only_when_set():
    tool = {"type": "function", "function": {"name": "final_result", "description": "d",
                                             "parameters": {"type": "object"}}}
    base = {"model": "codex-sub/gpt-6.1-sol", "messages": [{"role": "user", "content": "hi"}],
            "tools": [tool], "tool_choice": "required"}
    plain = proxy._client_request(proxy.ChatRequest.model_validate(base))
    marked = proxy._client_request(proxy.ChatRequest.model_validate(
        {**base, "terminal_tools": ["final_result"]}))
    assert "terminal_tools" not in plain and marked["terminal_tools"] == ["final_result"]
