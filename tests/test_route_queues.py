"""Route queues (T1 §5, part B1): rules, system queues = capability chains, step timeout, route."""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import select

import aibroker.services.llm_service as svc
from aibroker.db import get_session
from aibroker.db.queue_models import RouteQueueRow, RouteQueueVersionRow
from aibroker.providers.registry import model_for
from aibroker.routing.chains import chain_for
from aibroker.routing.queues import (
    QueueInvalid,
    QueueStep,
    QueueVersion,
    builtin_system_version,
    parse_steps,
    problems,
    validated,
)
from aibroker.services import route_queues

OFF_PEAK_AT = datetime(2026, 7, 20, 12, 0, tzinfo=UTC)
PROJECT = SimpleNamespace(id=7, name="office")
MSGS = [{"role": "user", "content": "hi"}]


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    """Queues are off by default; these tests exercise them switched on (a test may turn the
    flag off again with setenv + get_settings.cache_clear())."""
    from aibroker.config import get_settings

    route_queues.clear_cache()
    monkeypatch.setenv("ROUTE_QUEUES_ENABLED", "true")
    get_settings.cache_clear()
    monkeypatch.setattr("aibroker.services.attempt.has_known_price", lambda m: True)
    yield
    route_queues.clear_cache()
    get_settings.cache_clear()


async def test_queues_are_on_by_default_and_off_keeps_the_capability_route(monkeypatch):
    from fastapi.testclient import TestClient

    from aibroker.config import get_settings
    from aibroker.main import app
    from tests.test_routes_proxy import _make_project

    monkeypatch.delenv("ROUTE_QUEUES_ENABLED")
    get_settings.cache_clear()
    assert get_settings().ROUTE_QUEUES_ENABLED is True
    monkeypatch.setenv("ROUTE_QUEUES_ENABLED", "false")
    get_settings.cache_clear()
    await _store("chat-fast", [{"provider": "gemini", "timeout_ms": 1000}])
    assert (await route_queues.for_capability("chat:fast")).legacy
    key, _ = await _make_project(["llm:chat"])
    r = TestClient(app).post("/v1/jobs?queue=chat-fast", headers={"X-Project-Key": key},
                             json={"messages": MSGS, "max_tokens": 64})
    assert r.status_code == 503
    assert r.json() == {"detail": "route queues are switched off",
                        "error": {"type": "queues_off", "stage": "before_job"}}


def _three_steps(**kw) -> QueueVersion:
    base = {"name": "agent.server-dispatcher", "version": 1, "capability": "chat:fast",
            "steps": (QueueStep("groq", timeout_ms=300), QueueStep("gemini", timeout_ms=2000),
                      QueueStep("cerebras", timeout_ms=2000)),
            "deadline_ms": 5000}
    return QueueVersion(**{**base, **kw})


# ─── rules ──────────────────────────────────────────────────────────────────


def test_valid_three_step_queue_passes():
    assert problems(_three_steps()) == []


def test_rules_refuse_repeat_provider_sum_over_deadline_and_bad_model():
    bad = _three_steps(steps=(QueueStep("groq", timeout_ms=3000), QueueStep("groq", timeout_ms=3000),
                              QueueStep("gemini", model="no-such-model", timeout_ms=100)),
                       deadline_ms=5000)
    found = " | ".join(problems(bad))
    assert "already used by an earlier step" in found
    assert "exceeds deadline_ms" in found
    assert "step 3: timeout_ms must be" in found
    assert "no-such-model" in found
    with pytest.raises(QueueInvalid):
        validated(bad)


def test_rules_refuse_hedging():
    assert any("hedge_after_ms" in p for p in problems(_three_steps(hedge_after_ms=500)))


def _office(**kw) -> QueueVersion:
    steps = (QueueStep("codex-sub", model="codex-sub/gpt-6.2-astra", timeout_ms=20_000),
             QueueStep("claude-sub", model="claude-sub/claude-sonnet-5-5", timeout_ms=20_000),
             QueueStep("gemini", tier="free", timeout_ms=20_000),
             QueueStep("gemini", tier="paid", timeout_ms=20_000))
    base = {"name": "agent.office", "version": 1, "capability": "chat:smart", "steps": steps,
            "deadline_ms": 300_000, "kind": "agent"}
    return QueueVersion(**{**base, **kw})


