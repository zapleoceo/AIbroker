"""Scoped video route. Provider calls are stubbed, including every API reserve test."""
from __future__ import annotations

import base64
import io
import json
import shutil
import subprocess
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, Response
from PIL import Image

from aibroker.agent import codex_app_server, db_role, executor, policy, project_access
from aibroker.agent.events import ModelObserved, RunCompleted, RunFailed, RunTimedOut
from aibroker.agent.runs import append_event
from aibroker.auth import ProjectCtx
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AgentRunRow, DeepJobRow, ProjectRow
from aibroker.providers.subscriptions import (
    VIDEO_MODEL,
    VIDEO_PROJECT,
    VIDEO_QUEUE,
    VIDEO_RESERVE,
    subscription_model,
)
from aibroker.routes import proxy
from aibroker.routing.queues import QueueStep, QueueVersion, problems
from aibroker.services import (
    job_queue,
    llm_service,
    queue_admin,
    route_queues,
    subscription_chain,
    subscription_primary,
    video_frames,
)

PIN = VIDEO_MODEL.split("/", 1)[1]
STEPS = (QueueStep("codex-sub", VIDEO_MODEL, timeout_ms=60000),
         QueueStep("gemini", VIDEO_RESERVE, "free", 30000))
QUEUE = QueueVersion(VIDEO_QUEUE, 1, "vision", STEPS, 90000,
                     owner_project_id=VIDEO_PROJECT, data_policy="no_personal")
CLIP = b"\x00\x00\x00\x20ftypisom" + bytes(64)


def _messages(raw=CLIP):
    url = "data:video/mp4;base64," + base64.b64encode(raw).decode()
    return [{"role": "user", "content": [{"type": "text", "text": "Describe changes."},
                                         {"type": "video_url", "video_url": {"url": url}}]}]


def _decoder(args, folder):
    assert (folder / "clip").read_bytes() == CLIP
    if args[0] == "ffprobe":
        assert "-count_frames" in args
        return b'{"format":{"duration":"2.5"},"streams":[{"codec_type":"video","width":320,"height":180,"nb_read_frames":"25"},{"codec_type":"audio","sample_rate":"16000"}]}'
    assert "-frames:v" in args and "-an" in args and "mov" in args
    assert "eq(n,24)" in args[args.index("-vf")+1]
    for i, ms in enumerate((0, 700, 1300, 1900, 2400)):
        Image.new("RGB", (32, 20), (i*50, 0, 0)).save(folder / f"{ms:09d}.png")
    return b""


@pytest.fixture
async def context(monkeypatch, writable_audit_log):
    s = get_settings()
    for key in ("AGENT_SUBSCRIPTION_CODEX_ENABLED", "AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF",
                "ROUTE_QUEUES_ENABLED"):
        monkeypatch.setattr(s, key, True)
    monkeypatch.setattr(s, "AGENT_ALLOWED_PROJECT_IDS", str(VIDEO_PROJECT))
    monkeypatch.setattr(s, "AGENT_PROJECT_POLICY", json.dumps(
        {str(VIDEO_PROJECT): {"models": ["other-model"], "accounts": ["owner"]}}))
    monkeypatch.setattr(project_access, "_snapshot", {})
    monkeypatch.setattr(subscription_primary, "wake_worker", AsyncMock())
    monkeypatch.setattr(video_frames, "_run", _decoder)
    p = ProjectRow(id=VIDEO_PROJECT, name="sample", project_key_hash="test", project_key_prefix="pk",
                   allowed_scopes=["llm:vision", "llm:agent"])
    async with get_session() as db:
        db.add(p)
    body = queue_admin.SaveIn(capability="vision", data_policy="no_personal", deadline_ms=90000,
                              expected_current=None, op="a"*32,
                              steps=[queue_admin.StepIn(**vars(step)) for step in STEPS])
    await queue_admin.save(VIDEO_QUEUE, body)
    yield ProjectCtx(project=p, actor="test")
    route_queues.clear_cache()


