"""Queue builder API (part B2): draft, check, activate, roll back — /management/queues*."""
import asyncio
import hashlib
import secrets
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AuditLogRow, DeepJobRow
from aibroker.db.queue_models import RouteQueueRow, RouteQueueVersionRow
from aibroker.main import app
from aibroker.routing.chains import CAPABILITY_CHAINS
from aibroker.routing.queues import NIGHTLY
from aibroker.services import job_queue, queue_admin, route_queues

PATH = "/management/queues"


def _body(**over):
    body = {"capability": "chat:fast", "deadline_ms": 30_000, "kind": "agent",
            "steps": [{"provider": "gemini", "timeout_ms": 8_000},
                      {"provider": "groq", "timeout_ms": 8_000}]}
    return {**body, **over}


_OPS = iter(range(10_000))


def _rb(console, name, expected, to, op=None):
    op = op or f"op-test-{next(_OPS):06d}"
    return console.post(f"{PATH}/{name}/rollback", json={"expected_current": expected, "to": to, "op": op})


def _save_body(expected_current, **over):
    return _body(expected_current=expected_current, op=f"{next(_OPS):032x}", **over)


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
    assert (await console.post(f"{PATH}/agent.t/save", json=_save_body(None))).status_code == 403
    assert (await console.post(f"{PATH}/chat-fast/versions", json=_body(kind="system"))).status_code == 403
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_SCOPES", "projects:read")
    assert (await console.get(PATH)).status_code == 403
    assert (await console.get("/management/health")).status_code == 403


async def test_system_queues_listed_with_builtin_version(console):
    rows = {q["name"]: q for q in (await console.get(PATH)).json()}
    assert {"chat-fast", "chat-smart"} <= set(rows)
    assert rows["chat-fast"]["active_version"] == 0
    assert rows["chat-fast"]["versions"][0]["status"] == "builtin"
    assert rows["chat-fast"]["editable"] is rows["chat-smart"]["editable"] is True


async def test_nightly_management_exposes_exact_runtime_route_without_db_row(console):
    path = f"{PATH}/{NIGHTLY.name}"
    route = await route_queues.resolve(NIGHTLY.name, fresh=True)
    assert route is NIGHTLY
    reply = await console.get(path)
    assert reply.status_code == 200
    view = reply.json()
    assert view == next(q for q in (await console.get(PATH)).json() if q["name"] == route.name)
    assert view["editable"] is False and view["rollback_to"] is None
    assert view["active_version"] == route.version and view["kind"] == route.kind
    assert view["owner_project_id"] == route.owner_project_id
    active, = view["versions"]
    assert active["version"] == route.version and active["status"] == "builtin"
    assert active["capability"] == route.capability
    assert active["deadline_ms"] == route.deadline_ms
    assert active["run_deadline_ms"] == route.run_deadline_ms
    assert active["steps"] == [{"provider": s.provider, "model": s.model, "timeout_ms": s.timeout_ms}
                              for s in route.steps]
    async with get_session() as db:
        assert await db.get(RouteQueueRow, route.name) is None


@pytest.mark.parametrize("stale_row", [False, True])
async def test_nightly_management_rejects_all_mutations(console, stale_row):
    name = NIGHTLY.name
    path = f"{PATH}/{name}"
    before = (await console.get(path)).json()
    if stale_row:
        async with get_session() as db:
            db.add(RouteQueueRow(name=name, kind="agent", active_version=1))
            await db.flush()
            db.add(RouteQueueVersionRow(name=name, version=1, status="active",
                                        capability="chat:fast", steps=_body()["steps"], deadline_ms=30_000))
    for reply in (
        await console.post(f"{path}/versions", json=_body()),
        await console.post(f"{path}/save", json=_save_body(1 if stale_row else None)),
        await console.post(f"{path}/versions/1/activate"),
        await _rb(console, name, 1, 0),
    ):
        assert reply.status_code == 409
        assert reply.json()["detail"] == "Queue is immutable"
    assert (await console.get(path)).json() == before
    rows = [q for q in (await console.get(PATH)).json() if q["name"] == name]
    assert rows == [before]
    assert await route_queues.resolve(name, fresh=True) is NIGHTLY
    async with get_session() as db:
        row = await db.get(RouteQueueRow, name)
        assert (row is not None) == stale_row
        if row is not None:
            assert row.active_version == 1
        assert len(list(await db.scalars(select(RouteQueueVersionRow)
                                         .where(RouteQueueVersionRow.name == name)))) == int(stale_row)
        assert list(await db.scalars(select(AuditLogRow))) == []