def test_subscription_steps_lead_a_queue_and_api_steps_follow():
    assert problems(_office()) == []


def test_subscription_step_rules():
    api = QueueStep("gemini", tier="free", timeout_ms=20_000)
    sub = QueueStep("codex-sub", model="codex-sub/gpt-6.2-astra", timeout_ms=20_000)
    assert not problems(_office(steps=(api, sub)))
    terra = QueueStep("codex-sub", model="codex-sub/gpt-6.1-terra", timeout_ms=10_000)
    assert not problems(_office(steps=(api, sub, terra)))
    assert not problems(_office(steps=(api, QueueStep("gemini", tier="paid", timeout_ms=5000))))
    assert any("needs a model" in p for p in problems(_office(steps=(QueueStep("codex-sub", timeout_ms=20_000), api))))
    wrong = QueueStep("codex-sub", model="claude-sub/claude-sonnet-5-5", timeout_ms=20_000)
    assert any("needs a model" in p for p in problems(_office(steps=(wrong, api))))
    assert any("no subscription route" in p for p in problems(_office(capability="vision")))
    short = _office(steps=(sub,), deadline_ms=20_000)
    assert any("deadline under 30000" in p for p in problems(replace(short, kind="request_type")))
    assert not problems(short)      # an agent chain's own time includes the service time


async def test_the_api_walk_skips_subscription_steps_and_says_so(monkeypatch):
    from aibroker.services.llm_service import _queue_steps

    trace: list = []
    steps = await _queue_steps(_office(), tools=None, media=frozenset(), response_format=None,
                               est_tokens=10, paid_only=False, free_only=False, trace=trace)
    assert [(s.provider, s.tier) for s in steps] == [("gemini", "free"), ("gemini", "paid")]
    assert [t["outcome"] for t in trace] == ["skipped:subscription"] * 2


def test_parse_steps_shape_errors():
    assert parse_steps([{"provider": "groq", "timeout_ms": 500}])[0].timeout_ms == 500
    with pytest.raises(QueueInvalid):
        parse_steps({"provider": "groq"})
    with pytest.raises(QueueInvalid):
        parse_steps([{"provider": "groq", "timeout_ms": "fast"}])


# ─── system queues == capability chains (comparison test) ───────────────────


@pytest.mark.parametrize("name,capability", [("chat-fast", "chat:fast"), ("chat-smart", "chat:smart")])
def test_builtin_system_queue_steps_equal_capability_chain(name, capability):
    v = builtin_system_version(name)
    assert v.legacy and v.version == 0 and v.capability == capability
    assert [s.provider for s in v.steps] == chain_for(capability)


@pytest.mark.parametrize("capability", ["chat:fast", "chat:smart"])
@pytest.mark.parametrize("response_format", [None, {"type": "json_object"}])
async def test_capability_call_and_system_queue_walk_the_same_chain(monkeypatch, capability,
                                                                     response_format):
    """Old `capability=` calls and the system queue they now resolve to try the SAME providers in
    the SAME order (no key anywhere: the walk visits every provider once)."""
    picked: list[str] = []

    async def no_key(provider, scope, **kw):
        picked.append(provider)

    monkeypatch.setattr(svc, "pick_and_reserve", no_key)

    async def walk(queue):
        picked.clear()
        out = await svc.run_chat(project=PROJECT, capability=capability, messages=MSGS, model=None,
                                 max_tokens=64, temperature=0.2, response_format=response_format,
                                 workflow="cmp", at=OFF_PEAK_AT, queue=queue, trace=[])
        assert out is None
        return list(picked)

    queue = await route_queues.for_capability(capability)   # no table rows: built-in version
    assert queue is not None and queue.legacy
    legacy = await walk(None)
    assert legacy and await walk(queue) == legacy


async def test_capability_without_system_queue_has_no_queue():
    assert await route_queues.for_capability("structured") is None


# ─── execution: step timeout, deadline, trace ───────────────────────────────


