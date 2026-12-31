"""Synthetic HTTP -> subscription job -> fake CLI -> long poll, with a dedicated key."""
from __future__ import annotations

import tomllib
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from aibroker.agent import events as ev
from aibroker.agent import project_access, registry
from aibroker.agent.adapter import AgentRunSpec
from aibroker.agent.codex_cli import (
    NO_SHELL_FEATURES,
    PUBLIC_DISABLED,
    PUBLIC_TEXT_CWD,
    CodexCLI,
    build_codex_argv,
)
from aibroker.agent.executor import ExecConfig, execute_run
from aibroker.agent.fake import FakeAgentCLI
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import DeepJobRow, ProjectRow
from aibroker.main import app
from aibroker.routes import proxy
from aibroker.routes.dashboard_agent_access import agent_form_values
from aibroker.routes.dashboard_scopes import _validate_scope_list
from tests.test_routes_proxy import _make_project

SUBMIT = "/v1/jobs?capability=chat:fast"
BODY = {"workflow": "stepan.public", "model": "codex-sub/gpt-6.1-sol", "no_shell": True,
        "key_tier": "subscription", "strict_provider": True,
        "messages": [{"role": "system", "content": "Answer in text."},
                     {"role": "user", "content": "Test prompt."}]}


@pytest.mark.parametrize("probe_rc", [0, 1])
async def test_public_start_keeps_read_only_profile_outside_denied_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probe_rc: int,
) -> None:
    seen: list[tuple[list[str], dict[str, str], str]] = []

    async def probe(argv: list[str], env: dict[str, str], cwd: str) -> tuple[int, str]:
        seen.append((argv, env, cwd))
        return probe_rc, "probe failed" if probe_rc else ""

    def config(argv: list[str]) -> dict[str, Any]:
        return tomllib.loads("\n".join(argv[i + 1] for i, arg in enumerate(argv) if arg == "-c"))

    monkeypatch.setattr("aibroker.agent.codex_cli.executor_private_dirs", lambda: ["/private"])
    workspace = str(tmp_path / "runs" / "run-1")
    Path(workspace).mkdir(parents=True)
    run = AgentRunSpec(run_id=1, capability="agent:codex", prompt="Synthetic text",
                       workspace=workspace, account_id="owner", model="gpt-6.1-sol",
                       no_shell=True, stepan_public=True)
    cli = CodexCLI(env={"CODEX_HOME": "/synthetic-auth"}, sandbox_probe=probe)
    argv = cli.build_argv(run)
    assert argv[argv.index("--cd") + 1] == PUBLIC_TEXT_CWD
    assert "--ephemeral" in argv
    assert {f"--disable={name}" for name in (*PUBLIC_DISABLED, *NO_SHELL_FEATURES)} <= set(argv)
    problem = await cli.preflight_async(run)
    assert problem == (("sandbox_unavailable", "probe failed") if probe_rc else None)
    assert len(seen) == 1
    probe_argv, env, cwd = seen[0]
    assert cwd == PUBLIC_TEXT_CWD
    assert env["HOME"] == str(Path(workspace) / ".agent-home")
    assert env["TMP"] == str(Path(workspace) / ".agent-home" / "tmp")
    profile = config(argv)["permissions"]
    assert config(probe_argv)["permissions"] == profile
    assert profile["broker"]["extends"] == ":read-only"
    assert "network" not in profile["broker"]
    assert profile["broker"]["filesystem"] == {
        "/synthetic-auth": "deny", "/proc": "deny", "/private": "deny",
        str(Path(workspace).parent): "deny", workspace: "read"}
    assert config(argv)["sandbox_mode"] == "read-only"
    assert "--cd" not in cli.build_argv(replace(run, stepan_public=False))
    dockerfile = (Path(__file__).resolve().parents[1] / "infra/agent-worker/Dockerfile").read_text()
    command = f"RUN mkdir {PUBLIC_TEXT_CWD} && chmod 0555 {PUBLIC_TEXT_CWD}"
    assert command in dockerfile
    before, after = dockerfile.split(command)
    assert "USER root" in before and "USER app" not in before
    assert "USER app" in after