@pytest.mark.parametrize("stale_row", [False, True])
async def test_nightly_static_check_uses_runtime_version_only(console, monkeypatch, stale_row):
    name = NIGHTLY.name
    path = f"{PATH}/{name}"
    if stale_row:
        async with get_session() as db:
            db.add(RouteQueueRow(name=name, kind="agent", active_version=NIGHTLY.version))
            await db.flush()
            for version in (1, NIGHTLY.version):
                db.add(RouteQueueVersionRow(name=name, version=version, status="active",
                                            capability="chat:fast", steps=_body()["steps"], deadline_ms=30_000))

    # Static validation receives the identical runtime object, not a stale management DB candidate.
    seen = []
    validate = queue_admin.problems

    def inspect(queue):
        seen.append(queue)
        return validate(queue)

    monkeypatch.setattr(queue_admin, "problems", inspect)
    monkeypatch.setattr(get_settings(), "CONSOLE_MANAGEMENT_SCOPES", "queues:read")
    reply = await console.post(f"{path}/versions/{NIGHTLY.version}/check")
    assert reply.status_code == 200, reply.text
    assert len(seen) == 1 and seen[0] is NIGHTLY
    assert reply.json() == {
        "name": name, "version": NIGHTLY.version, "problems": [], "ok": True, "live": False,
        "steps": [{"step": i, "provider": step.provider, "model": step.model, "timeout_ms": step.timeout_ms}
                  for i, step in enumerate(NIGHTLY.steps, 1)],
    }
    for version in (1, NIGHTLY.version + 1):
        assert (await console.post(f"{path}/versions/{version}/check")).status_code == 404
    assert len(seen) == 1
    async with get_session() as db:
        versions = list(await db.scalars(select(RouteQueueVersionRow).where(RouteQueueVersionRow.name == name)))
        assert len(versions) == (2 if stale_row else 0)
        assert all(v.capability == "chat:fast" and v.deadline_ms == 30_000 for v in versions)
        assert list(await db.scalars(select(AuditLogRow))) == []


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

    assert (await console.get(f"{PATH}/agent.t")).json()["rollback_to"] == 1
    back = (await _rb(console, "agent.t", 2, 1)).json()
    assert back["active_version"] == 1 and back["rollback_to"] == 2
    assert (await route_queues.resolve("agent.t", fresh=True)).version == 1
    # undoing the rollback is a NEW request with the other version as the target
    assert (await _rb(console, "agent.t", 1, 2)).json()["active_version"] == 2

    async with get_session() as db:
        actions = [a.action for a in await db.scalars(select(AuditLogRow).order_by(AuditLogRow.id))]
    assert actions == ["queue.draft", "queue.activate", "queue.draft", "queue.activate", "queue.rollback", "queue.rollback"]


async def test_invalid_draft_lists_every_problem_and_saves_nothing(console):
    bad = _body(kind="request_type", steps=[{"provider": "gemini", "timeout_ms": 20_000},
                                            {"provider": "gemini", "timeout_ms": 20_000}])
    reply = await console.post(f"{PATH}/agent.bad/versions", json=bad)
    assert reply.status_code == 422
    found = reply.json()["detail"]["problems"]
    assert any("already used" in p for p in found) and any("exceeds deadline" in p for p in found)
    assert (await console.get(f"{PATH}/agent.bad")).status_code == 404
    assert (await console.post(f"{PATH}/Bad Name/versions", json=_body())).status_code == 422
    assert (await console.post(f"{PATH}/agent.t/versions", json=_body(extra=1))).status_code == 422


