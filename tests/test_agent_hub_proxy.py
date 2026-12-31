"""The Vera hub inside an executor run: the CLI gets a loopback server, the hub token stays in the worker."""
from __future__ import annotations

import json
import sys
import tomllib
from pathlib import Path

import httpx
import pytest
import yaml

from aibroker.agent import codex_cli, hub_proxy, real_cli
from aibroker.agent.adapter import AgentRunSpec
from aibroker.agent.codex_cli import build_codex_argv
from aibroker.agent.hub_proxy import KEY_ENV, open_hub
from aibroker.agent.real_cli import SubprocessCLI, build_claude_argv
from aibroker.config import get_settings

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "vhub_real-token"
TOOLS = [{"name": "vera__room__task_get", "description": "", "inputSchema": {"type": "object"}}]


@pytest.fixture
def hub_settings(monkeypatch, tmp_path):
    (tmp_path / "second-claude.token").write_text(TOKEN + "\n", encoding="ascii")
    s = get_settings()
    monkeypatch.setattr(s, "HUB_MCP_URL", "https://hub.test/hub/mcp")
    monkeypatch.setattr(s, "AGENT_HUB_NAME", "second-claude")        # any name: nothing lists executors in code
    monkeypatch.setattr(s, "AGENT_HUB_TOKEN_DIR", tmp_path.as_posix())
    return s


def _hub(seen: list[httpx.Request], answer=None) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = json.loads(request.content)
        if body["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"instructions": "RULES"}})
        if body["method"] == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"tools": TOOLS}})
        if answer is not None:
            return answer(body)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {
            "content": [{"type": "text", "text": body["params"]["name"]}], "structuredContent": {"ok": True}}})
    return httpx.MockTransport(handle)


async def _post(hub, method: str, params: dict | None = None, key: str | None = None) -> httpx.Response:
    async with httpx.AsyncClient() as client:
        return await client.post(hub.url, json={"jsonrpc": "2.0", "id": 7, "method": method, "params": params or {}},
                                 headers={"Authorization": f"Bearer {key or hub.env[KEY_ENV]}"})


def _spec(**kw) -> AgentRunSpec:
    return AgentRunSpec(**{"run_id": 1, "capability": "agent:claude", "prompt": "p", "workspace": "/w/run-1",
                           "account_id": "a", "executor_project": True, **kw})


async def test_calls_go_to_the_hub_under_the_executors_token(hub_settings):
    seen: list[httpx.Request] = []
    async with open_hub(True, _hub(seen)) as hub:
        assert TOKEN not in json.dumps([hub.env, hub.url])
        assert (await _post(hub, "initialize")).json()["result"]["instructions"] == "RULES"
        assert (await _post(hub, "tools/list")).json()["result"]["tools"] == TOOLS
        result = (await _post(hub, "tools/call", {"name": "vera__room__task_get", "arguments": {"a": 1}})).json()["result"]
        assert result["structuredContent"] == {"ok": True}
        assert (await _post(hub, "tools/list", key="wrong")).status_code == 401
    assert [str(r.url) for r in seen] == ["https://hub.test/hub/mcp"] * 3
    assert {r.headers["authorization"] for r in seen} == {f"Bearer {TOKEN}"}
    assert json.loads(seen[2].content)["params"] == {"name": "vera__room__task_get", "arguments": {"a": 1}}


@pytest.mark.parametrize(("answer", "text"), [
    (lambda _: httpx.Response(200, json={"id": 1, "error": {"code": -32602, "message": "unknown tool"}}), "unknown tool"),
    (lambda _: httpx.Response(502), "HTTP 502"), (lambda _: httpx.Response(200, text="<html>"), "did not answer")])
async def test_a_failed_call_is_an_answer_and_not_the_end_of_the_run(hub_settings, answer, text):
    async with open_hub(True, _hub([], answer)) as hub:
        result = (await _post(hub, "tools/call", {"name": "x"})).json()["result"]
    assert result["isError"] is True and text in result["content"][0]["text"]


@pytest.mark.parametrize("change", [{"HUB_MCP_URL": ""}, {"AGENT_HUB_NAME": ""}, {"AGENT_HUB_NAME": "nobody"},
                                    {"AGENT_HUB_NAME": "../second-claude"}])