@pytest.fixture
async def public(monkeypatch):
    key, pid = await _make_project(["stepan.public"])
    async with get_session() as db:
        project = await db.get(ProjectRow, pid)
        project.name = "stepan-public"
        project.daily_cost_cap_usd = 0
        project.agent_enabled = True
        project.agent_models = ["gpt-6.1-sol"]
        project.agent_accounts = ["owner"]
    access = project_access.AgentAccess(True, ("gpt-6.1-sol",), ("owner",))
    monkeypatch.setattr(project_access, "_snapshot", {pid: access})
    monkeypatch.setattr(get_settings(), "AGENT_SUBSCRIPTION_MODELS", "default")
    monkeypatch.setattr(get_settings(), "AGENT_SUBSCRIPTION_VERIFIED_MODELS", '{"codex-sub":["gpt-6.1-sol"]}')
    monkeypatch.setattr(get_settings(), "AGENT_SUBSCRIPTION_CODEX_ENABLED", True)
    monkeypatch.setattr(proxy, "wake_worker", AsyncMock())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                           headers={"X-Project-Key": key}) as client:
        yield client, pid


async def _submit(client):
    response = await client.post(SUBMIT, json=BODY)
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    assert isinstance(job_id, int) and job_id > 0
    async with get_session() as db:
        job = await db.get(DeepJobRow, job_id)
        job.status = "running"
    return job_id


async def test_public_text_roundtrip(public, tmp_path, monkeypatch):
    client, _ = public
    assert agent_form_values("on", ["gpt-6.1-sol"], ["owner"]) == (True, ["gpt-6.1-sol"], ["owner"])
    job_id = await _submit(client)
    path = f"/v1/jobs/{job_id}"
    pending = await client.get(path)
    assert pending.status_code == 200
    assert pending.json()["status"] == "pending"
    fake = FakeAgentCLI([ev.RunCompleted(final_text="Answer")])
    monkeypatch.setitem(registry._FACTORIES, "agent:codex", lambda: fake)
    cfg = ExecConfig(workspace_root=str(tmp_path), env={}, codex_paid_continuation_verified_off=True)
    assert await execute_run(job_id, cfg) == "completed"
    run = fake.started
    assert run.stepan_public and run.no_shell and not run.session_id and not run.executor_project
    assert not run.allowed_tools and not run.attachments and not run.client_tools
    argv = build_codex_argv(replace(run, workspace="/work/run"), codex_home="/auth")
    assert {"--ephemeral", "--ignore-rules", "--ignore-user-config", 'web_search="disabled"',
            'sandbox_mode="read-only"', "mcp_servers={}", "--disable=memories", "--disable=multi_agent",
            "--disable=image_generation", *(f"--disable={f}" for f in NO_SHELL_FEATURES)} <= set(argv)
    assert "network={enabled=true}" not in str(argv)
    with pytest.raises(ValueError):
        build_codex_argv(replace(run, no_shell=False), codex_home="/auth")
    reply = (await client.get(path + "?wait=55")).json()
    assert {k: v for k, v in reply.items() if v is not None} == {
        "status": "done", "job_id": job_id, "text": "Answer", "billing_type": "subscription",
        "provider": "codex-sub", "model": BODY["model"]}
    async with get_session() as db:
        job = await db.get(DeepJobRow, job_id)
        assert "prompt" not in job.request
        job.result_meta = {**job.result_meta, "cost_usd": 1}
    assert (await client.get(path)).json()["status"] == "error"


