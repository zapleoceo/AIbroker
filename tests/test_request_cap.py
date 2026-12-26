"""The lifetime request cap, the $0 daily cap, and their admin UI.

Runs on SQLite (the PK is an INTEGER variant there) except the atomic-counter
race, which needs Postgres row locking.
"""
from __future__ import annotations

import asyncio
import os
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from aibroker.agent.constants import AGENT_SCOPE
from aibroker.auth import generate_project_key, hash_project_key
from aibroker.auth_session import COOKIE_NAME, issue_session_cookie
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import ApiKeyRow, DeepJobRow, ProjectRow
from aibroker.main import app
from aibroker.routes import proxy
from aibroker.routing import CostGuardError, reserve_cost
from aibroker.services import deep_jobs
from aibroker.services.deep_jobs import submit_job_ex
from aibroker.services.request_cap import RequestCapExhausted, admit_request
from tests import dash_seed as ds

client = TestClient(app, headers=ds.same_origin())
_DB = os.environ.get("DATABASE_URL", "")
ON_POSTGRES = "postgres" in _DB or "asyncpg" in _DB


async def _project(name: str = "p", **kw) -> tuple[str, int]:
    plain = generate_project_key()
    async with get_session() as s:
        row = ProjectRow(name=name, project_key_hash=hash_project_key(plain),
                         project_key_prefix=plain[:12],
                         allowed_scopes=kw.pop("scopes", ["llm:embed"]), **kw)
        s.add(row)
        await s.flush()
        return plain, row.id


async def _row(pid: int) -> ProjectRow:
    async with get_session() as s:
        return await s.get(ProjectRow, pid)


def _owner() -> dict[str, str]:
    cookie, _ = issue_session_cookie(get_settings().OWNER_TELEGRAM_ID or 169510539)
    return {COOKIE_NAME: cookie}


# ─── cap 0 = free providers only (NOT unlimited) ────────────────────────────


def _fake_key(tier: str) -> ApiKeyRow:
    return ApiKeyRow(id=999_999, provider="x", label="x", tier=tier,
                     token_encrypted="x", scopes=["llm:chat"], daily_cost_cap_usd=None)


async def test_zero_daily_cap_admits_free_and_blocks_paid():
    project = ProjectRow(id=5, name="z", project_key_hash="x", project_key_prefix="x",
                         allowed_scopes=["llm:chat"], daily_cost_cap_usd=0.0)
    await reserve_cost(api_key=_fake_key("free"), project=project, estimated_cost=0.0)
    with pytest.raises(CostGuardError) as e:
        await reserve_cost(api_key=_fake_key("paid"), project=project, estimated_cost=0.001)
    assert e.value.kind == "project" and e.value.limit == 0.0


# ─── request cap: admission + 429 shape ─────────────────────────────────────


async def test_uncapped_project_never_writes():
    _, pid = await _project("legacy")
    proj = await _row(pid)
    assert proj.total_request_cap is None and proj.total_requests_used == 0
    for _ in range(3):
        await admit_request(proj)
    assert (await _row(pid)).total_requests_used == 0     # NULL cap: counter untouched


async def test_cap_counts_then_refuses():
    _, pid = await _project("capped", total_request_cap=2)
    proj = await _row(pid)
    await admit_request(proj)
    await admit_request(proj)
    with pytest.raises(RequestCapExhausted) as e:
        await admit_request(proj)
    assert (e.value.limit, e.value.used) == (2, 2)
    assert (await _row(pid)).total_requests_used == 2     # the refused one is not counted


async def test_stale_project_object_sees_the_live_cap():
    _, pid = await _project("live", total_request_cap=1)
    stale = await _row(pid)
    async with get_session() as s:
        await s.execute(text("UPDATE projects SET total_request_cap = 3 WHERE id = :i"), {"i": pid})
    for _ in range(3):
        await admit_request(stale)
    with pytest.raises(RequestCapExhausted):
        await admit_request(stale)


async def test_cap_lifted_mid_flight_admits():
    _, pid = await _project("lifted", total_request_cap=1)
    stale = await _row(pid)
    async with get_session() as s:
        await s.execute(text("UPDATE projects SET total_request_cap = NULL WHERE id = :i"),
                        {"i": pid})
    await admit_request(stale)
    await admit_request(stale)                             # no raise


