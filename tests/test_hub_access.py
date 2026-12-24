"""The key of Vera's MCP hub: the owner console's reads and writes for all projects, never a key.

Synthetic projects and credentials only; no provider is called."""
import base64
import hashlib
import json
import logging
import secrets
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError

from aibroker.config import get_settings
from aibroker.crypto import encrypt
from aibroker.db import get_session
from aibroker.db.models import ApiKeyRow, AuditLogRow, DeepJobRow, ProjectRow, UsageLogRow
from aibroker.db.queue_models import RouteQueueRow, RouteQueueVersionRow
from aibroker.main import app
from aibroker.routes import management, management_jobs
from aibroker.services import job_media

BASE = "/management"
SECRET = "provider-secret-SYNTHETIC-0123456789"
PREFIX = "aib_prj_SYNTH"
CHAT = {"messages": [{"role": "user", "content": "synthetic"}]}


@pytest.fixture
async def hub(writable_audit_log, monkeypatch):
    settings = get_settings()
    keys = {}
    for role in ("CONSOLE", "HUB"):
        keys[role] = secrets.token_hex(32)
        monkeypatch.setattr(settings, role + "_MANAGEMENT_KEY_SHA256",
                            hashlib.sha256(keys[role].encode()).hexdigest())
        monkeypatch.setattr(settings, role + "_MANAGEMENT_SCOPES", ",".join(sorted(management._SCOPES)))
    now = datetime.now(UTC).replace(tzinfo=None)
    async with get_session() as db:
        for i, name, active in ((2, "vera", True), (3, "second", True), (4, "stopped", False)):
            db.add(ProjectRow(id=i, name=name, project_key_hash="fake-" + name, project_key_prefix=PREFIX,
                              is_active=active, total_request_cap=9,
                              allowed_scopes=["llm:chat", "llm:video", "llm:image"]))
        db.add(ApiKeyRow(id=1, provider="groq", label="main", token_encrypted=encrypt(SECRET),
                         scopes=["llm:chat"], tier="free"))
        await db.flush()
        db.add(RouteQueueRow(name="agent.other", kind="agent", active_version=1, owner_project_id=3))
        await db.flush()
        db.add(RouteQueueVersionRow(name="agent.other", version=1, status="active", capability="chat:fast",
                                    steps=[{"provider": "groq", "timeout_ms": 3000}], deadline_ms=15000))
        for i, pid, cost in ((1, 2, 0.25), (2, 3, 19.0)):
            db.add(UsageLogRow(id=i, project_id=pid, provider="groq", capability="chat:fast", status="ok",
                               created_at=now, cost_usd=cost))
        if db.get_bind().dialect.name == "postgresql":   # rows above have fixed ids: sequences start past them
            for table in ("projects", "api_keys"):
                await db.execute(text(f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), 100)"))
    headers = {"X-Console-Key": keys["HUB"], "X-Vera-Hub-Agent": "claude-duet"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test",
                                 headers=headers) as client:
        client.console = {"X-Console-Key": keys["CONSOLE"]}
        yield client


async def journal():
    async with get_session() as db:
        return [(r.actor, r.action, r.target) for r in await db.scalars(
            select(AuditLogRow).order_by(AuditLogRow.id))]


async def jobs_count():
    async with get_session() as db:
        return await db.scalar(select(func.count()).select_from(DeepJobRow))


async def add_job(job_id, capability, text, meta=None, project_id=2):
    async with get_session() as db:
        db.add(DeepJobRow(id=job_id, project_id=project_id, capability=capability, status="done", request={},
                          result_text=text, result_meta=meta or {},
                          completed_at=datetime.now(UTC).replace(tzinfo=None)))


async def test_reads_every_project_like_the_console(hub):
    for path in ("usage", "queues", "queues/agent.other", "queues/agent.other/stats", "health", "projects",
                 "providers", "models"):
        mine, owner = await hub.get(f"{BASE}/{path}"), await hub.get(f"{BASE}/{path}", headers=hub.console)
        assert mine.status_code == 200 and mine.json() == owner.json(), path
        assert mine.headers["cache-control"] == "no-store"
    usage = (await hub.get(BASE + "/usage")).json()
    assert {p["project"] for p in usage["by_project"]} == {"vera", "second"}