def _stub_attempts(monkeypatch, hanging: set[str]):
    async def key(provider, scope, **kw):
        return SimpleNamespace(id=hash(provider) % 1000, label=f"{provider}-k", tier="free",
                               provider=provider, token_encrypted="x", account_id=None)

    async def call_llm(**kw):
        if kw["model"] in hanging:
            await asyncio.sleep(30)
        return "ok", {"model": kw["model"], "tokens_in": 1, "tokens_out": 1, "cost_usd": 0.0,
                      "latency_ms": 5, "cache_read_tokens": 0, "cache_write_tokens": 0}

    async def nothing(*a, **kw):
        return None

    async def penalize(*a, **kw):
        return "error"

    async def record(**kw):
        return 1

    monkeypatch.setattr(svc, "pick_and_reserve", key)
    monkeypatch.setattr(svc, "call_llm", call_llm)
    monkeypatch.setattr("aibroker.services.attempt.reserve_cost", nothing)
    monkeypatch.setattr("aibroker.services.attempt.release_cost", nothing)
    monkeypatch.setattr("aibroker.services.attempt._penalize", penalize)
    monkeypatch.setattr("aibroker.services.attempt.record_usage", record)
    monkeypatch.setattr("aibroker.services.attempt.decrypt", lambda t: "plain")
    monkeypatch.setattr(svc, "estimate_llm_cost", lambda *a, **k: 0.0)


def _pool(provider: str) -> set[str]:
    return set(svc._model_pool(provider, "chat:fast", model_for(provider, "chat:fast"), None))


async def test_three_step_queue_switches_on_step_timeout_within_budget(monkeypatch):
    _stub_attempts(monkeypatch, hanging=_pool("groq"))
    queue = validated(_three_steps())
    trace: list[dict] = []
    t0 = time.monotonic()
    out = await svc.run_chat(project=PROJECT, capability="chat:fast", messages=MSGS, model=None,
                             max_tokens=64, temperature=0.2, response_format=None,
                             workflow="dispatch", queue=queue, trace=trace)
    elapsed = time.monotonic() - t0
    assert out is not None and out.provider == "gemini"
    assert elapsed < 0.3 + 0.7          # step 1's 300 ms budget + overhead, never a 60 s call
    assert [t["provider"] for t in trace] == ["groq", "gemini"]
    assert trace[0]["outcome"] == "timeout" and trace[0]["ms"] <= 600
    assert trace[1]["outcome"] == "ok"
    route = route_queues.route_payload(queue, trace, {"provider": out.provider,
                                                      "model": out.model, "key_label": out.key_label})
    assert route["queue"] == "agent.server-dispatcher" and route["version"] == 1
    assert route["chosen"]["provider"] == "gemini" and len(route["steps"]) == 2


async def test_queue_deadline_stops_the_walk(monkeypatch):
    _stub_attempts(monkeypatch, hanging=_pool("groq") | _pool("gemini") | _pool("cerebras"))
    queue = validated(_three_steps(
        steps=(QueueStep("groq", timeout_ms=300), QueueStep("gemini", timeout_ms=300),
               QueueStep("cerebras", timeout_ms=300)), deadline_ms=1000))
    trace: list[dict] = []
    t0 = time.monotonic()
    out = await svc.run_chat(project=PROJECT, capability="chat:fast", messages=MSGS, model=None,
                             max_tokens=64, temperature=0.2, response_format=None,
                             workflow="dispatch", queue=queue, trace=trace)
    assert out is None
    assert time.monotonic() - t0 < 1.0 + 0.7
    assert [t["outcome"] for t in trace] == ["timeout", "timeout", "timeout"]


async def test_queue_order_is_the_owners_not_the_chain(monkeypatch):
    picked: list[str] = []

    async def no_key(provider, scope, **kw):
        picked.append(provider)

    monkeypatch.setattr(svc, "pick_and_reserve", no_key)
    queue = validated(_three_steps(steps=(QueueStep("cerebras", timeout_ms=1000),
                                          QueueStep("groq", timeout_ms=1000))))
    trace: list[dict] = []
    await svc.run_chat(project=PROJECT, capability="chat:fast", messages=MSGS, model=None,
                       max_tokens=64, temperature=0.2, response_format=None, workflow="x",
                       queue=queue, trace=trace)
    assert picked == ["cerebras", "groq"]
    assert [t["outcome"] for t in trace] == ["no_key", "no_key"]