async def test_exhausted_cap_is_429_with_stable_json_on_every_billable_endpoint():
    plain, pid = await _project("full", total_request_cap=1,
                                scopes=["llm:chat", "llm:embed", "llm:decision",
                                        "llm:audio", "llm:deep"])
    async with get_session() as s:
        await s.execute(text("UPDATE projects SET total_requests_used = 1 WHERE id = :i"),
                        {"i": pid})
    h = {"X-Project-Key": plain}
    audio = {"file": ("a.ogg", b"OggS" + b"\0" * 64, "audio/ogg")}
    calls = [
        client.post("/v1/embed", headers=h, json={"input": ["x"]}),
        client.post("/v1/jobs?capability=chat:fast", headers=h,
                    json={"messages": [{"role": "user", "content": "hi"}]}),
        client.post("/v1/deep", headers=h,
                    json={"messages": [{"role": "user", "content": "hi"}]}),
        client.post("/v1/decisions", headers=h, json={
            "state": "s", "questions": {"q": {"type": "noul", "instructions": "ok?",
                                              "criteria": {"true": "yes", "false": "no"}}}}),
        client.post("/v1/transcribe", headers=h, files=audio),
        client.post("/v1/transcribe/jobs", headers=h, files=audio),
    ]
    for r in calls:
        assert r.status_code == 429, r.text
    for r in calls:
        j = r.json()
        assert j["error"] == "request_cap_exhausted"
        assert j["limit"] == 1 and j["used"] == 1 and "message" in j
        assert "detail" not in j


async def test_admitted_request_is_counted_once_per_client_request():
    plain, pid = await _project("once", total_request_cap=5)
    fake = AsyncMock(return_value=None)                    # provider pool empty -> 503
    with patch("aibroker.routes.proxy.run_embed", fake):
        r = client.post("/v1/embed", headers={"X-Project-Key": plain}, json={"input": ["x"]})
    assert r.status_code == 503
    assert (await _row(pid)).total_requests_used == 1


async def test_rejected_request_does_not_spend_the_allowance():
    plain, pid = await _project("noscope", total_request_cap=5, scopes=["llm:chat"])
    r = client.post("/v1/embed", headers={"X-Project-Key": plain}, json={"input": ["x"]})
    assert r.status_code == 403
    assert (await _row(pid)).total_requests_used == 0


@pytest.mark.skipif(not ON_POSTGRES, reason="needs Postgres row locking")
async def test_concurrent_admissions_never_overshoot_the_cap():
    _, pid = await _project("race", total_request_cap=7)
    proj = await _row(pid)

    async def one() -> bool:
        try:
            await admit_request(proj)
            return True
        except RequestCapExhausted:
            return False

    results = await asyncio.gather(*(one() for _ in range(40)))
    assert sum(results) == 7
    assert (await _row(pid)).total_requests_used == 7


# ─── queued submits: only accepted new work is charged ──────────────────────


_CHAT = {"messages": [{"role": "user", "content": "hi"}]}
_AUDIO = {"file": ("a.ogg", b"OggS" + b"\0" * 64, "audio/ogg")}
_QUEUED = [
    ("/v1/jobs?capability=chat:fast", "llm:chat", {"json": _CHAT}),
    ("/v1/deep", "llm:deep", {"json": _CHAT}),
    ("/v1/transcribe/jobs", "llm:audio", {"files": _AUDIO}),
    ("/v1/video/jobs", "llm:video", {"json": {"prompt": "a kite"}}),
    ("/v1/images/jobs", "llm:image", {"json": {"prompt": "a kite"}}),
]


async def _used(pid: int) -> int:
    return (await _row(pid)).total_requests_used


async def _jobs(pid: int) -> int:
    async with get_session() as s:
        return len((await s.execute(select(DeepJobRow.id).where(DeepJobRow.project_id == pid))).all())


@pytest.mark.parametrize("path,scope,kw", _QUEUED)
async def test_deduplicated_resubmit_is_free_even_on_a_spent_cap(path, scope, kw):
    plain, pid = await _project("dup", total_request_cap=1, scopes=[scope])
    h = {"X-Project-Key": plain}
    first = client.post(path, headers=h, **kw)
    assert first.status_code == 202, first.text
    again = client.post(path, headers=h, **kw)
    assert again.status_code == 202, again.text
    assert again.json()["job_id"] == first.json()["job_id"]
    assert await _used(pid) == 1 and await _jobs(pid) == 1


@pytest.mark.parametrize("path,scope,kw", _QUEUED)
async def test_new_work_over_the_cap_is_429_and_leaves_no_job(path, scope, kw):
    plain, pid = await _project("over", total_request_cap=1, total_requests_used=1, scopes=[scope])
    r = client.post(path, headers={"X-Project-Key": plain}, **kw)
    assert r.status_code == 429 and r.json()["error"] == "request_cap_exhausted", r.text
    assert await _used(pid) == 1 and await _jobs(pid) == 0


