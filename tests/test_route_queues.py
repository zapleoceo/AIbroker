"""Route queues (T1 §5, part B1): rules, system queues = capability chains, step timeout, route."""
from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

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
    route_queues.clear_cache()
    monkeypatch.setattr("aibroker.services.attempt.has_known_price", lambda m: True)
    yield
    route_queues.clear_cache()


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


def test_rules_refuse_subscription_steps_and_hedging():
    v = _three_steps(steps=(QueueStep("codex-sub", model="codex-sub/x", timeout_ms=1000),),
                     hedge_after_ms=500)
    found = " | ".join(problems(v))
    assert "cannot lead a queue with a deadline under 30000" in found
    assert "not executed by queues yet" in found
    assert "hedge_after_ms" in found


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
    assert await route_queues.resolve("no.such.queue") is None


async def test_queue_slot_caps_concurrency():
    v = _three_steps(max_concurrency=1)
    async with (route_queues.queue_slot(v, wait_s=0) as first,
                route_queues.queue_slot(v, wait_s=0.3) as second):
        assert first is True and second is False
    async with route_queues.queue_slot(v, wait_s=0) as again:
        assert again is True


async def test_submit_checks_queue_capability_and_model(monkeypatch):
    from aibroker.routes.proxy import _queue_capability

    await _store("agent.triage", [{"provider": "groq", "timeout_ms": 1000}])
    assert await _queue_capability("agent.triage", None, None) == "chat:fast"
    assert await _queue_capability("chat-smart", None, None) == "chat:smart"
    for args, code in [(("nope", None, None), 404), (("agent.triage", "chat:smart", None), 400),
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
        row.status, row.result_text, row.result_meta = "done", "hi", {"route": route}
    polled = client.get(f"/v1/jobs/{job_id}", headers={"X-Project-Key": key}).json()
    assert polled["route"] == route
    assert client.post("/v1/jobs?queue=nope", headers={"X-Project-Key": key},
                       json=body).status_code == 404
    plain = client.post("/v1/jobs", headers={"X-Project-Key": key},
                        json={**body, "messages": [{"role": "user", "content": "other"}]})
    assert plain.status_code == 202
    async with get_session() as s:
        row = await s.get(DeepJobRow, plain.json()["job_id"])
        assert row.capability == "chat:fast" and "queue" not in row.request


# ─── edge branches ──────────────────────────────────────────────────────────


def test_rules_report_every_header_problem():
    v = _three_steps(name="Bad Name", kind="other", steps=(), data_policy="x", deadline_ms=0,
                     max_concurrency=0)
    found = " | ".join(problems(v))
    for part in ("name:", "kind must", "1..5 steps", "data_policy", "deadline_ms must",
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
    def __init__(self):
        self.n = 0

    async def incr(self, key):
        self.n += 1
        return self.n

    async def expire(self, key, ttl):
        return True

    async def decr(self, key):
        self.n -= 1
        return self.n

    async def set(self, key, value):
        self.n = value


async def test_shared_slots_through_redis(monkeypatch):
    from aibroker.routing import shared_state

    fake = _FakeRedis()
    monkeypatch.setattr(shared_state, "_get_client", lambda: fake)
    assert await shared_state.slot_acquire("k", 1, 10) is True
    assert await shared_state.slot_acquire("k", 1, 10) is False
    await shared_state.slot_release("k")
    await shared_state.slot_release("k")
    assert fake.n == 0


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