# ─── database side ──────────────────────────────────────────────────────────


async def _store(name: str, steps: list[dict], *, status="active", deadline_ms=5000,
                 max_concurrency=None) -> None:
    async with get_session() as s:
        s.add(RouteQueueRow(name=name, kind="agent", active_version=1))
        await s.flush()
        s.add(RouteQueueVersionRow(name=name, version=1, status=status, capability="chat:fast",
                                   steps=steps, deadline_ms=deadline_ms,
                                   max_concurrency=max_concurrency))


async def test_resolve_reads_the_active_version():
    await _store("agent.triage", [{"provider": "groq", "timeout_ms": 1000},
                                  {"provider": "gemini", "timeout_ms": 2000}], max_concurrency=2)
    v = await route_queues.resolve("agent.triage")
    assert v is not None and not v.legacy
    assert [s.provider for s in v.steps] == ["groq", "gemini"] and v.max_concurrency == 2


async def test_resolve_refuses_a_broken_row_and_system_queue_falls_back():
    await _store("agent.bad", [{"provider": "groq", "timeout_ms": 9000},
                               {"provider": "groq", "timeout_ms": 9000}])
    await _store("chat-fast", [{"provider": "groq", "timeout_ms": 50}])
    assert await route_queues.resolve("agent.bad") is None
    assert (await route_queues.resolve("chat-fast")).legacy


async def test_system_queue_with_wrong_stored_capability_falls_back():
    async with get_session() as db:
        db.add(RouteQueueRow(name="chat-fast", kind="system", active_version=1))
        await db.flush()
        db.add(RouteQueueVersionRow(name="chat-fast", version=1, status="active", capability="chat:smart",
                                    steps=[{"provider": "gemini", "timeout_ms": 1000}], deadline_ms=5000))
    queue = await route_queues.resolve("chat-fast", fresh=True)
    assert queue.legacy and queue.version == 0 and queue.capability == "chat:fast"
    assert await route_queues.resolve("no.such.queue") is None


async def test_queue_slot_caps_concurrency():
    v = _three_steps(max_concurrency=1)
    now = time.monotonic()
    async with (route_queues.queue_slot(v, now) as first,
                route_queues.queue_slot(v, now + 0.3) as second):
        assert first is True and second is False
    async with route_queues.queue_slot(v, time.monotonic()) as again:
        assert again is True


async def test_submit_checks_queue_capability_and_model(monkeypatch):
    from aibroker.routes.proxy import _queue_capability

    await _store("agent.triage", [{"provider": "groq", "timeout_ms": 1000}])
    assert await _queue_capability("agent.triage", None, None) == "chat:fast"
    assert await _queue_capability("agent.triage", "chat:smart", None) == "chat:fast"
    assert await _queue_capability("chat-smart", None, None) == "chat:smart"
    for args, code in [(("nope", None, None), 404), (("chat-smart", "chat:fast", None), 400),
                       (("agent.triage", None, "gemini-3.1-flash-lite"), 400)]:
        with pytest.raises(HTTPException) as e:
            await _queue_capability(*args)
        assert e.value.status_code == code


# ─── HTTP: submit with ?queue= and read `route` back ────────────────────────


