"""Queue builder API (part B2): draft, check, activate, roll back — /management/queues*."""
import hashlib
import secrets

import httpx
import pytest
from sqlalchemy import select

from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AuditLogRow
from aibroker.main import app
from aibroker.services import queue_admin, route_queues

PATH = "/management/queues"


def _body(**over):
    body = {"capability": "chat:fast", "deadline_ms": 30_000, "kind": "agent",
            "steps": [{"provider": "gemini", "timeout_ms": 8_000},
                      {"provider": "groq", "timeout_ms": 8_000}]}
    return {**body, **over}


@pytest.fixture
async def console(writable_audit_log, monkeypatch):
    key = secrets.token_hex(32)
    settings = get_settings()
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_KEY_SHA256", hashlib.sha256(key.encode()).hexdigest())
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_SCOPES", "queues:read,queues:write")
    route_queues.clear_cache()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test",
                                 headers={"X-Console-Key": key}) as client:
        yield client


async def test_scopes(console, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_SCOPES", "queues:read")
    assert (await console.get(PATH)).status_code == 200
    assert (await console.post(f"{PATH}/agent.t/versions", json=_body())).status_code == 403
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_SCOPES", "projects:read")
    assert (await console.get(PATH)).status_code == 403
    assert (await console.get("/management/health")).status_code == 403


async def test_system_queues_listed_with_builtin_version(console):
    rows = {q["name"]: q for q in (await console.get(PATH)).json()}
    assert {"chat-fast", "chat-smart"} <= set(rows)
    assert rows["chat-fast"]["active_version"] == 0
    assert rows["chat-fast"]["versions"][0]["status"] == "builtin"


async def test_draft_activate_rollback_cycle(console):
    made = await console.post(f"{PATH}/agent.t/versions", json=_body())
    assert made.status_code == 200, made.text
    q = made.json()
    assert q["kind"] == "agent" and q["active_version"] is None
    assert [v["status"] for v in q["versions"]] == ["draft"] and q["versions"][0]["problems"] == []

    assert (await console.post(f"{PATH}/agent.t/versions/1/activate")).json()["active_version"] == 1
    second = _body(steps=[{"provider": "groq", "timeout_ms": 5_000}], note="v2")
    assert (await console.post(f"{PATH}/agent.t/versions", json=second)).status_code == 200
    q = (await console.post(f"{PATH}/agent.t/versions/2/activate")).json()
    assert q["active_version"] == 2
    assert {v["version"]: v["status"] for v in q["versions"]} == {1: "retired", 2: "active"}
    assert (await route_queues.resolve("agent.t", fresh=True)).version == 2

    back = (await console.post(f"{PATH}/agent.t/rollback")).json()
    assert back["active_version"] == 1
    assert (await route_queues.resolve("agent.t", fresh=True)).version == 1
    assert (await console.post(f"{PATH}/agent.t/rollback")).status_code == 409   # nothing earlier

    async with get_session() as db:
        actions = [a.action for a in await db.scalars(select(AuditLogRow).order_by(AuditLogRow.id))]
    assert actions == ["queue.draft", "queue.activate", "queue.draft", "queue.activate", "queue.rollback"]


async def test_invalid_draft_lists_every_problem_and_saves_nothing(console):
    bad = _body(steps=[{"provider": "gemini", "timeout_ms": 20_000}, {"provider": "gemini", "timeout_ms": 20_000}])
    reply = await console.post(f"{PATH}/agent.bad/versions", json=bad)
    assert reply.status_code == 422
    found = reply.json()["detail"]["problems"]
    assert any("already used" in p for p in found) and any("exceeds deadline" in p for p in found)
    assert (await console.get(f"{PATH}/agent.bad")).status_code == 404
    assert (await console.post(f"{PATH}/Bad Name/versions", json=_body())).status_code == 422
    assert (await console.post(f"{PATH}/agent.t/versions", json=_body(extra=1))).status_code == 422


async def test_system_queue_rolls_back_to_builtin(console):
    body = _body(kind=None, steps=[{"provider": "groq", "timeout_ms": 5_000}])
    assert (await console.post(f"{PATH}/chat-fast/versions", json=body)).status_code == 200
    assert (await console.post(f"{PATH}/chat-fast/versions/1/activate")).json()["active_version"] == 1
    back = (await console.post(f"{PATH}/chat-fast/rollback")).json()
    assert back["active_version"] == 0
    assert (await route_queues.resolve("chat-fast", fresh=True)).legacy


async def test_activate_unknown_and_rollback_without_active(console):
    assert (await console.post(f"{PATH}/agent.none/versions/1/activate")).status_code == 404
    await console.post(f"{PATH}/agent.t/versions", json=_body())
    assert (await console.post(f"{PATH}/agent.t/rollback")).status_code == 409


async def test_check_runs_each_step_alone(console, monkeypatch):
    from types import SimpleNamespace

    from aibroker.db.models import ProjectRow
    from aibroker.services import llm_service

    async with get_session() as db:
        db.add(ProjectRow(id=1, name="Atlas", project_key_hash="h", project_key_prefix="p", notes=""))
    await console.post(f"{PATH}/agent.t/versions", json=_body())
    seen = []

    async def fake_run_chat(**kw):
        step = kw["queue"].steps[0]
        seen.append((step.provider, len(kw["queue"].steps), kw["queue"].deadline_ms))
        kw["trace"].append({"provider": step.provider, "model": None, "ms": 5, "outcome": "ok"})
        if step.provider == "groq":
            kw["trace"][-1]["outcome"] = "timeout"
            return None
        return SimpleNamespace(provider=step.provider, model="m")

    monkeypatch.setattr(llm_service, "run_chat", fake_run_chat)
    res = (await console.post(f"{PATH}/agent.t/versions/1/check")).json()
    assert seen == [("gemini", 1, 8_000), ("groq", 1, 8_000)]
    assert [(s["provider"], s["ok"], s["outcome"]) for s in res["steps"]] == [
        ("gemini", True, "ok"), ("groq", False, "timeout")]
    assert res["ok"] is False and res["problems"] == []


async def test_stats_share_and_spend(console):
    from aibroker.db.models import DeepJobRow, ProjectRow, UsageLogRow
    async with get_session() as db:
        db.add(ProjectRow(id=1, name="Atlas", project_key_hash="h", project_key_prefix="p", notes=""))
        await db.flush()
        db.add(UsageLogRow(id=7, provider="gemini", status="ok", cost_usd=0.5))
        for prov, uid in [("gemini", 7), ("groq", None), ("gemini", None)]:
            chosen = {"provider": prov, "model": "m", **({"usage_id": uid} if uid else {})}
            db.add(DeepJobRow(project_id=1, capability="chat:fast", status="done", request={},
                              result_meta={"route": {"queue": "agent.t", "version": 1, "chosen": chosen,
                                                     "steps": [{"provider": prov, "model": "m", "ms": 9,
                                                                "outcome": "ok"}]}}))
        db.add(DeepJobRow(project_id=1, capability="chat:fast", status="done", request={},
                          result_meta={"route": {"queue": "other", "chosen": {"provider": "x"}, "steps": []}}))
    s = (await console.get(f"{PATH}/agent.t/stats")).json()
    assert s["jobs"] == 3 and s["spend_usd"] == 0.5
    assert s["answered"][0] == {"step": "gemini/m", "count": 2, "share": round(2 / 3, 4)}


async def test_health_counts_keys(console):
    from aibroker.db.models import ApiKeyRow
    async with get_session() as db:
        db.add(ApiKeyRow(provider="gemini", label="a", token_encrypted="x"))
        db.add(ApiKeyRow(provider="gemini", label="b", token_encrypted="x", is_alive=False))
    res = (await console.get("/management/health")).json()["providers"]["gemini"]
    assert (res["keys"], res["usable"], res["dead"]) == (2, 1, 1)


def test_queue_admin_module_loaded():
    assert queue_admin.ACTOR == "console:owner"