async def test_save_applies_immediately_and_a_delayed_retry_preserves_current(console):
    path = f"{PATH}/agent.t"
    assert await route_queues.resolve("agent.t") is None
    first_body = _save_body(None, max_concurrency=3)
    first = await console.post(f"{path}/save", json=first_body)
    assert first.status_code == 200, first.text
    assert first.json()["active_version"] == 1
    assert (await route_queues.resolve("agent.t")).max_concurrency == 3

    draft = await console.post(f"{path}/versions", json=_body(note="existing draft"))
    assert draft.status_code == 200, draft.text
    second = await console.post(f"{path}/save", json=_save_body(1, max_concurrency=7))
    assert second.status_code == 200, second.text
    view = second.json()
    assert view["active_version"] == 3 and view["rollback_to"] == 1
    assert [v["status"] for v in view["versions"]] == ["retired", "draft", "active"]
    assert (await route_queues.resolve("agent.t")).max_concurrency == 7
    assert (await console.post(f"{path}/save", json=first_body)).json() == view

    async with get_session() as db:
        journal = list(await db.scalars(select(AuditLogRow).order_by(AuditLogRow.id)))
    assert [row.action for row in journal] == ["queue.activate", "queue.draft", "queue.activate"]
    assert journal[-1].metadata_["previous"] == 1
    assert journal[-1].metadata_["version"] == 3


async def test_save_rejects_stale_and_invalid_changes_and_rolls_back_failed_write(console, monkeypatch):
    path = f"{PATH}/agent.t"
    before = (await console.post(f"{path}/save", json=_save_body(None))).json()
    assert (await console.post(f"{path}/save", json=_save_body(None))).status_code == 409
    bad = _save_body(1, steps=[{"provider": "gemini", "timeout_ms": 100}])
    result = await console.post(f"{path}/save", json=bad)
    assert result.status_code == 422 and result.json()["detail"]["problems"]
    assert (await console.post(f"{PATH}/agent.new/save", json={**bad, "expected_current": None})).status_code == 422

    def fail_audit(*args, **kwargs):
        raise SQLAlchemyError("fixture journal could not be written")

    monkeypatch.setattr(queue_admin, "_audit", fail_audit)
    assert (await console.post(f"{path}/save", json=_save_body(1))).status_code == 503
    assert (await console.get(path)).json() == before
    assert (await console.get(f"{PATH}/agent.new")).status_code == 404
    async with get_session() as db:
        journal = list(await db.scalars(select(AuditLogRow)))
    assert len(journal) == 1


async def test_save_applies_over_builtin_and_reactivates_inactive_queue(console):
    path = f"{PATH}/chat-fast"
    assert (await console.post(f"{path}/save", json=_save_body(None, kind=None))).status_code == 409
    builtin = (await console.get(path)).json()["versions"][0]
    saved = await console.post(f"{path}/save", json=_save_body(0, kind=None))
    assert saved.status_code == 200, saved.text
    assert saved.json()["active_version"] == 1 and saved.json()["versions"][0] == builtin
    assert (await route_queues.resolve("chat-fast", fresh=True)).version == 1
    assert (await _rb(console, "chat-fast", 1, 0)).json()["active_version"] == 0

    path = f"{PATH}/agent.t"
    first = await console.post(f"{path}/save", json=_save_body(None))
    assert first.status_code == 200, first.text
    assert (await _rb(console, "agent.t", 1, 0)).json()["active_version"] is None
    reactivated = await console.post(f"{path}/save", json=_save_body(None))
    assert reactivated.status_code == 200 and reactivated.json()["active_version"] == 2


async def test_parallel_saves_use_the_same_queue_precondition(console):
    path = f"{PATH}/agent.t/save"
    for expected in (None, 1):
        first, second = await asyncio.gather(
            console.post(path, json=_save_body(expected, deadline_ms=20_000)),
            console.post(path, json=_save_body(expected, deadline_ms=40_000)),
        )
        assert sorted([first.status_code, second.status_code]) == [200, 409]
    view = (await console.get(f"{PATH}/agent.t")).json()
    assert view["active_version"] == 2 and [v["status"] for v in view["versions"]] == ["retired", "active"]