async def test_http_submit_on_queue_stores_it_and_poll_returns_route():
    from fastapi.testclient import TestClient

    from aibroker.db.models import DeepJobRow
    from aibroker.main import app
    from tests.test_routes_proxy import _make_project

    await _store("agent.triage", [{"provider": "groq", "timeout_ms": 1000}])
    key, _ = await _make_project(["llm:chat"])
    client = TestClient(app)
    body = {"messages": MSGS, "max_tokens": 64}
    r = client.post("/v1/jobs?queue=agent.triage", headers={"X-Project-Key": key}, json=body)
    assert r.status_code == 202, r.text
    job_id = r.json()["job_id"]
    route = {"queue": "agent.triage", "version": 1, "chosen": {"provider": "groq"},
             "steps": [{"provider": "groq", "model": "m", "ms": 120, "outcome": "ok"}]}
    async with get_session() as s:
        row = await s.get(DeepJobRow, job_id)
        assert row.capability == "chat:fast" and row.request["queue"] == "agent.triage"
        row.status, row.result_text, row.result_meta = "done", "hi", {"route": {
            **route, "plan": {"deadline_ms": 1000, "steps": []}, "skipped_steps": [],
        }}
    polled = client.get(f"/v1/jobs/{job_id}", headers={"X-Project-Key": key}).json()
    assert polled["route"] == route
    gone = client.post("/v1/jobs?queue=nope", headers={"X-Project-Key": key}, json=body)
    assert gone.status_code == 404
    assert gone.json() == {"detail": "unknown route queue 'nope'",
                           "error": {"type": "queue_absent", "stage": "before_job"}}
    plain = client.post("/v1/jobs", headers={"X-Project-Key": key},
                        json={**body, "messages": [{"role": "user", "content": "other"}]})
    assert plain.status_code == 202
    async with get_session() as s:
        row = await s.get(DeepJobRow, plain.json()["job_id"])
        assert row.capability == "chat:fast" and "queue" not in row.request


async def test_queue_readiness_checks_project_and_subscription_without_starting_jobs(monkeypatch):
    from fastapi.testclient import TestClient

    from aibroker.config import get_settings
    from aibroker.db.models import DeepJobRow
    from aibroker.main import app
    from aibroker.routes import proxy
    from aibroker.services import subscription_chain
    from tests.test_routes_proxy import _make_project

    steps = [{"provider": "codex-sub", "model": "codex-sub/gpt-6.1-terra", "timeout_ms": 20000},
             {"provider": "claude-sub", "model": "claude-sub/claude-haiku-5-5", "timeout_ms": 8000,
              "follow_latest": True},
             {"provider": "gemini", "tier": "free", "timeout_ms": 10000}]
    await _store("agent.office", steps, deadline_ms=38000)
    await _store("agent.api", [{"provider": "gemini", "timeout_ms": 1000}])
    client = TestClient(app)
    key, _ = await _make_project(["llm:chat", "llm:agent"])
    headers = {"X-Project-Key": key}
    path = "/v1/queues/agent.office/readiness?require_subscription=true"
    settings = get_settings()

    assert client.get(path).status_code == 401
    monkeypatch.setattr(settings, "ROUTE_QUEUES_ENABLED", False)
    assert client.get(path, headers=headers).json()["reason"] == "queues_off"
    monkeypatch.setattr(settings, "ROUTE_QUEUES_ENABLED", True)
    assert client.get("/v1/queues/unknown/readiness", headers=headers).json()["reason"] == "queue_inactive"
    assert client.get("/v1/queues/agent.api/readiness?require_subscription=true", headers=headers).json() == {
        "ready": False, "reason": "subscription_required", "queue": "agent.api", "version": 1,
        "no_paid": False, "key_tier": None,
    }
    monkeypatch.setattr(proxy, "project_allowed", lambda _: False)
    assert client.get(path, headers=headers).json()["reason"] == "subscription_project_not_allowed"
    monkeypatch.setattr(proxy, "project_allowed", lambda _: True)
    monkeypatch.setattr(subscription_chain, "project_allowed", lambda _: True)
    monkeypatch.setattr(settings, "AGENT_SUBSCRIPTION_VERIFIED_MODELS", json.dumps({
        "codex-sub": ["gpt-6.1-terra"], "claude-sub": ["claude-haiku-5-5"],
    }))
    monkeypatch.setattr(subscription_chain, "policy_for",
                        lambda _: SimpleNamespace(ordered_accounts=lambda _: ("owner",)))
    monkeypatch.setattr(subscription_chain, "policy_violation", lambda *_: None)
    monkeypatch.setattr(settings, "AGENT_SUBSCRIPTION_CODEX_ENABLED", False)
    monkeypatch.setattr(settings, "AGENT_PAID_CONTINUATION_VERIFIED_OFF", False)
    assert client.get(path, headers=headers).json()["reason"] == "subscription_not_configured"
    monkeypatch.setattr(settings, "AGENT_SUBSCRIPTION_CODEX_ENABLED", True)
    monkeypatch.setattr(settings, "AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF", True)
    assert client.get(path, headers=headers).json() == {
        "ready": True, "reason": "ready", "queue": "agent.office", "version": 1,
        "no_paid": False, "key_tier": None,
    }
    assert client.get(path + "&no_paid=true", headers=headers).json()["no_paid"] is True
    monkeypatch.setattr(settings, "AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF", False)
    assert client.get(path, headers=headers).json()["reason"] == "subscription_not_configured"
    monkeypatch.setattr(settings, "AGENT_PAID_CONTINUATION_VERIFIED_OFF", True)
    assert client.get(path, headers=headers).json()["ready"] is True

    async def db_unavailable(*args, **kwargs):
        raise route_queues.QueueUnavailable("fixture")

    monkeypatch.setattr(route_queues, "resolve", db_unavailable)
    assert client.get(path, headers=headers).status_code == 503
    async with get_session() as db:
        assert not (await db.execute(select(DeepJobRow.id))).first()


