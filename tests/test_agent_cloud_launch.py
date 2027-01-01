"""POST /v1/agent/cloud-launches with a stand-in codex: no real Codex Cloud session is ever started."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert

from aibroker.agent import codex_cloud, rpc
from aibroker.agent.constants import AGENT_SCOPE
from aibroker.agent.lock import session_lock
from aibroker.auth import generate_project_key, hash_project_key
from aibroker.config import Settings, get_settings
from aibroker.db import get_session
from aibroker.db.models import ProjectRow
from aibroker.main import app
from aibroker.routes import agent as agent_routes

posix = pytest.mark.skipif(os.name != "posix", reason="process groups and Unix sockets require Linux")
ENV_ID = "env_secret_0123456789"
THREAD = "0199f3a1-1111-7222-8333-444455556666"
STARTED = f"print(json.dumps({{'type': 'thread.started', 'thread_id': '{THREAD}'}}), flush=True)\n"
URL = "/v1/agent/cloud-launches"
_PID = [19700]


@pytest.fixture
def codex(monkeypatch, tmp_path):
    """codex(body) writes the stand-in; every start adds its argv, prompt and environment to `calls`."""
    home, log_file, binary = tmp_path / "codex-state", tmp_path / "calls.jsonl", tmp_path / "codex"
    home.mkdir()
    (home / "auth.json").write_text(json.dumps(
        {"auth_mode": "chatgpt", "last_refresh": datetime.now(UTC).isoformat()}))
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-reach-the-cli")
    monkeypatch.setattr(codex_cloud, "BINARY", str(binary))
    monkeypatch.setattr(get_settings(), "AGENT_CODEX_CLOUD_ENV_ID", ENV_ID)
    monkeypatch.setattr(get_settings(), "AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF", True)
    codex_cloud._LAST_START.clear()

    def write(body: str) -> None:
        binary.write_text(
            f"#!{sys.executable}\nimport json, os, sys, time\n"
            f"call = {{'argv': sys.argv[1:], 'prompt': sys.stdin.read(), 'env': dict(os.environ), 'pid': os.getpid()}}\n"
            f"open({str(log_file)!r}, 'a').write(json.dumps(call) + '\\n')\n{body}")
        binary.chmod(0o755)

    def calls() -> list[dict]:
        return [json.loads(line) for line in log_file.read_text().splitlines()] if log_file.exists() else []

    yield SimpleNamespace(write=write, calls=calls, home=home)
    codex_cloud._LAST_START.clear()


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@posix
async def test_the_thread_id_comes_back_while_the_session_goes_on(codex, caplog):
    codex.write(STARTED + "time.sleep(60)\n")
    with caplog.at_level(logging.DEBUG):
        assert await codex_cloud.launch_card("card-42") == (200, {"thread_id": THREAD})
        [call] = codex.calls()
        assert _alive(call["pid"]) and "card-42" in codex_cloud._CLIENTS
        await codex_cloud.stop_launches()
    assert not _alive(call["pid"]) and not codex_cloud._CLIENTS
    assert call["argv"] == ["exec", "--cloud", "--env", ENV_ID, "--skip-git-repo-check", "--json"]
    assert call["prompt"].endswith("Текст запуска: card-42") and "cloud-task-prompt.md" in call["prompt"]
    assert "OPENAI_API_KEY" not in call["env"] and call["env"]["CODEX_HOME"] == str(codex.home)
    assert call["env"]["HOME"] != str(codex.home) and not Path(call["env"]["HOME"]).exists()
    assert ENV_ID not in caplog.text


@posix
@pytest.mark.parametrize(("body", "code", "error"), [
    (f"sys.exit('no access to {ENV_ID}')\n", 502, "codex_cloud_failed"),
    ("print('not json', flush=True)\n", 502, "codex_cloud_failed"),
    (f"sys.exit('{codex_cloud.ACTIVE_TURN}')\n", 409, "codex_cloud_busy"),
    (f"print(json.dumps({{'type': 'error', 'message': '{codex_cloud.ACTIVE_TURN}'}}))\nsys.exit(1)\n",
     409, "codex_cloud_busy"),
])
async def test_a_refusal_of_codex_is_an_error_without_its_text(codex, caplog, body, code, error):
    codex.write(body)
    with caplog.at_level(logging.DEBUG):
        got, reply = await codex_cloud.launch_card("card-42")
    assert got == code and str(reply["error"]).startswith(error)
    assert ENV_ID not in str(reply) + caplog.text


@posix
async def test_no_answer_ends_the_client_and_keeps_the_card_launched(codex, monkeypatch):
    monkeypatch.setattr(codex_cloud, "LAUNCH_WAIT_S", 1.5)
    codex.write("time.sleep(60)\n")
    assert (await codex_cloud.launch_card("card-42"))[0] == 504
    assert not _alive(codex.calls()[0]["pid"])
    assert await codex_cloud.launch_card("card-42") == (409, {"error": "card_already_launched"})
    assert len(codex.calls()) == 1


@posix
async def test_the_same_card_starts_again_only_after_the_window(codex, monkeypatch):
    codex.write(STARTED)
    assert (await codex_cloud.launch_card("card-42"))[0] == 200
    assert (await codex_cloud.launch_card("card-42"))[0] == 409
    assert (await codex_cloud.launch_card("card-43"))[0] == 200
    await asyncio.gather(*codex_cloud._CLIENTS.values())
    monkeypatch.setattr(codex_cloud, "REPEAT_S", 0.0)
    assert (await codex_cloud.launch_card("card-42"))[0] == 200
    assert len(codex.calls()) == 3
    await codex_cloud.stop_launches()


async def test_it_is_off_by_default_and_refuses_an_unsafe_setting(codex, monkeypatch):
    assert Settings.model_fields["AGENT_CODEX_CLOUD_ENV_ID"].default == ""
    codex.write(STARTED)
    settings = get_settings()
    for env_id in ("", "  ", "--yolo", "two words"):
        monkeypatch.setattr(settings, "AGENT_CODEX_CLOUD_ENV_ID", env_id)
        code, reply = await codex_cloud.launch_card("card-42")
        assert code == 503 and str(reply["error"]).startswith("codex_cloud_off")
    monkeypatch.setattr(settings, "AGENT_CODEX_CLOUD_ENV_ID", ENV_ID)
    assert (await codex_cloud.launch_card("--env=x"))[0] == 422
    (codex.home / "auth.json").write_text(json.dumps({"auth_mode": "apikey"}))
    assert "billing_mode_refused" in str(await codex_cloud.launch_card("card-42"))
    monkeypatch.setattr(settings, "AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF", False)
    assert "billing_mode_refused" in str(await codex_cloud.launch_card("card-42"))
    assert codex.calls() == [] and not codex_cloud._LAST_START


@posix
async def test_a_due_login_refresh_is_not_shared_with_a_run(codex):
    (codex.home / "auth.json").write_text(json.dumps({"auth_mode": "chatgpt"}))      # no timestamp = due
    codex.write(STARTED)
    async with session_lock("__codex_auth__", "refresh", 7) as held:
        assert held is not None
        assert (await codex_cloud.launch_card("card-42"))[0] == 503
    assert codex.calls() == []
    assert (await codex_cloud.launch_card("card-42"))[0] == 200
    await codex_cloud.stop_launches()


@posix
async def test_the_launch_crosses_the_worker_socket(codex, monkeypatch, tmp_path):
    codex.write(STARTED)
    directory = tmp_path / "rpc"
    directory.mkdir(mode=0o700)
    for capability in ("agent:codex", "agent:claude"):
        monkeypatch.setitem(rpc.RPC_SOCKETS, capability, directory / "worker.sock")
    assert (await rpc.request_cloud_launch("card-42"))[0] == 503        # no worker
    server = await rpc.start_worker_rpc("agent:claude", asyncio.Event())
    try:
        assert (await rpc.request_cloud_launch("card-42"))[0] == 503    # not the Codex worker
    finally:
        await rpc.stop_worker_rpc(server, "agent:claude")
    server = await rpc.start_worker_rpc("agent:codex", asyncio.Event())
    try:
        assert await rpc.request_cloud_launch("c" * 128) == (200, {"thread_id": THREAD})
        assert (await rpc.request_cloud_launch("c" * 128))[0] == 409
        assert (await rpc.request_cloud_launch("проверка"))[0] == 200
    finally:
        await codex_cloud.stop_launches()
        await rpc.stop_worker_rpc(server, "agent:codex")


@posix
async def test_a_lost_worker_answer_is_unknown_not_refused(monkeypatch, tmp_path):
    async def hang_up(_reader, writer):
        writer.close()

    socket = tmp_path / "w.sock"
    monkeypatch.setitem(rpc.RPC_SOCKETS, "agent:codex", socket)
    server = await asyncio.start_unix_server(hang_up, path=str(socket))
    try:
        assert (await rpc.request_cloud_launch("card-42"))[0] == 504
    finally:
        server.close()


async def _project(monkeypatch, scopes: list[str], *, bound: bool = True) -> dict[str, str]:
    _PID[0] += 1
    pid, plain = _PID[0], generate_project_key()
    async with get_session() as db:
        await db.execute(insert(ProjectRow).values(
            id=pid, name=f"cl_{pid}", project_key_hash=hash_project_key(plain),
            project_key_prefix=plain[:12], allowed_scopes=scopes, is_active=True, notes=""))
    monkeypatch.setattr(get_settings(), "AGENT_EXECUTOR_REPOS", json.dumps(
        {"muai": {"url": "git@github.com:o/muai.git", "credential": "muai", "project_ids": [pid if bound else 7]}}))
    return {"X-Project-Key": plain}


async def test_the_route_admits_only_the_executor_project(monkeypatch):
    asked: list[str] = []
    answer = [(200, {"thread_id": THREAD})]

    async def ask(card_id):
        asked.append(card_id)
        return answer[0]

    monkeypatch.setattr(agent_routes, "request_cloud_launch", ask)
    monkeypatch.setattr(agent_routes, "project_allowed", lambda _pid: True)
    monkeypatch.setattr(get_settings(), "AGENT_SUBSCRIPTION_CODEX_ENABLED", True)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        async def post(headers, card_id="card-42"):
            return await c.post(URL, json={"card_id": card_id}, headers=headers)

        assert (await post({})).status_code == 401
        assert (await post(await _project(monkeypatch, ["llm:chat"]))).status_code == 403
        assert (await post(await _project(monkeypatch, [AGENT_SCOPE], bound=False))).status_code == 403
        headers = await _project(monkeypatch, [AGENT_SCOPE])
        assert (await post(headers, "two words")).status_code == 422
        assert asked == []
        done = await post(headers)
        assert (done.status_code, done.json()) == (200, {"thread_id": THREAD})
        for code in (409, 502, 503, 504):
            answer[0] = (code, {"error": "why"})
            refused = await post(headers)
            assert (refused.status_code, refused.json()["detail"]) == (code, "why")
        monkeypatch.setattr(get_settings(), "AGENT_SUBSCRIPTION_CODEX_ENABLED", False)
        assert (await post(headers)).status_code == 503
    assert asked == ["card-42"] * 5