@pytest.mark.parametrize(("name", "capability"), [("chat-fast", "chat:fast"), ("chat-smart", "chat:smart")])
async def test_system_queue_lifecycle_preserves_model_pins(console, monkeypatch, name, capability):
    monkeypatch.setattr(get_settings(), "ROUTE_QUEUES_ENABLED", True)
    path = f"{PATH}/{name}"
    before = (await console.get(path)).json()
    builtin, = before["versions"]
    body = _body(kind=None, capability=capability, steps=builtin["steps"], deadline_ms=builtin["deadline_ms"])
    wrong_capability = "chat:smart" if capability == "chat:fast" else "chat:fast"
    assert (await console.post(f"{path}/versions", json={**body, "capability": wrong_capability})).status_code == 422
    assert (await console.post(f"{path}/versions", json={**body, "kind": "agent"})).status_code == 422
    assert (await console.post(f"{path}/versions/1/activate")).status_code == 404

    draft = await console.post(f"{path}/versions", json=body)
    assert draft.status_code == 200, draft.text
    assert draft.json()["editable"] is True and draft.json()["kind"] == "system"
    assert draft.json()["active_version"] == 0
    assert draft.json()["versions"][0] == builtin
    assert draft.json()["versions"][1]["status"] == "draft"
    assert (await route_queues.resolve(name, fresh=True)).legacy

    checked = (await console.post(f"{path}/versions/1/check")).json()
    assert checked["ok"] and checked["live"] is False
    active = (await console.post(f"{path}/versions/1/activate")).json()
    assert active["active_version"] == 1 and active["rollback_to"] == 0

    row = DeepJobRow(capability=capability)
    implicit, error = await job_queue._job_queue_version(row, {})
    assert error is None and implicit.version == 1 and implicit.capability == capability
    pinned, error = await job_queue._job_queue_version(row, {"model": "gemini/gemini-3.5-flash-lite"})
    assert error is None and pinned.version == 0 and pinned.legacy
    explicit, error = await job_queue._job_queue_version(row, {"queue": name})
    assert error is None and explicit.version == 1

    back = (await _rb(console, name, 1, 0)).json()
    assert back["active_version"] == 0 and back["versions"][0] == builtin
    assert back["versions"][1]["status"] == "retired"
    assert (await route_queues.resolve(name, fresh=True)).legacy


async def test_system_draft_can_keep_all_builtin_steps(console, monkeypatch):
    monkeypatch.setitem(CAPABILITY_CHAINS, "chat:fast", [*CAPABILITY_CHAINS["chat:fast"], "gemini"])
    builtin = (await console.get(f"{PATH}/chat-fast")).json()["versions"][0]
    body = _body(kind="system", steps=builtin["steps"], deadline_ms=builtin["deadline_ms"])
    made = await console.post(f"{PATH}/chat-fast/versions", json=body)
    assert made.status_code == 200, made.text
    assert made.json()["versions"][1]["steps"] == builtin["steps"]
    assert (await console.post(f"{PATH}/agent.t/versions", json={**body, "kind": "agent"})).status_code == 422


async def test_active_system_queue_keeps_project_scope_gate(console, monkeypatch):
    from tests.test_routes_proxy import _make_project

    monkeypatch.setattr(get_settings(), "ROUTE_QUEUES_ENABLED", True)
    path = f"{PATH}/chat-fast"
    draft = await console.post(f"{path}/versions", json=_body(kind="system"))
    assert draft.status_code == 200, draft.text
    assert (await console.post(f"{path}/versions/1/activate")).status_code == 200

    denied, _ = await _make_project(["llm:vision"])
    allowed, _ = await _make_project(["llm:chat"])
    body = {"messages": [{"role": "user", "content": "hello"}], "max_tokens": 16}
    for url in ("/v1/jobs?capability=chat:fast", "/v1/jobs?queue=chat-fast"):
        assert (await console.post(url, json=body, headers={"X-Project-Key": denied})).status_code == 403
        assert (await console.post(url, json=body, headers={"X-Project-Key": allowed})).status_code == 202


async def test_kind_system_refused_for_a_normal_name(console):
    res = await console.post(f"{PATH}/agent.t/versions", json=_body(kind="system"))
    assert res.status_code == 422 and "system" in str(res.json())
    assert (await console.get(f"{PATH}/agent.t")).status_code == 404       # nothing created


