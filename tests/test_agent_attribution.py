"""Agent attribution cannot grant access, change a route or expose a prompt."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from aibroker import auth
from aibroker.main import app
from aibroker.services import agent_attribution as attr


@pytest.fixture
def log(monkeypatch):
    logger = Mock()
    monkeypatch.setattr(attr, "structlog", SimpleNamespace(get_logger=lambda: logger))
    return logger.info


@pytest.mark.parametrize(("labels", "headers", "state"), [
    ({"agent": "office.pm", "prompt_version": "0"}, {}, "present"),
    ({}, {"x-agent-id": "agent.live", "x-prompt-version": "123"}, "present"),
    ({"agent": "office"}, {"x-prompt-version": "0"}, "conflict"),
    ({"agent": "a bad agent", "prompt_version": "123"}, {}, "invalid"),
    ({"agent": "office", "prompt_version": "unknown"}, {}, "invalid"),
    ({}, {}, "missing"),
])
async def test_submit_uses_distinct_metadata(log, labels, headers, state):
    req = SimpleNamespace(method="POST", url=SimpleNamespace(path="/v1/jobs"),
                          headers=headers, query_params={"queue": "distinct.queue"},
                          json=AsyncMock(return_value={"workflow": "flow", "labels": labels}))
    await attr.observe_submit(SimpleNamespace(id=2, name="vera"), req)
    info = log.call_args.kwargs
    assert info["state"] == state
    assert info["queue_tag"] and info["workflow_tag"] != info["queue_tag"]
    assert "distinct.queue" not in str(info) and "office.pm" not in str(info)


@pytest.mark.parametrize(("name", "method", "path"), [
    ("sim", "POST", "/v1/jobs"), ("veranda", "POST", "/v1/jobs"),
    ("vera", "POST", "/v1/jobs/wait"), ("vera", "GET", "/v1/jobs/1"),
    ("vera", "POST", "/v1/jobs/1/cancel"), ("other", "POST", "/v1/embed"),
])
async def test_out_of_scope_no_body_reads(log, name, method, path):
    req = SimpleNamespace(method=method, url=SimpleNamespace(path=path), json=AsyncMock())
    await attr.observe_submit(SimpleNamespace(id=2, name=name), req)
    log.assert_not_called()
    req.json.assert_not_called()


def test_authenticated_form_fields_are_private_and_leave_audio_unchanged(monkeypatch, log):
    project = SimpleNamespace(id=7, name="sniffer-bot", allowed_scopes=["llm:audio"])
    monkeypatch.setattr(auth, "project_by_key", AsyncMock(return_value=project))
    monkeypatch.setattr("aibroker.routes.proxy.admit_request", AsyncMock())
    attempt = AsyncMock(return_value=None)
    monkeypatch.setattr("aibroker.routes.proxy.run_transcribe", attempt)
    client = TestClient(app)
    form = {"context": "private context", "task": "private task", "prompt": "p"*20000}
    files = {"file": ("test.ogg", b"audio-only", "audio/ogg")}
    url = "/v1/transcribe?workflow=voice"
    assert client.post(url, data=form, files=files).status_code == 401
    log.assert_not_called()
    headers = {"X-Project-Key": "fixture", "X-Agent-Id": "sniffer.asr", "X-Prompt-Version": "1"}
    assert client.post(url, data=form, files=files, headers=headers).status_code == 503
    assert attempt.await_args.kwargs["audio"] == b"audio-only"
    assert set(form).isdisjoint(attempt.await_args.kwargs)
    assert log.call_args.kwargs["state"] == "present"
    assert all(log.call_args.kwargs["has_"+key] for key in form)
    assert "private" not in str(log.call_args) and "fixture" not in str(log.call_args)
    log.side_effect = RuntimeError("log unavailable")
    assert client.post(url, files=files, headers=headers).status_code == 503


def test_live_metadata_is_optional(log):
    project = SimpleNamespace(id=2, name="vera")
    attr.observe_live(project, {}, "voice")
    assert log.call_args.kwargs["state"] == "missing"
    log.side_effect = RuntimeError("log unavailable")
    attr.observe_live(project, {}, None)


def test_embed_metadata_is_private_and_never_vectorized(monkeypatch, log):
    project = SimpleNamespace(id=2, name="vera", allowed_scopes=["llm:embed"])
    monkeypatch.setattr(auth, "project_by_key", AsyncMock(return_value=project))
    monkeypatch.setattr("aibroker.routes.proxy.admit_request", AsyncMock())
    attempt = AsyncMock(return_value=None)
    monkeypatch.setattr("aibroker.routes.proxy.run_embed", attempt)
    meta = {"agent": "vera.embed", "prompt_version": "0", "context": "private context", "task": "private task"}
    body = {"input": ["original"], "metadata": meta}
    headers = {"X-Project-Key": "fixture", "X-Agent-Id": "vera.embed", "X-Prompt-Version": "0"}
    assert TestClient(app).post("/v1/embed", json=body, headers=headers).status_code == 503
    assert attempt.await_args.kwargs["inputs"] == ["original"]
    assert "private" not in str(attempt.await_args)
    info = log.call_args.kwargs
    assert info["state"] == "present" and info["has_context"] and info["has_task"]
    assert "private" not in str(info)