async def test_queue_readiness_follows_the_same_family_as_dispatch(monkeypatch):
    from fastapi.testclient import TestClient

    from aibroker.main import app
    from aibroker.routes import proxy
    from aibroker.services import subscription_chain
    from tests.test_routes_proxy import _make_project

    pin, latest = "codex-sub/gpt-6.1-terra", "codex-sub/gpt-6.2-terra"
    await _store("agent.office", [
        {"provider": "codex-sub", "model": pin, "follow_latest": True, "timeout_ms": 20000},
        {"provider": "gemini", "tier": "free", "timeout_ms": 10000},
    ], deadline_ms=30000)
    client = TestClient(app)
    key, _ = await _make_project(["llm:chat", "llm:agent"])
    monkeypatch.setattr(proxy, "project_allowed", lambda _: True)

    async def proven_models(_project, _steps):
        return {latest: {"owner"}}

    monkeypatch.setattr(subscription_chain, "queue_model_proofs", proven_models)
    monkeypatch.setattr(subscription_chain, "verified_subscription_ids", frozenset)
    monkeypatch.setattr(subscription_chain, "route_configured",
                        lambda _, model, accounts: model == latest and accounts == {"owner"})

    response = client.get("/v1/queues/agent.office/readiness?require_subscription=true",
                          headers={"X-Project-Key": key})
    assert response.json() == {"ready": True, "reason": "ready", "queue": "agent.office", "version": 1,
                               "no_paid": False, "key_tier": None}


# ─── edge branches ──────────────────────────────────────────────────────────


def test_rules_report_every_header_problem():
    v = _three_steps(name="Bad Name", kind="other", steps=(), data_policy="x", deadline_ms=0,
                     max_concurrency=0)
    found = " | ".join(problems(v))
    for part in ("name:", "kind must", "1..6 steps", "data_policy", "deadline_ms must",
                 "max_concurrency"):
        assert part in found
    assert "capability must" in problems(_three_steps(capability="chat:deep"))[0]
    tiers = problems(_three_steps(steps=(QueueStep("groq", tier="gold", timeout_ms=500),),
                                  json_required=True))
    assert any("tier must" in p for p in tiers)


async def test_queue_steps_skip_what_the_request_cannot_use(monkeypatch):
    monkeypatch.setattr(svc, "TOOL_PROVIDERS", frozenset({"gemini"}))
    queue = _three_steps(steps=(QueueStep("groq", timeout_ms=500),
                                QueueStep("gemini", tier="free", timeout_ms=500)))
    trace: list[dict] = []
    steps = await svc._queue_steps(queue, tools=[{"type": "function"}], media=frozenset(),
                                   response_format=None, est_tokens=10, paid_only=True,
                                   free_only=False, trace=trace)
    assert steps == []
    assert [t["outcome"] for t in trace] == ["skipped:tools", "skipped:tier"]