async def test_rollback_follows_what_was_active_not_the_version_number(console):
    for i in (1, 2, 3):
        await console.post(f"{PATH}/agent.t/versions", json=_body(deadline_ms=10_000 * (i + 1)))
    await console.post(f"{PATH}/agent.t/versions/1/activate")
    await console.post(f"{PATH}/agent.t/versions/3/activate")
    await console.post(f"{PATH}/agent.t/versions/2/activate")
    assert (await console.get(f"{PATH}/agent.t")).json()["rollback_to"] == 3                  # not 1
    assert (await _rb(console, "agent.t", 2, 3)).json()["active_version"] == 3
    # a never-active draft is not a rollback target
    await console.post(f"{PATH}/agent.t/versions", json=_body())
    assert (await _rb(console, "agent.t", 3, 4)).status_code == 409
    assert (await console.get(f"{PATH}/agent.t")).json()["active_version"] == 3


async def test_activate_unknown_and_rollback_without_active(console):
    assert (await console.post(f"{PATH}/agent.none/versions/1/activate")).status_code == 404
    await console.post(f"{PATH}/agent.t/versions", json=_body())
    assert (await _rb(console, "agent.t", 0, 1)).status_code == 409
    assert (await _rb(console, "agent.none", 1, 2)).status_code == 404


async def test_rollback_retry_is_a_noop_and_a_stale_current_is_refused(console):
    for i in (1, 2, 3):
        await console.post(f"{PATH}/agent.t/versions", json=_body(deadline_ms=10_000 * (i + 1)))
    for v in (1, 3, 2):
        await console.post(f"{PATH}/agent.t/versions/{v}/activate")
    first = await _rb(console, "agent.t", 2, 3, op="op-first")
    async with get_session() as db:
        journal = len(list(await db.scalars(select(AuditLogRow))))
    # a network retry of the same request: same answer, nothing written, nothing flipped back
    again = await _rb(console, "agent.t", 2, 3, op="op-first")
    assert first.status_code == again.status_code == 200 and again.json() == first.json()
    assert (await route_queues.resolve("agent.t", fresh=True)).version == 3
    async with get_session() as db:
        assert len(list(await db.scalars(select(AuditLogRow)))) == journal
    # someone switched the queue meanwhile: the caller's "current" is stale
    await console.post(f"{PATH}/agent.t/versions/1/activate")
    stale = await _rb(console, "agent.t", 2, 3)          # a new operation with an old view
    assert stale.status_code == 409
    assert (await route_queues.resolve("agent.t", fresh=True)).version == 1
    # an intentional undo is a new request with its own target
    assert (await _rb(console, "agent.t", 1, 3)).json()["active_version"] == 3


async def test_check_is_static_no_provider_no_spend_no_journal(console, monkeypatch):
    """The check needs only queues:read, so it must never reach a provider, bill a project or write."""
    from aibroker.db.models import ProjectRow, UsageLogRow
    from aibroker.services import llm_service

    def boom(*a, **kw):
        raise AssertionError("the static check reached a provider")

    monkeypatch.setattr(llm_service, "run_chat", boom)
    async with get_session() as db:
        db.add(ProjectRow(id=1, name="Atlas", project_key_hash="h", project_key_prefix="p", notes=""))
    await console.post(f"{PATH}/agent.t/versions", json=_body())
    monkeypatch.setattr(get_settings(), "CONSOLE_MANAGEMENT_SCOPES", "queues:read")
    async with get_session() as db:
        before = (len(list(await db.scalars(select(AuditLogRow)))), len(list(await db.scalars(select(UsageLogRow)))))

    res = (await console.post(f"{PATH}/agent.t/versions/1/check")).json()
    assert res["ok"] is True and res["problems"] == [] and res["live"] is False
    assert [(s["provider"], s["timeout_ms"]) for s in res["steps"]] == [("gemini", 8_000), ("groq", 8_000)]

    async with get_session() as db:
        after = (len(list(await db.scalars(select(AuditLogRow)))), len(list(await db.scalars(select(UsageLogRow)))))
    assert after == before                     # no journal row, no usage row for any project
    assert not hasattr(queue_admin, "_check_project")      # nothing picks a project to bill