def test_video_is_not_a_general_pin():
    assert not problems(QUEUE)
    assert subscription_model(VIDEO_MODEL, queue=VIDEO_QUEUE).capabilities == {"vision"}
    assert subscription_model(VIDEO_MODEL) is None
    for v in (replace(QUEUE, name="other"), replace(QUEUE, capability="chat:fast"),
              replace(QUEUE, owner_project_id=None), replace(QUEUE, data_policy="personal_ok"),
              replace(QUEUE, steps=(STEPS[0], replace(STEPS[1], tier="paid"))),
              replace(QUEUE, steps=(replace(STEPS[0], follow_latest=True), STEPS[1]))):
        assert problems(v)


async def test_scope_and_admission(context, monkeypatch):
    assert await route_queues.resolve(VIDEO_QUEUE) == QUEUE
    assert (await proxy.queue_readiness(VIDEO_QUEUE, True, context)).ready
    assert policy.policy_violation(VIDEO_PROJECT, PIN, "owner", "agent:codex") == "model_not_allowed"
    assert policy.policy_violation(VIDEO_PROJECT, PIN, "wrong", "agent:codex", queue=VIDEO_QUEUE)
    assert policy.policy_violation(VIDEO_PROJECT, "other-model", "owner", "agent:codex", queue=VIDEO_QUEUE)
    with pytest.raises(HTTPException) as e:
        await _submit(context, key_tier="paid")
    assert e.value.status_code == 400
    with pytest.raises(HTTPException):
        await _submit(context, model=VIDEO_MODEL)
    monkeypatch.setattr(get_settings(), "AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF", False)
    assert not (await proxy.queue_readiness(VIDEO_QUEUE, True, context)).ready
    with pytest.raises(HTTPException) as e:
        await _submit(context)
    assert e.value.status_code == 403
    monkeypatch.setattr(get_settings(), "AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF", True)
    context.project.id = 42
    assert not (await proxy.queue_readiness(VIDEO_QUEUE, True, context)).ready
    with pytest.raises(HTTPException) as e:
        await _submit(context)
    assert e.value.status_code == 403
    context.project.id = VIDEO_PROJECT
    context.project.allowed_scopes = ["llm:vision"]
    with pytest.raises(HTTPException) as e:
        await _submit(context)
    assert e.value.status_code == 403


async def _submit(ctx, **kwargs):
    return await proxy.jobs_submit(proxy.ChatRequest(messages=_messages(), **kwargs),
                                   Response(), ctx=ctx, queue=VIDEO_QUEUE,
                                   idempotency_key="test-video", x_trace_id=None)


async def _read(ident, claim=False):
    async with get_session() as db:
        row = await db.get(DeepJobRow, ident)
        if claim:
            assert row.status == "pending"
            row.status, row.started_at = "running", datetime.now(UTC).replace(tzinfo=None)
    return row


async def _hand_off(context):
    ident = (await _submit(context, key_tier="free")).job_id
    await job_queue._execute(await _read(ident, claim=True))
    job = await _read(ident)
    assert job.capability == "agent:codex" and job.status == "pending"
    client = job.request["client_job"]
    assert client["confirm_video_model"] and client["no_shell"] and not client["tools"]
    assert job.request["model"] == PIN and client["model"] == VIDEO_MODEL
    assert "base64," not in job.request["prompt"] and "video/mp4" not in json.dumps(job.request)
    assert "Audio: present" in job.request["prompt"]
    assert len(job.request["attachments"]) == 5
    for i, att in enumerate(job.request["attachments"]):
        stamp = f"at {(0, 0.7, 1.3, 1.9, 2.4)[i]:.3f} s"
        assert stamp in job.request["prompt"]
        content = client["fallback_request"]["messages"][0]["content"]
        assert stamp in content[2+2*i]["text"]
        assert content[3+2*i]["image_url"]["url"].endswith(att["data_b64"])
    async with get_session() as db:
        run = await db.get(AgentRunRow, ident)
    assert await executor._request_access_problem(run, job.request) is None
    assert await executor._request_access_problem(run, {**job.request, "allowed_tools": ["shell"]})
    return job