class _FakeRedis:
    """Runs the two lease scripts with their semantics (sorted set of holder -> expiry ms)."""

    def __init__(self):
        self.now_ms = 1_000_000
        self.sets: dict[str, dict[str, int]] = {}

    async def eval(self, script, numkeys, key, *args):
        from aibroker.routing import shared_state

        leases = self.sets.setdefault(key, {})
        if script == shared_state._LEASE_RELEASE:
            return 1 if leases.pop(args[0], None) is not None else 0
        assert script == shared_state._LEASE_ACQUIRE
        limit, ttl, holder = int(args[0]), int(args[1]), args[2]
        for h in [h for h, exp in leases.items() if exp <= self.now_ms]:
            del leases[h]
        if holder not in leases and len(leases) >= limit:
            return 0
        leases[holder] = self.now_ms + ttl
        return 1


async def test_shared_leases_are_per_holder_and_expire_on_their_own(monkeypatch):
    from aibroker.routing import shared_state

    fake = _FakeRedis()
    monkeypatch.setattr(shared_state, "_get_client", lambda: fake)
    assert await shared_state.lease_acquire("k", 1, "a", 1000) is True
    assert await shared_state.lease_acquire("k", 1, "b", 1000) is False
    fake.now_ms += 1500                       # a died holding its lease: it expires alone
    assert await shared_state.lease_acquire("k", 1, "b", 1000) is True
    await shared_state.lease_release("k", "a")   # a's late release must not free b's slot
    assert await shared_state.lease_acquire("k", 1, "c", 1000) is False
    await shared_state.lease_release("k", "b")
    assert await shared_state.lease_acquire("k", 1, "c", 1000) is True


async def test_lost_redis_falls_back_to_process_leases(monkeypatch):
    from aibroker.routing import shared_state

    class _Down:
        async def eval(self, *a):
            raise ConnectionError("redis gone")

    monkeypatch.setattr(shared_state, "_get_client", lambda: _Down())
    monkeypatch.setattr(shared_state, "_trip", lambda e: None)
    assert await shared_state.lease_acquire("k", 1, "a", 1000) is None
    v = _three_steps(name="agent.lost-redis", max_concurrency=1)
    now = time.monotonic()
    async with (route_queues.queue_slot(v, now + 1) as first,
                route_queues.queue_slot(v, now) as second):
        assert first is True and second is False
    assert route_queues._local_leases["agent.lost-redis"] == {}


async def test_job_queue_resolves_the_queue_of_a_job(monkeypatch):
    from aibroker.services import job_queue

    row = SimpleNamespace(capability="chat:smart")
    queue, error = await job_queue._job_queue_version(row, {})
    assert queue.name == "chat-smart" and error is None
    assert (await job_queue._job_queue_version(row, {"queue": "nope"}))[1] == \
        "unknown route queue 'nope'"
    monkeypatch.setenv("ROUTE_QUEUES_ENABLED", "false")
    from aibroker.config import get_settings
    get_settings.cache_clear()
    try:
        assert "switched off" in (await job_queue._job_queue_version(row, {"queue": "x"}))[1]
        assert (await route_queues.for_capability("chat:fast")).legacy
    finally:
        monkeypatch.delenv("ROUTE_QUEUES_ENABLED")
        get_settings.cache_clear()
    meta = job_queue._route_meta(queue, [], SimpleNamespace(provider="gemini", model="m",
                                                           key_label="k"))
    assert meta == {"queue": "chat-smart", "version": 0, "steps": [],
                    "chosen": {"provider": "gemini", "model": "m", "key_label": "k"}}


# ─── review fixes: project binding, one deadline, flag-off / read-error parity ─


async def test_worker_requeues_when_a_queue_cannot_be_read(monkeypatch):
    from aibroker.services import job_queue

    async def broken(name):
        raise OSError("db down")

    monkeypatch.setattr(route_queues, "_load", broken)
    with pytest.raises(route_queues.QueueUnavailable):
        await job_queue._job_queue_version(SimpleNamespace(capability="chat:fast", project_id=1),
                                           {"queue": "agent.triage"})
    # A system queue never fails: the built-in version (the route capability callers had).
    assert (await route_queues.resolve("chat-fast", fresh=True)).legacy