async def test_check_reports_rule_breaks(console, monkeypatch):
    await console.post(f"{PATH}/agent.t/versions", json=_body())
    monkeypatch.setattr(queue_admin, "problems", lambda q: ["step 1: example problem"])
    res = (await console.post(f"{PATH}/agent.t/versions/1/check")).json()
    assert res["ok"] is False and res["problems"] == ["step 1: example problem"]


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
    assert s["last_served_model"] is None
    assert s["answered"][0] == {"step": "gemini/m", "count": 2, "share": round(2 / 3, 4)}


async def test_stats_reports_latest_confirmed_model_for_the_exact_queue(console):
    from aibroker.db.models import ProjectRow

    now = datetime.now(UTC).replace(tzinfo=None)
    cases = [
        ("agent.sniffer", "done", "older-verified", 4),
        ("agent.sniffer", "done", "verified-response-model", 3),
        ("agent.sniffer", "done", None, 2),
        ("agent.sniffer", "error", "failed-attempt-model", 1),
        ("agent.sniffer-other", "done", "other-queue-model", 0),
    ]
    async with get_session() as db:
        db.add(ProjectRow(id=1, name="Sniffer", project_key_hash="h", project_key_prefix="p", notes=""))
        await db.flush()
        for queue, status, served, age in cases:
            db.add(DeepJobRow(project_id=1, capability="chat:fast", status=status, request={},
                              completed_at=now - timedelta(minutes=age),
                              result_meta={"route": {"queue": queue,
                                                     "chosen": {"provider": "codex", "model": "alias"}},
                                           "model_served": served, "model_observed_best": "configured-alias"}))

    response = await console.get(f"{PATH}/agent.sniffer/stats")
    assert response.status_code == 200
    assert response.json()["last_served_model"] == "verified-response-model"


async def test_health_counts_keys(console):
    from aibroker.db.models import ApiKeyRow
    async with get_session() as db:
        db.add(ApiKeyRow(provider="gemini", label="a", token_encrypted="x"))
        db.add(ApiKeyRow(provider="gemini", label="b", token_encrypted="x", is_alive=False))
    res = (await console.get("/management/health")).json()["providers"]["gemini"]
    assert (res["keys"], res["usable"], res["dead"]) == (2, 1, 1)


# ─── DOT review (#13201): scope split, rollback restores, other projects untouched ───────────


async def test_viewing_and_checking_need_read_only_changes_need_write(console, monkeypatch):
    await console.post(f"{PATH}/agent.t/versions", json=_body())
    settings = get_settings()
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_SCOPES", "queues:read")
    assert (await console.get(PATH)).status_code == 200
    assert (await console.get(f"{PATH}/agent.t")).status_code == 200
    assert (await console.get(f"{PATH}/agent.t/stats")).status_code == 200
    assert (await console.get("/management/health")).status_code == 200
    assert (await console.post(f"{PATH}/agent.t/versions/1/check")).status_code == 200   # validating
    for url, body in ((f"{PATH}/agent.t/versions", _body()), (f"{PATH}/agent.t/versions/1/activate", None),
                      (f"{PATH}/agent.t/rollback", {"expected_current": 1, "to": 0, "op": "op-test-0000"})):
        assert (await console.post(url, json=body)).status_code == 403
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_SCOPES", "queues:write")
    assert (await console.get(PATH)).status_code == 403
    assert (await console.post(f"{PATH}/agent.t/versions/1/check")).status_code == 403
    assert (await console.post(f"{PATH}/agent.t/versions/1/activate")).status_code == 200
    # a read-only run changed nothing
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_SCOPES", "queues:read")
    assert (await console.get(f"{PATH}/agent.t")).json()["active_version"] == 1