async def test_without_the_address_or_the_token_the_run_goes_on(hub_settings, monkeypatch, change):
    for name, value in change.items():
        monkeypatch.setattr(hub_settings, name, value)
    seen: list[httpx.Request] = []
    async with open_hub(True, _hub(seen)) as hub:
        assert hub is None and not seen


async def test_a_silent_hub_or_an_ordinary_run_gets_none(hub_settings):
    def down(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    async with open_hub(True, httpx.MockTransport(down)) as hub:
        assert hub is None
    async with open_hub(True, httpx.MockTransport(lambda _: httpx.Response(401))) as hub:
        assert hub is None
    seen: list[httpx.Request] = []
    async with open_hub(False, _hub(seen)) as hub:
        assert hub is None and not seen


async def test_both_clis_are_pointed_at_the_same_server_without_any_key(hub_settings):
    async with open_hub(True, _hub([])) as hub:
        claude = build_claude_argv(_spec(allowed_tools=["Read(**)"]), hub=hub)
        codex = build_codex_argv(_spec(capability="agent:codex"), codex_home="/home/app/codex-state", hub=hub)
        url, key = hub.url, hub.env[KEY_ENV]
    assert not any(secret in arg for secret in (TOKEN, key) for arg in (*claude, *codex))
    [config] = [a.removeprefix("--mcp-config=") for a in claude if a.startswith("--mcp-config=")]
    assert json.loads(config)["mcpServers"] == {"vera": {
        "type": "http", "url": url, "headers": {"Authorization": f"Bearer ${{{KEY_ENV}}}"}}}
    assert "--allowedTools=Read(**),mcp__vera" in claude and "--tools=Read" in claude and "--strict-mcp-config" in claude
    values = tomllib.loads("\n".join(codex[i + 1] for i, a in enumerate(codex) if a == "-c"))
    assert values["mcp_servers"]["vera"] == {"url": url, "bearer_token_env_var": KEY_ENV,
                                             "default_tools_approval_mode": "approve", "tool_timeout_sec": 630}
    assert "apps" not in values and "--disable=apps" in codex          # never the Office as DOT beside it


async def test_without_the_office_in_the_hub_codex_keeps_its_own_way(hub_settings, monkeypatch):
    monkeypatch.setitem(TOOLS[0], "name", "vera__server__status")
    async with open_hub(True, _hub([])) as hub:
        codex = build_codex_argv(_spec(capability="agent:codex"), codex_home="/home/app/codex-state", hub=hub)
    assert "--disable=apps" not in codex and any(a.startswith("apps={") for a in codex)


async def test_the_process_gets_the_key_of_its_run_and_not_the_token(hub_settings, monkeypatch, tmp_path):
    monkeypatch.setattr(real_cli, "open_hub", lambda wanted: open_hub(wanted, _hub([])))
    printed: list[str] = []

    class Parser:
        def feed(self, line):
            printed.append(line)
            return []

        def finish(self, rc, stderr):
            return real_cli.ev.RunFailed(error_class="cli_error", message=f"{rc} {stderr}")

    class CLI(SubprocessCLI):
        def make_env(self, source):
            return real_cli.cli_env()

        def build_argv(self, run):
            return [sys.executable, "-c", "import os, json; print(json.dumps(dict(os.environ)))"]

        def new_parser(self, run):
            return Parser()

    monkeypatch.setenv("SYSTEMROOT", "C:\\Windows")
    async for _ in CLI("x").start(_spec(workspace=tmp_path.as_posix())):
        pass
    env = json.loads("".join(printed))
    assert env[KEY_ENV] and TOKEN not in "".join(printed)


def test_no_command_of_codex_reads_the_token_folder(hub_settings, tmp_path, monkeypatch):
    monkeypatch.setattr(codex_cli, "_ABS_PATH", codex_cli._WORKSPACE_PATH)     # a drive on a dev box
    assert tmp_path.as_posix() in codex_cli.executor_private_dirs()


def test_each_worker_gets_only_its_own_token():
    services = yaml.safe_load((ROOT / "docker-compose.hub.yml").read_text(encoding="utf-8"))["services"]
    assert set(services) == {"agent-worker-codex", "agent-worker-claude2"}
    for service in services.values():
        name = service["environment"]["AGENT_HUB_NAME"]
        folder = type(get_settings()).model_fields["AGENT_HUB_TOKEN_DIR"].default
        assert service["volumes"] == [f"/etc/vera-hub-agents/{name}.token:{folder}/{name}.token:ro"]
    assert hub_proxy._NAME.fullmatch("claude-3")