async def test_order_and_receipt(context):
    job = await _hand_off(context)
    await append_event(job.id, ModelObserved(model=PIN, kind="thread_config",
                                             source="codex.app_server.thread_start"))
    await append_event(job.id, RunCompleted(final_text="five frames"))
    done = await _read(job.id)
    assert done.status == "done" and done.result_meta["model_observed_best"] == PIN
    assert done.result_meta["route"]["chosen"]["model"] == VIDEO_MODEL
    assert "fallback_request" not in done.request["client_job"]
    assert (await _submit(context, key_tier="free")).status_code == 200
    for scopes in (["llm:agent"], ["llm:vision"]):
        context.project.allowed_scopes = scopes
        with pytest.raises(HTTPException) as err:
            await proxy.jobs_poll(job.id, Response(), wait=0, ctx=context)
        assert err.value.status_code == 403


async def test_worker_accepts_scopes_hidden_by_its_database_role(context, monkeypatch):
    job = await _hand_off(context)

    async def problem(scopes, **changes):
        async with get_session() as db:
            (await db.get(ProjectRow, VIDEO_PROJECT)).allowed_scopes = scopes     # None: a JSON null
        async with get_session() as db:
            run = await db.get(AgentRunRow, job.id)
        for name, value in changes.items():
            setattr(run, name, value)
        return await executor._request_access_problem(run, job.request)

    revoked = ("video_not_allowed", "video scopes revoked")
    assert await problem(None) == revoked                       # not the worker role
    monkeypatch.setattr(db_role, "database_role_problem", AsyncMock(return_value=None))
    assert await problem(None) is None
    for scopes in ([], ["llm:agent"], ["llm:vision"]):
        assert await problem(scopes) == revoked
    assert await problem(None, model="other-model") == ("model_not_allowed", "video policy refused")
    assert await problem(None, account_id="claude-2") == ("account_not_allowed", "video policy refused")
    monkeypatch.setattr(get_settings(), "AGENT_ALLOWED_PROJECT_IDS", "")
    assert await problem(None) == ("video_not_allowed", "invalid video handoff")


async def test_masked_scopes_never_open_the_api_side(context):
    assert subscription_chain.video_problem(context.project) is None
    context.project.allowed_scopes = None
    assert subscription_chain.video_problem(context.project) == "video_project_not_allowed"


@pytest.mark.parametrize("event", [RunFailed(error_class="quota_exhausted"),
                                   RunFailed(error_class="model_unavailable"),
                                   RunFailed(error_class="service_unavailable"),
                                   RunTimedOut(limit="wall")])
async def test_only_free_gemini_receives_identical_input(context, monkeypatch, event):
    job = await _hand_off(context)
    await append_event(job.id, event)
    row = await _read(job.id, claim=True)
    assert row.capability == "vision"
    backup = AsyncMock(return_value=llm_service.ChatOutcome(
        text="ok", provider="gemini", model=VIDEO_RESERVE, tokens_in=5, tokens_out=1,
        cost_usd=0, latency_ms=1, key_label="test", request_id=1, key_tier="free"))
    monkeypatch.setattr(job_queue, "run_chat", backup)
    await job_queue._execute(row)
    backup.assert_awaited_once()
    args = backup.await_args.kwargs
    assert args["key_tier"] == "free" and not args["paid_only"]
    assert args["queue"] == QUEUE
    assert args["messages"] == job.request["client_job"]["fallback_request"]["messages"]
    steps = await llm_service._queue_steps(QUEUE, tools=None, media=set(), response_format=None,
                                           est_tokens=100, paid_only=False, free_only=True, trace=[])
    assert [(s.model, s.tier) for s in steps] == [(VIDEO_RESERVE, "free")]
    assert (await _read(job.id)).result_meta["route"]["chosen"]["provider"] == "gemini"