async def test_image_key_replay_and_conflict_are_free():
    plain, pid = await _project("img", total_request_cap=2, scopes=["llm:image"])
    h = {"X-Project-Key": plain, "Idempotency-Key": "img-1"}
    first = client.post("/v1/images/jobs", headers=h, json={"prompt": "a kite"})
    assert first.status_code == 202, first.text
    replay = client.post("/v1/images/jobs", headers=h, json={"prompt": "a kite"})
    assert replay.status_code == 200 and replay.headers["Idempotent-Replay"] == "true"
    conflict = client.post("/v1/images/jobs", headers=h, json={"prompt": "another"})
    assert conflict.status_code == 409, conflict.text
    assert await _used(pid) == 1 and await _jobs(pid) == 1


async def test_lost_idempotency_race_is_not_charged():
    _, pid = await _project("keyrace", total_request_cap=1, scopes=["llm:chat"])
    kwargs = {"project": await _row(pid), "capability": "chat:fast", "messages": _CHAT["messages"],
              "model": None, "max_tokens": 8, "temperature": 0.0, "response_format": None,
              "workflow": None, "idempotency_key": "k", "charge_request": True}
    winner = await submit_job_ex(**kwargs)
    real, calls = deep_jobs.replayed_job_id, []

    async def blind_first(*a):
        calls.append(1)
        return None if len(calls) == 1 else await real(*a)

    with patch.object(deep_jobs, "replayed_job_id", blind_first):
        lost = await submit_job_ex(**kwargs)     # INSERT collides before the charge
    assert lost == (winner.job_id, True)
    assert await _used(pid) == 1 and await _jobs(pid) == 1


def _subscription(monkeypatch) -> dict:
    settings = get_settings()
    monkeypatch.setattr(settings, "AGENT_SUBSCRIPTION_MODELS", "default")
    monkeypatch.setattr(settings, "AGENT_SUBSCRIPTION_VERIFIED_MODELS",
                        '{"claude-sub":["claude-sonnet-5-5"]}')
    monkeypatch.setattr(proxy, "project_allowed", lambda _id: True)
    monkeypatch.setattr(proxy, "policy_violation", lambda *_: None)
    monkeypatch.setattr(proxy.opencode_qa, "policy_violation", lambda *_: None)
    monkeypatch.setattr(proxy, "wake_worker", AsyncMock())
    return {"model": "claude-sub/claude-sonnet-5-5", **_CHAT}


async def test_subscription_submit_charges_only_the_run_it_creates(monkeypatch):
    body = _subscription(monkeypatch)
    plain, pid = await _project("sub", total_request_cap=1, scopes=["llm:chat", AGENT_SCOPE])
    path, h = "/v1/jobs?capability=chat:fast", {"X-Project-Key": plain}
    first = client.post(path, headers=h, json=body)
    assert first.status_code == 202, first.text
    again = client.post(path, headers=h, json=body)          # identical run still in flight
    assert again.json()["job_id"] == first.json()["job_id"], again.text
    over = client.post(path, headers=h, json={**body, "messages": [{"role": "user", "content": "b"}]})
    assert over.status_code == 429, over.text
    assert await _used(pid) == 1 and await _jobs(pid) == 1


async def test_refused_subscription_run_is_not_charged(monkeypatch):
    body = _subscription(monkeypatch)
    plain, pid = await _project("subno", total_request_cap=5, scopes=["llm:chat", AGENT_SCOPE])
    monkeypatch.setattr(proxy, "create_run", AsyncMock(side_effect=proxy.RunRejected("no")))
    r = client.post("/v1/jobs?capability=chat:fast", headers={"X-Project-Key": plain}, json=body)
    assert r.status_code == 400, r.text
    assert await _used(pid) == 0


async def test_subscription_key_race_loser_on_the_last_unit_gets_the_replay(monkeypatch):
    body = _subscription(monkeypatch)
    plain, pid = await _project("sublast", total_request_cap=1, scopes=["llm:chat", AGENT_SCOPE])
    path = "/v1/jobs?capability=chat:fast"
    h = {"X-Project-Key": plain, "Idempotency-Key": "s-1"}
    first = client.post(path, headers=h, json=body)
    assert first.status_code == 202, first.text
    # the loser's lookups ran before the winner committed: it only meets the spent cap
    from aibroker.agent import runs
    from aibroker.routes import jobs_control

    real, calls = jobs_control.replayed_job_id, []

    async def blind_first(*a):
        calls.append(1)
        return None if len(calls) == 1 else await real(*a)

    with patch.object(jobs_control, "replayed_job_id", blind_first), \
            patch.object(runs, "replayed_job_id", AsyncMock(return_value=None)):
        lost = client.post(path, headers=h, json=body)
    assert lost.status_code == 200 and lost.json()["job_id"] == first.json()["job_id"], lost.text
    assert await _used(pid) == 1 and await _jobs(pid) == 1