@pytest.mark.parametrize("mode", ["flag_off", "read_error"])
async def test_capability_route_unchanged_with_flag_off_or_read_error(monkeypatch, mode):
    from aibroker.config import get_settings

    await _store("chat-fast", [{"provider": "gemini", "timeout_ms": 1000}])
    if mode == "flag_off":
        monkeypatch.setenv("ROUTE_QUEUES_ENABLED", "false")
        get_settings.cache_clear()
    else:
        async def broken(name):
            raise OSError("db down")
        monkeypatch.setattr(route_queues, "_load", broken)
    try:
        queue = await route_queues.for_capability("chat:fast")
        assert queue.legacy and queue.version == 0
        assert [s.provider for s in queue.steps] == chain_for("chat:fast")
    finally:
        get_settings.cache_clear()


async def test_slot_wait_and_walk_share_one_deadline(monkeypatch):
    """Overload: the only slot is busy for 0.6 s of a 1 s deadline; the walk then gets the
    remaining ~0.4 s, not a fresh second — the job ends by the queue's deadline."""
    from aibroker.services import job_queue

    seen: dict = {}

    async def fake_run_chat(**kw):
        seen["left"] = kw["deadline_at"] - time.monotonic()
        await asyncio.sleep(max(0.0, kw["deadline_at"] - time.monotonic()))

    monkeypatch.setattr(job_queue, "run_chat", fake_run_chat)
    v = _three_steps(name="agent.busy", max_concurrency=1,
                     steps=(QueueStep("groq", timeout_ms=500), QueueStep("gemini", timeout_ms=500)),
                     deadline_ms=1000)

    async def hog():
        async with route_queues.queue_slot(v, time.monotonic() + 5):
            await asyncio.sleep(0.6)

    hogger = asyncio.create_task(hog())
    await asyncio.sleep(0.05)
    t0 = time.monotonic()
    trace: list[dict] = []
    out = await job_queue._walk_on_queue(v, trace, project=PROJECT, capability="chat:fast")
    elapsed = time.monotonic() - t0
    await hogger
    assert out is None
    assert seen["left"] < 0.5                 # what was left of the ONE deadline
    assert elapsed < 1.0 + 0.3

    # Busy for the whole deadline: no walk at all, the trace says why.
    async def hog_long():
        async with route_queues.queue_slot(v, time.monotonic() + 5):
            await asyncio.sleep(1.5)

    seen.clear()
    hogger = asyncio.create_task(hog_long())
    await asyncio.sleep(0.05)
    trace = []
    assert await job_queue._walk_on_queue(v, trace, project=PROJECT, capability="chat:fast") is None
    await hogger
    assert "left" not in seen and trace[-1]["outcome"] == "queue_busy"


async def test_slot_granted_after_deadline_never_starts_the_walk(monkeypatch):
    from unittest.mock import AsyncMock

    from aibroker.services import job_queue

    now = 4.0

    async def slow_slot_grant(*args):
        nonlocal now
        now = 6.0
        return True

    clock = SimpleNamespace(monotonic=lambda: now)
    run_chat = AsyncMock()
    release = AsyncMock()
    monkeypatch.setattr(job_queue, "time", clock)
    monkeypatch.setattr(route_queues, "time", clock)
    monkeypatch.setattr(route_queues, "_try_take", slow_slot_grant)
    monkeypatch.setattr(route_queues, "_give_back", release)
    monkeypatch.setattr(job_queue, "run_chat", run_chat)
    trace = []
    assert await job_queue._walk_on_queue(
        _office(max_concurrency=1), trace, deadline_at=5.0, project=PROJECT,
    ) is None
    run_chat.assert_not_awaited()
    release.assert_awaited_once()
    assert trace[-1]["outcome"] == "deadline"


def test_a_queue_may_have_six_steps_but_not_seven():
    six = ("groq", "gemini", "cerebras", "sambanova", "openrouter", "cloudflare")
    steps = tuple(QueueStep(p, timeout_ms=500) for p in six)
    assert not any("steps" in p for p in problems(_three_steps(steps=steps, deadline_ms=5000)))
    seven = steps + (QueueStep("zai", timeout_ms=500),)
    assert any("1..6 steps" in p for p in problems(_three_steps(steps=seven, deadline_ms=5000)))