@pytest.mark.parametrize("error", ["auth_failed", "model_not_allowed", "billing_mode_refused",
                                   "client_tool_protocol", "model_mismatch", "unknown"])
async def test_denied_never_becomes_api(context, error):
    job = await _hand_off(context)
    await append_event(job.id, RunFailed(error_class=error))
    assert (await _read(job.id)).status == "error"
    assert not subscription_primary.video_fallback("failed", "quota_exhausted: HTTP 403")


@pytest.mark.parametrize("reason,allowed", [("quota_exhausted", True), ("disabled", False),
                                           ("account state unavailable: error", False)])
async def test_blocked_before_worker(context, monkeypatch, reason, allowed):
    ident = (await _submit(context)).job_id
    monkeypatch.setattr(subscription_chain, "account_block", AsyncMock(return_value=reason))
    walk = AsyncMock(return_value=None)
    monkeypatch.setattr(job_queue, "run_chat", walk)
    await job_queue._execute(await _read(ident, claim=True))
    assert walk.await_count == int(allowed)
    assert (await _read(ident)).status == "error"


def test_video_upstream_errors():
    failure = codex_app_server._turn_failure
    unavailable = {"codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 503}}}
    assert failure(unavailable, True).error_class == "service_unavailable"
    assert failure(unavailable, False) is None
    assert failure(dict(unavailable, message="invalid authorization"), True).error_class == "auth_failed"
    assert failure({"message": "401 quota exhausted"}, True).error_class == "auth_failed"
    assert failure({"message": "another error"}, True) is None


def test_invalid_media_and_bounds(monkeypatch):
    video = _messages()[0]["content"][1]
    for content in ("text", [], [video,video], [{"type":"image_url"}], [video, {"type":"file"}],
                    [{"type":"video_url","video_url":"https://example.invalid/video"}]):
        with pytest.raises(ValueError):
            video_frames.video_messages([{"role":"user", "content":content}])
    with pytest.raises(ValueError):
        video_frames.video_messages([])
    monkeypatch.setattr(video_frames, "_run", lambda *_: b'{"format":{"duration":"9999"},"streams":[{"codec_type":"video"}]}')
    with pytest.raises(ValueError):
        video_frames.video_messages(_messages())
    with pytest.raises(ValueError):
        video_frames.video_messages(_messages(b"broken"))


@pytest.mark.skipif(not all(shutil.which(p) for p in ("ffmpeg","ffprobe","prlimit")), reason="Linux media tools")
def test_local_decode_keeps_a_change_in_the_last_ten_percent():
    # Only the final two of 25 frames are red.
    raw = subprocess.check_output(["ffmpeg","-v","error","-f","lavfi","-i","color=blue:s=96x64:r=10:d=2.5",
                                   "-vf","drawbox=w=iw:h=ih:color=red:t=fill:enable='gte(n,23)'",
                                   "-c:v","libx264","-threads","1","-bf","0","-movflags","frag_keyframe+empty_moov",
                                   "-f","mp4","pipe:1"])
    blocks = video_frames.video_messages(_messages(raw))[0]["content"]
    assert "Audio: absent" in blocks[1]["text"]
    assert len(blocks) == 12
    for i, seconds in enumerate((0, 0.7, 1.3, 1.9, 2.4)):
        assert f"at {seconds:.3f} s" in blocks[2+2*i]["text"]
        url = blocks[3+2*i]["image_url"]["url"]
        pixel = Image.open(io.BytesIO(base64.b64decode(url.split(",")[1]))).getpixel((5,5))
        if i == 4:
            assert pixel[0] > 230 and pixel[2] < 15
        else:
            assert pixel[2] > 230 and pixel[0] < 15