@pytest.mark.skipif(not ON_POSTGRES, reason="needs Postgres row locking")
async def test_concurrent_job_submits_never_overshoot_the_cap():
    _, pid = await _project("jobrace", total_request_cap=3, scopes=["llm:chat"])
    proj = await _row(pid)

    async def one(n: int) -> bool:
        try:
            await submit_job_ex(project=proj, capability="chat:fast",
                                messages=[{"role": "user", "content": str(n)}], model=None,
                                max_tokens=8, temperature=0.0, response_format=None,
                                workflow=None, charge_request=True)
            return True
        except RequestCapExhausted:
            return False

    results = await asyncio.gather(*(one(n) for n in range(12)))
    assert sum(results) == 3 and await _used(pid) == 3 and await _jobs(pid) == 3


# ─── admin UI ───────────────────────────────────────────────────────────────


async def test_dashboard_edit_sets_and_clears_request_cap():
    _, pid = await _project("ui", total_request_cap=100, daily_cost_cap_usd=0.0)
    base = {"name": "ui", "allowed_scopes": "llm:chat", "daily_cost_cap_usd": "0"}
    r = client.post(f"/dashboard/projects/{pid}/edit", cookies=_owner(), follow_redirects=False,
                    data={**base, "total_request_cap": "250", "req_cap_present": "1"})
    assert r.status_code == 303
    row = await _row(pid)
    assert row.total_request_cap == 250 and row.daily_cost_cap_usd == 0.0
    client.post(f"/dashboard/projects/{pid}/edit", cookies=_owner(), follow_redirects=False,
                data={**base, "total_request_cap": "", "req_cap_present": "1"})
    assert (await _row(pid)).total_request_cap is None     # blank = unlimited


async def test_dashboard_edit_without_field_keeps_the_cap():
    _, pid = await _project("keep", total_request_cap=100)
    client.post(f"/dashboard/projects/{pid}/edit", cookies=_owner(), follow_redirects=False,
                data={"name": "keep", "allowed_scopes": "llm:chat", "daily_cost_cap_usd": "0"})
    assert (await _row(pid)).total_request_cap == 100


@pytest.mark.parametrize("bad", ["-1", "abc", "1.5"])
async def test_dashboard_edit_rejects_bad_request_cap(bad):
    _, pid = await _project("bad", total_request_cap=100)
    r = client.post(f"/dashboard/projects/{pid}/edit", cookies=_owner(), follow_redirects=False,
                    data={"name": "bad", "allowed_scopes": "llm:chat",
                          "daily_cost_cap_usd": "0", "total_request_cap": bad,
                          "req_cap_present": "1"})
    assert "flash=%21Bad+request+cap" in r.headers["location"]
    assert (await _row(pid)).total_request_cap == 100


async def test_dashboard_create_accepts_request_cap():
    r = client.post("/dashboard/projects/create", cookies=_owner(), follow_redirects=False,
                    data={"name": "made", "allowed_scopes": "llm:chat",
                          "daily_cost_cap_usd": "0", "total_request_cap": "50"})
    assert r.status_code == 303
    async with get_session() as s:
        row = (await s.execute(select(ProjectRow).where(ProjectRow.name == "made"))).scalar_one()
    assert row.total_request_cap == 50 and row.self_signup is False


async def test_projects_page_badge_filter_and_progress():
    # a project from the former self-registration keeps its badge and filter
    await _project("badge-me", self_signup=True, total_request_cap=100, daily_cost_cap_usd=0.0)
    await _project("manual-one")
    page = client.get("/dashboard/projects", cookies=_owner()).text
    assert "self-signup" in page and "badge-me" in page and "manual-one" in page
    assert "0 / 100" in page                               # request-cap meter
    only = client.get("/dashboard/projects?signup=1", cookies=_owner()).text
    assert "badge-me" in only and "manual-one" not in only


async def test_project_settings_tab_shows_usage_and_field():
    _, pid = await _project("tab", total_request_cap=100, total_requests_used=40)
    page = client.get(f"/dashboard/projects/{pid}?tab=settings", cookies=_owner()).text
    assert "40 / 100" in page and 'name="total_request_cap"' in page and 'value="100"' in page
    _, free = await _project("tab-free")
    page = client.get(f"/dashboard/projects/{free}?tab=settings", cookies=_owner()).text
    assert "no cap" in page


def test_request_cap_view_extremes():
    from aibroker.routes.dashboard_views import request_cap_view
    mk = lambda cap, used: request_cap_view(  # noqa: E731
        type("P", (), {"total_request_cap": cap, "total_requests_used": used})())
    assert mk(None, 5)["pct"] is None
    assert mk(0, 0)["pct"] == 100
    assert mk(100, 250)["pct"] == 100
    assert mk(100, 50)["pct"] == 50