async def test_queue_scopes_reach_no_project_route_and_back(console, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_SCOPES", "queues:read,queues:write")
    assert (await console.get("/management/projects")).status_code == 403
    assert (await console.patch("/management/projects/1/limits", json={})).status_code in (403, 422)
    assert (await console.get("/management/usage")).status_code == 403
    for method in ("put", "delete", "patch"):
        assert (await getattr(console, method)(f"{PATH}/agent.t")).status_code == 405
    monkeypatch.setattr(settings, "CONSOLE_MANAGEMENT_SCOPES", "projects:read,limits:write,usage:read")
    for path in (PATH, "/management/health", f"{PATH}/agent.t/stats"):
        assert (await console.get(path)).status_code == 403
    assert (await _rb(console, "agent.t", 1, 0)).status_code == 403


async def test_rollback_restores_the_previous_configuration_exactly(console):
    first = _body(note="first", max_concurrency=3, json_required=True, data_policy="no_personal",
                  deadline_ms=40_000, steps=[{"provider": "gemini", "model": None, "timeout_ms": 9_000},
                                             {"provider": "groq", "tier": "free", "timeout_ms": 7_000}])
    await console.post(f"{PATH}/agent.t/versions", json=first)
    await console.post(f"{PATH}/agent.t/versions/1/activate")
    before = await route_queues.resolve("agent.t", fresh=True)
    stored = (await console.get(f"{PATH}/agent.t")).json()["versions"][0]
    await console.post(f"{PATH}/agent.t/versions", json=_body(steps=[{"provider": "groq", "timeout_ms": 1_000}], deadline_ms=5_000))
    await console.post(f"{PATH}/agent.t/versions/2/activate")
    assert (await route_queues.resolve("agent.t", fresh=True)).steps != before.steps
    await _rb(console, "agent.t", 2, 1)
    after = await route_queues.resolve("agent.t", fresh=True)
    assert after == before                        # same steps, deadline, concurrency, JSON, data policy
    q = (await console.get(f"{PATH}/agent.t")).json()
    assert {k: q["versions"][0][k] for k in stored if k != "status"} == {k: v for k, v in stored.items() if k != "status"}
    assert [v["status"] for v in q["versions"]] == ["active", "retired"]   # v2 kept, not deleted


async def test_changes_leave_other_projects_and_queues_untouched(console):
    from aibroker.db.models import ProjectRow
    async with get_session() as db:
        db.add(ProjectRow(id=1, name="Atlas", project_key_hash="h", project_key_prefix="p", notes="n",
                          daily_cost_cap_usd=10, monthly_cost_cap_usd=30, total_request_cap=80,
                          total_requests_used=12))
        db.add(ProjectRow(id=2, name="Borealis", project_key_hash="h2", project_key_prefix="p2", notes="m",
                          daily_cost_cap_usd=5, monthly_cost_cap_usd=15, total_request_cap=40,
                          total_requests_used=3))

    async def snapshot():
        async with get_session() as db:
            rows = await db.scalars(select(ProjectRow).order_by(ProjectRow.id))
            return [(r.id, r.name, r.is_active, r.daily_cost_cap_usd, r.monthly_cost_cap_usd,
                     r.total_request_cap, r.total_requests_used, r.notes, r.updated_at) for r in rows]

    await console.post(f"{PATH}/agent.other/versions", json=_body())
    await console.post(f"{PATH}/agent.other/versions/1/activate")
    projects, other = await snapshot(), (await console.get(f"{PATH}/agent.other")).json()
    await console.post(f"{PATH}/agent.t/versions", json=_body())
    await console.post(f"{PATH}/agent.t/versions/1/activate")
    await console.post(f"{PATH}/agent.t/versions", json=_body(deadline_ms=20_000))
    await console.post(f"{PATH}/agent.t/versions/2/activate")
    await _rb(console, "agent.t", 2, 1)
    for name in ("chat-fast", "chat-smart"):                       # plain chat of every project
        await console.post(f"{PATH}/{name}/versions", json=_body(kind=None))
        await console.post(f"{PATH}/{name}/versions/1/activate")
        await _rb(console, name, 1, 0)                              # refused: system queue is locked
        assert (await route_queues.resolve(name, fresh=True)).legacy       # routing unchanged
    assert await snapshot() == projects
    assert (await console.get(f"{PATH}/agent.other")).json() == other
    assert (await route_queues.resolve("agent.other", fresh=True)).version == 1


async def test_repeat_activate_changes_nothing_and_responses_hold_no_secrets(console):
    await console.post(f"{PATH}/agent.t/versions", json=_body())
    first = (await console.post(f"{PATH}/agent.t/versions/1/activate")).json()
    again = await console.post(f"{PATH}/agent.t/versions/1/activate")
    assert again.status_code == 200 and again.json() == first

    async with get_session() as db:
        actions = [a.action for a in await db.scalars(select(AuditLogRow))]
    assert actions == ["queue.draft", "queue.activate"]            # the repeat left no journal row

    for resp in (first, (await console.get(PATH)).json(), (await console.get("/management/health")).json()):
        text = str(resp).lower()
        assert "api_key" not in text and "secret" not in text and "token" not in text


async def test_a_delayed_retry_of_an_applied_operation_writes_nothing_even_when_versions_match_again(console):
    for i in (1, 2, 3):
        await console.post(f"{PATH}/agent.t/versions", json=_body(deadline_ms=10_000 * (i + 1)))
    for v in (1, 3):
        await console.post(f"{PATH}/agent.t/versions/{v}/activate", json={"op": f"act-{v}-aaaa"})
    assert (await _rb(console, "agent.t", 3, 1, op="op-A-0001")).json()["active_version"] == 1      # op A
    assert (await _rb(console, "agent.t", 1, 3, op="op-B-0001")).json()["active_version"] == 3      # switch back
    async with get_session() as db:
        journal = len(list(await db.scalars(select(AuditLogRow))))
    # the current is 3 again, exactly what op A expected: the old retry must still do nothing
    late = await _rb(console, "agent.t", 3, 1, op="op-A-0001")
    assert late.status_code == 200 and late.json()["active_version"] == 3
    assert (await route_queues.resolve("agent.t", fresh=True)).version == 3
    async with get_session() as db:
        assert len(list(await db.scalars(select(AuditLogRow)))) == journal
    # the same holds for an activation retried late
    again = await console.post(f"{PATH}/agent.t/versions/1/activate", json={"op": "act-1-aaaa"})
    assert again.status_code == 200 and again.json()["active_version"] == 3
    assert (await _rb(console, "agent.t", 3, 1, op="op-C-0001")).json()["active_version"] == 1     # a new op works


async def test_first_activation_rolls_back_to_inactive_and_can_be_activated_again(console):
    """A normal queue with nothing earlier goes back to inactive, exactly as before its first activation."""
    await console.post(f"{PATH}/agent.t/versions", json=_body())
    assert (await console.get(f"{PATH}/agent.t")).json()["rollback_to"] is None          # inactive: nowhere
    await console.post(f"{PATH}/agent.t/versions/1/activate", json={"op": "act-1-first"})
    assert (await console.get(f"{PATH}/agent.t")).json()["rollback_to"] == 0
    off = await _rb(console, "agent.t", 1, 0, op="op-off-0001")
    assert off.status_code == 200 and off.json()["active_version"] is None
    assert [v["status"] for v in off.json()["versions"]] == ["retired"]                  # kept, not deleted
    assert await route_queues.resolve("agent.t", fresh=True) is None                     # as before activation
    again = await _rb(console, "agent.t", 1, 0, op="op-off-0001")                        # a retry writes nothing
    assert again.status_code == 200 and again.json() == off.json()
    assert (await _rb(console, "agent.t", 0, 0)).status_code == 200                      # already inactive: no-op
    assert (await console.post(f"{PATH}/agent.t/versions/1/activate", json={"op": "act-1-again"})
            ).json()["active_version"] == 1                                              # can come back
    # with an earlier version, the default target stays that version, not "inactive"
    await console.post(f"{PATH}/agent.t/versions", json=_body(deadline_ms=40_000))
    await console.post(f"{PATH}/agent.t/versions/2/activate")
    assert (await console.get(f"{PATH}/agent.t")).json()["rollback_to"] == 1


async def test_save_and_reload_preserve_alternating_subscription_and_api_order(console):
    steps = [
        {"provider": "gemini", "tier": "free"},
        {"provider": "codex-sub", "model": "codex-sub/gpt-6.2-astra"},
        {"provider": "gemini", "tier": "paid"},
        {"provider": "codex-sub", "model": "codex-sub/gpt-6.1-terra"},
    ]
    body = _save_body(None, capability="chat:smart", deadline_ms=80_000,
                      steps=[{**step, "timeout_ms": 20_000} for step in steps])
    saved = await console.post(f"{PATH}/agent.ordered/save", json=body)
    assert saved.status_code == 200, saved.text
    active = await route_queues.resolve("agent.ordered", fresh=True)
    assert [(s.provider, s.model, s.tier) for s in active.steps] == [
        (s["provider"], s.get("model"), s.get("tier")) for s in steps]