async def test_public_denies_direct_agent_and_other_operations(public):
    client, _ = public
    agent = {"capability": "agent:codex", "prompt": "test", "task_id": "test", "account_id": "owner",
             "model": "gpt-6.1-sol"}
    assert (await client.post("/v1/agent/runs", json=agent)).status_code == 403
    for path in ("/v1/models", "/v1/agent/runs/1", "/v1/jobs/1?include=files"):
        assert (await client.get(path)).status_code == 403
    for path in ("/v1/jobs", "/v1/jobs?queue=nightly", SUBMIT + "&queue=test",
                 SUBMIT + "&capability=chat:fast", "/v1/jobs?capability=chat:smart"):
        assert (await client.post(path, json=BODY)).status_code == 403
    for patch in ({"no_shell": False}, {"strict_provider": 1}, {"tools": []}, {"tool_choice": "auto"},
                  {"model": "other"}, {"workflow": "other"}, {"key_tier": "paid"}, {"session_id": "x"},
                  {"messages": BODY["messages"][1:]}, {"messages": [*BODY["messages"], BODY["messages"][0]]},
                  {"messages": [BODY["messages"][0], {"role": "user", "content": "x", "tool_calls": []}]}):
        assert (await client.post(SUBMIT, json={**BODY, **patch})).status_code == 403
    proxy.wake_worker.assert_not_awaited()


@pytest.mark.parametrize("field,value", [
    ("agent_enabled", False), ("agent_models", ["*"]), ("agent_accounts", ["other"]),
    ("daily_cost_cap_usd", 1), ("name", "other"), ("allowed_scopes", ["llm:agent", "stepan.public"]),
])
async def test_configuration_fails_closed(public, field, value):
    client, pid = public
    async with get_session() as db:
        setattr(await db.get(ProjectRow, pid), field, value)
    assert (await client.post(SUBMIT, json=BODY)).status_code == 401


async def test_modified_handoff_cannot_run_or_poll(public, monkeypatch, tmp_path):
    client, _ = public
    job_id = await _submit(client)
    async with get_session() as db:
        job = await db.get(DeepJobRow, job_id)
        job.request = {**job.request, "client_job": {**job.request["client_job"], "no_shell": False}}
    assert (await client.get(f"/v1/jobs/{job_id}")).status_code == 404
    fake = FakeAgentCLI([])
    monkeypatch.setitem(registry._FACTORIES, "agent:codex", lambda: fake)
    cfg = ExecConfig(workspace_root=str(tmp_path), env={}, codex_paid_continuation_verified_off=True)
    assert await execute_run(job_id, cfg) == "failed"
    assert fake.started is None


async def test_unexpected_tool_event_fails_without_returning_output(public, monkeypatch, tmp_path):
    client, _ = public
    job_id = await _submit(client)
    fake = FakeAgentCLI([ev.ToolCall(call_id="fake", name="shell", input={}),
                         ev.RunCompleted(final_text="forbidden")])
    monkeypatch.setitem(registry._FACTORIES, "agent:codex", lambda: fake)
    cfg = ExecConfig(workspace_root=str(tmp_path), env={}, codex_paid_continuation_verified_off=True)
    assert await execute_run(job_id, cfg) == "failed"
    reply = (await client.get(f"/v1/jobs/{job_id}")).json()
    assert reply["status"] == "error" and not reply.get("text") and not reply.get("error")


async def test_normal_chat_project_does_not_gain_subscription_access(public):
    client, _ = public
    key, _ = await _make_project(["llm:chat"])
    denied = await client.post(SUBMIT, json=BODY, headers={"X-Project-Key": key})
    assert denied.status_code == 403 and "llm:agent" in denied.text
    proxy.wake_worker.assert_not_awaited()


def test_scope_is_project_only_and_exclusive():
    assert _validate_scope_list(["stepan.public"], project=True) == ["stepan.public"]
    assert _validate_scope_list(["stepan.public", "llm:chat"], project=True) is None
    assert _validate_scope_list(["stepan.public"]) is None