async def test_writes_are_journaled_with_the_calling_agent(hub):
    version = (await hub.get(BASE + "/projects")).json()[1]["version"]
    limit = {"version": version, "daily_cost_cap_usd": 1}
    assert (await hub.patch(BASE + "/projects/3/limits", json=limit)).status_code == 200
    draft = {"steps": [{"provider": "groq", "timeout_ms": 3000}]}
    saved = await hub.post(BASE + "/queues/agent.other/versions", json=draft)
    assert saved.status_code == 200 and saved.json()["versions"][-1]["created_by"] == "hub:claude-duet"
    key = BASE + "/providers/keys/1"
    assert (await hub.patch(key, json={"is_active": False})).status_code == 200
    # no agent name, or one that is not a name: still the hub, never the owner
    for agent in ("", "x y"):
        assert (await hub.patch(key, json={"label": "k" + str(len(agent))},
                                headers={"X-Vera-Hub-Agent": agent})).status_code == 200
    # the console cannot be taken for an agent
    assert (await hub.patch(key, json={"label": "owner"},
                            headers={**hub.console, "X-Vera-Hub-Agent": "dot"})).status_code == 200
    assert [row[:2] for row in await journal()] == [
        ("hub:claude-duet", "project.edit"), ("hub:claude-duet", "queue.draft"),
        ("hub:claude-duet", "key.disable"), ("hub", "key.edit"), ("hub", "key.edit"),
        ("vera-console", "key.edit")]


async def test_no_answer_or_log_carries_a_credential(hub, caplog):
    caplog.set_level(logging.INFO)
    created = await hub.post(BASE + "/projects", json={"name": "third", "daily_cost_cap_usd": 0})
    assert created.status_code == 201 and "project_key" not in created.json()
    assert created.json()["project_key_prefix"] is None
    added = await hub.post(BASE + "/providers/keys", json={"provider": "groq", "label": "n", "token": SECRET + "x"})
    assert added.status_code == 201
    bad = await hub.post(BASE + "/providers/keys", json={"provider": 5, "label": "n", "token": SECRET})
    assert bad.status_code == 422
    texts = [created.text, added.text, bad.text]
    for path in ("projects", "projects/2", "providers", "models", "settings", "audit", "requests", "subscriptions"):
        reply = await hub.get(f"{BASE}/{path}")
        assert reply.status_code == 200, path
        texts.append(reply.text)
    raw = hub.headers["X-Console-Key"]
    for shown in (*texts, caplog.text):
        assert SECRET not in shown and "aib_prj_" not in shown and raw not in shown
    # the console still receives both
    owner = await hub.post(BASE + "/projects", json={"name": "fourth", "daily_cost_cap_usd": 0}, headers=hub.console)
    assert owner.json()["project_key"].startswith("aib_prj_") and owner.json()["project_key_prefix"]


async def test_a_project_key_is_not_rotated_by_the_hub(hub):
    assert (await hub.post(BASE + "/projects/2/rotate-token")).status_code == 403
    async with get_session() as db:
        assert (await db.get(ProjectRow, 2)).project_key_hash == "fake-vera"


async def test_access_needs_the_key_and_the_scope(hub, monkeypatch):
    settings = get_settings()
    paths = (("GET", "/usage"), ("PATCH", "/projects/2/limits"), ("POST", "/projects/2/jobs"),
             ("POST", "/projects/2/video-jobs"), ("GET", "/projects/2/jobs/1"))
    raw = hub.headers.pop("X-Console-Key")
    for headers in ({}, {"X-Console-Key": secrets.token_hex(32)}, {"X-Project-Key": raw}):
        for method, path in paths:
            assert (await hub.request(method, BASE + path, headers=headers, json=CHAT)).status_code == 401
    hub.headers["X-Console-Key"] = raw
    monkeypatch.setattr(settings, "HUB_MANAGEMENT_SCOPES", "usage:read,queues:read")
    assert (await hub.get(BASE + "/usage")).status_code == 200
    for method, path in paths[1:]:
        assert (await hub.request(method, BASE + path, json=CHAT)).status_code == 403
    for scopes in ("", "usage:read,admin"):
        monkeypatch.setattr(settings, "HUB_MANAGEMENT_SCOPES", scopes)
        assert (await hub.get(BASE + "/usage")).status_code == 503
        assert (await hub.get(BASE + "/usage", headers=hub.console)).status_code == 200
    # one credential for both clients is refused: the journal could not tell who acted
    monkeypatch.setattr(settings, "HUB_MANAGEMENT_SCOPES", "usage:read")
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_KEY_SHA256", settings.HUB_MANAGEMENT_KEY_SHA256)
    assert (await hub.get(BASE + "/usage")).status_code == 403
    assert await jobs_count() == 0 and await journal() == []


async def test_a_run_is_the_projects_own_job_and_a_repeat_is_not_a_second_one(hub):
    url = BASE + "/projects/3/jobs"
    assert (await hub.post(url, json=CHAT)).status_code == 422        # no Idempotency-Key
    assert await journal() == []
    key = {"Idempotency-Key": "run-1"}
    first = await hub.post(url, json=CHAT, headers=key)
    assert first.status_code == 202, first.text
    again = await hub.post(url, json=CHAT, headers=key)
    assert again.json()["job_id"] == first.json()["job_id"] and again.json()["replayed"] is True
    other = {"messages": [{"role": "user", "content": "other"}]}
    assert (await hub.post(url, json=other, headers=key)).status_code == 409
    async with get_session() as db:
        row = (await db.scalars(select(DeepJobRow))).one()
        assert row.project_id == 3 and row.id == first.json()["job_id"]
        assert (await db.get(ProjectRow, 3)).total_requests_used == 1
    events = await journal()
    assert ("hub:claude-duet", "job.submit", "project:3") in events
    assert ("hub:claude-duet", "job.accepted", f"project:3 job:{row.id}") in events
    assert (await hub.get(f"{url}/{row.id}")).json()["status"] == "pending"
    assert (await hub.get(f"{BASE}/projects/2/jobs/{row.id}")).status_code == 404
    assert (await hub.post(f"{url}/{row.id}/cancel")).json()["state"] == "cancelled"


async def test_the_projects_own_limits_and_scopes_apply_to_a_run(hub):
    async with get_session() as db:
        (await db.get(ProjectRow, 3)).total_request_cap = 0
        (await db.get(ProjectRow, 2)).allowed_scopes = ["llm:embed"]
    for project, status in ((3, 429), (2, 403), (4, 409), (99, 404)):
        got = await hub.post(f"{BASE}/projects/{project}/jobs", json=CHAT, headers={"Idempotency-Key": "k"})
        assert got.status_code == status, got.text
    assert await jobs_count() == 0


async def test_video_and_image_runs_are_queued(hub):
    for kind, cap in (("video-jobs", "video"), ("image-jobs", "image")):
        got = await hub.post(f"{BASE}/projects/2/{kind}", json={"prompt": "a synthetic sea"},
                             headers={"Idempotency-Key": "media-" + cap})
        assert got.status_code == 202, got.text
        async with get_session() as db:
            assert (await db.get(DeepJobRow, got.json()["job_id"])).capability == cap


async def test_nothing_starts_without_a_journal_record(hub, monkeypatch):
    async def broken(*_args, **_kwargs):
        raise SQLAlchemyError("private")

    monkeypatch.setattr(management_jobs, "_journal", broken)
    got = await hub.post(BASE + "/projects/2/jobs", json=CHAT, headers={"Idempotency-Key": "k"})
    assert got.status_code == 503 and "private" not in got.text
    assert await jobs_count() == 0


async def test_an_accepted_run_is_reported_even_if_its_second_record_fails(hub, monkeypatch):
    real = management_jobs._journal

    async def second_fails(action, target, **metadata):
        if action == "job.accepted":
            raise SQLAlchemyError("private")
        await real(action, target, **metadata)

    monkeypatch.setattr(management_jobs, "_journal", second_fails)
    got = await hub.post(BASE + "/projects/2/jobs", json=CHAT, headers={"Idempotency-Key": "k"})
    assert got.status_code == 202 and got.json()["job_id"]


async def test_media_comes_as_a_signed_expiring_link(hub, monkeypatch):
    clip = b"synthetic clip"
    await add_job(50, "video", base64.b64encode(clip).decode(), {"mime_type": "video/mp4"})
    await add_job(51, "video", "not base64!")
    await add_job(52, "chat:fast", "private text")
    result = (await hub.get(BASE + "/projects/2/jobs/50")).json()
    assert "video_base64" not in result and result["status"] == "done"
    link = urlsplit(result["result_url"])
    query = {k: v[0] for k, v in parse_qs(link.query).items()}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test") as anyone:
        got = await anyone.get(link.path, params=query)
        assert got.content == clip and got.headers["content-type"] == "video/mp4"
        assert (await anyone.get(link.path, params={**query, "signature": "0" * 64})).status_code == 404
        assert (await anyone.get("/media/jobs/51", params=query)).status_code == 404
        for job_id in (51, 52):                 # a valid link to no media
            other = urlsplit(job_media.media_url(job_id))
            assert (await anyone.get(f"{other.path}?{other.query}")).status_code == 404
        monkeypatch.setattr(job_media.time, "time", lambda: int(query["expires"]) + 1)
        assert (await anyone.get(link.path, params=query)).status_code == 404


async def test_a_large_file_of_a_job_is_named_but_not_inlined(hub):
    files = [{"path": "a.txt", "content_b64": "QUJD"}, {"path": "b.bin", "content_b64": "A" * 100_004}]
    await add_job(60, "chat:fast", "done", {"files": files})
    got = (await hub.get(BASE + "/projects/2/jobs/60")).json()
    assert got["text"] == "done"
    assert got["files"][0]["content_b64"] == "QUJD"
    assert got["files"][1] == {"path": "b.bin", "content_b64": None, "content_omitted": True}
    assert len(json.dumps(got)) < 10_000
