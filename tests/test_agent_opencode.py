"""One task through the OpenCode CLI: the container's program and the executor with a fake CLI
(docs/opencode-login.md, "Running a task")."""
from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from aibroker.agent import opencode_box as ob
from aibroker.agent import opencode_cli as oc
from aibroker.agent import opencode_login as ol
from aibroker.agent import opencode_runner as runner
from aibroker.agent.account_choices import ACCOUNT_CHOICES, CAPABILITY_PROVIDER
from aibroker.agent.client_tools import submit_result
from aibroker.agent.constants import AGENT_CAPABILITIES, AGENT_SCOPE, OPENCODE_CAPABILITY
from aibroker.agent.executor import ExecConfig, execute_run
from aibroker.agent.lock import session_lock
from aibroker.agent.opencode_tools import ToolServer, clean_tools
from aibroker.agent.quota_reading import store_box_reading, stored_reading
from aibroker.agent.registry import clear_adapters, register_adapter
from aibroker.agent.runs import cancel_run, create_run, list_events
from aibroker.auth import generate_project_key, hash_project_key
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.model_models import BrokerModelRow
from aibroker.db.models import (
    AgentLoginStatusRow,
    AgentRunEventRow,
    AgentRunRow,
    DeepJobRow,
    ProjectRow,
)
from aibroker.providers.subscriptions import subscription_model, subscription_model_verified
from aibroker.routes.provider_opencode import opencode_go_stats
from tests.test_opencode_login import _sign_in, make  # noqa: F401 - `make` is a fixture

SOON = (time.time() + 3600) * 1000
_PID = [9700]


def meter(percent: float = 10, limited: bool = False, resets: float = SOON) -> dict:
    return {"percent": percent, "limited": limited, "resetsAt": resets}


def limits(budgets: list | None = None, **go) -> dict:
    return {"go": {"rolling": meter(), "weekly": meter(20), "monthly": meter(30)} | go,
            "budgets": [{"limit": 0, "coverage": "all"}] if budgets is None else budgets}


def step(cost: object = 0) -> dict:
    return {"type": "step_finish", "part": {"cost": cost, "tokens": {
        "input": 100, "output": 20, "reasoning": 5, "cache": {"read": 7, "write": 3}}}}


def text(value: str) -> dict:
    return {"type": "text", "part": {"text": value}}


TOOL = {"type": "tool_use", "part": {"id": "c1", "tool": "write", "state": {
    "status": "completed", "input": {"path": "out/a.txt"}, "output": "written"}}}
GOOD = [{"type": "step_start"}, text("looking"), TOOL, step(), text("done"), step()]


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_OPENCODE_RUNS_ENABLED", True)
    monkeypatch.setattr(oc, "POLL_S", 0.05)
    clear_adapters()
    register_adapter(OPENCODE_CAPABILITY, oc.OpenCodeCLI)
    yield ExecConfig(workspace_root=str(tmp_path / "ws"), cancel_poll_s=0.05, cancel_grace_s=20, env={})
    clear_adapters()


@pytest.fixture
def signed_in(make, tmp_path, cfg):  # noqa: F811
    """signed_in(plan) -> a Box with a stored login; its CLI follows the plan."""
    async def build(**plan) -> ob.Box:
        make("ok")
        assert (await _sign_in("done")).state == "done"
        (tmp_path / "home" / "plan.json").write_text(json.dumps({"limits": limits(), "lines": GOOD} | plan))
        return make("ok")
    return build


def _last(box: ob.Box) -> runner.Run:
    return next(reversed(box.runs.values()))


async def _submit(**kw) -> int:
    _PID[0] += 1
    plain = generate_project_key()
    async with get_session() as s:
        s.add(ProjectRow(id=_PID[0], name=f"oc_{_PID[0]}", project_key_hash=hash_project_key(plain),
                         project_key_prefix=plain[:12], allowed_scopes=[AGENT_SCOPE], is_active=True, notes=""))
    values = {"wall_timeout_s": 60, "idle_timeout_s": 60, "allowed_tools": [], "model": "kimi"} | kw
    run_id, _ = await create_run(
        project=SimpleNamespace(id=_PID[0]), capability=OPENCODE_CAPABILITY, prompt="say привет",
        task_id="T", account_id="owner", session_id=None, idempotency_key=None, **values)
    return run_id


async def _row(run_id: int) -> tuple[AgentRunRow, DeepJobRow]:
    async with get_session() as s:
        return await s.get(AgentRunRow, run_id), await s.get(DeepJobRow, run_id)


async def _events(run_id: int) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for event in await list_events(run_id):
        out.setdefault(event.type, []).append(event.payload)
    return out


def _calls(tmp_path) -> str:
    path = tmp_path / "home" / "calls.txt"
    return path.read_text(encoding="utf-8") if path.exists() else ""


# ─── the whole path ──────────────────────────────────────────────────────────


async def test_a_task_runs_and_reports_events_usage_files_and_limits(signed_in, cfg, tmp_path) -> None:
    box = await signed_in(files={"out/a.txt": "hello", "big.bin": "x" * 300_000})
    await ol.Driver().read_quota(ol._now())
    before_run = await opencode_go_stats(ol._now())
    assert before_run.last_success_at and before_run.periods[0].models == []
    assert before_run.windows[0].percent_remaining == 90
    run_id = await _submit()
    assert await oc.run_next(cfg) is True
    run, job = await _row(run_id)
    assert (run.outcome, run.billing_mode, job.result_text) == ("completed", "subscription", "done")
    assert (run.usage_input_tokens, run.usage_output_tokens, run.usage_turns) == (200, 50, 2)
    assert _calls(tmp_path) == "run opencode-go/kimi say привет\ndeleted ses_1\n"
    events = await _events(run_id)
    assert events["session.assigned"][0]["session_id"] == "ses_1"
    assert (events["tool.call"][0]["name"], events["tool.result"][0]["ok"]) == ("write", True)
    assert events["billing.attested"][0]["api_provider"] == "opencode-go"
    assert events["model.observed"][0]["model"] == "kimi"
    files = {f["path"]: f for f in events["run.completed"][0]["files"]}
    assert files["out/a.txt"]["size"] == 5 and files["big.bin"].get("content_b64") is None
    async with get_session() as s:
        login = await s.get(AgentLoginStatusRow, ol.ACCOUNT)
    assert [(w["window"], w["percent_used"]) for w in login.quota_reading["windows"]] == [
        ("5h", 10.0), ("week", 20.0), ("month", 30.0)]
    stats = await opencode_go_stats(ol._now())
    assert [(w.window, w.state) for w in stats.windows] == [
        ("5h", "available"), ("week", "available"), ("month", "available")]
    model, = stats.periods[0].models
    assert (model.model, model.calls, model.input_tokens, model.output_tokens, model.cache_read_tokens) == (
        "kimi", 2, 200, 50, 14)
    assert model.cache_write_tokens == 6
    assert stats.subscription_cost_usd is stats.overage_cost_usd is stats.estimated_token_cost_usd is None
    async with get_session() as s:
        s.add_all([
            AgentRunEventRow(run_id=run_id, seq=run.last_seq + 1, ts=ol._now(), type="run.started", payload={}),
            AgentRunEventRow(run_id=run_id, seq=run.last_seq + 2, ts=ol._now(), type="model.observed",
                             payload={"model": "another-model", "kind": "response"}),
        ])
    retried, = (await opencode_go_stats(ol._now())).periods[0].models
    assert retried.model is None and retried.input_tokens == 200
    async with get_session() as s:
        s.add(AgentRunEventRow(run_id=run_id, seq=run.last_seq + 3, ts=ol._now(), type="usage",
                              payload={"source": "cli_reported", "input_tokens": 0, "output_tokens": 10}))
    incomplete, = (await opencode_go_stats(ol._now())).periods[0].models
    assert incomplete.input_tokens is None and incomplete.output_tokens == 60
    stale = await opencode_go_stats(ol._now() + timedelta(hours=2))
    assert stale.last_success_at == stats.last_success_at
    assert all(window.state == "stale" for window in stale.windows)
    missing = oc._usage({"output": 0})
    assert missing.input_tokens is None and missing.output_tokens == 0 and missing.cache_read_tokens is None
    assert not any(box.scratch.iterdir()) and not box.lock.locked()
    assert await oc.run_next(cfg) is False


async def test_quota_box_preserves_the_latest_measurement_for_the_current_login() -> None:
    changed_at = ol._now() - timedelta(minutes=10)
    provider, account = ol.ACCOUNT
    async with get_session() as s:
        s.add(AgentLoginStatusRow(provider=provider, account_id=account, logged_in=True,
                                 checked_at=changed_at, changed_at=changed_at))

    def reply(offset: timedelta, used: float) -> dict:
        measured_at = (changed_at + offset).replace(tzinfo=UTC)
        return {"measured_at": measured_at.isoformat(),
                "windows": [{"window": "5h", "percent_used": used}]}

    # An answer from before the new sign-in must not populate this login's quota.
    assert not await store_box_reading(provider, account, reply(-timedelta(seconds=1), 80))
    async with get_session() as s:
        login = await s.get(AgentLoginStatusRow, ol.ACCOUNT)
        assert login is not None and login.quota_reading is None

    fresh = timedelta(minutes=2)
    assert await store_box_reading(provider, account, reply(fresh, 20))
    # The busy box repeats the original timestamp. Do not replace or refresh that measurement.
    assert not await store_box_reading(provider, account, reply(fresh, 90))
    assert not await store_box_reading(provider, account, reply(timedelta(minutes=1), 70))
    async with get_session() as s:
        login = await s.get(AgentLoginStatusRow, ol.ACCOUNT)
        assert login is not None
        saved = stored_reading(login)
    assert saved is not None
    assert saved.measured_at == changed_at + fresh
    assert saved.windows == [{"window": "5h", "percent_used": 20}]


# ─── only the subscription pays ──────────────────────────────────────────────


@pytest.mark.parametrize("plan", [
    {"limits": None}, {"limits": limits(monthly={"percent": 1})}, {"limits": {"go": limits()["go"]}},
    {"limits": limits(budgets=[{"limit": 5, "coverage": "all"}])},
    {"lines": [text("done"), step(0.01)]}, {"lines": [text("done"), step(None)]}, {"cost": 0.5},
    {"silent_sessions": True},
])
async def test_neither_unknown_limits_nor_a_budget_nor_a_price_stop_a_run(signed_in, cfg, monkeypatch, plan) -> None:
    """The CLI estimates a price also inside the subscription."""
    if plan.get("silent_sessions"):         # the clean-up before the run asks for the same list
        monkeypatch.setattr(runner, "forget_sessions", AsyncMock())
    await signed_in(**{"lines": GOOD, **plan})
    run_id = await _submit()
    await oc.run_next(cfg)
    assert (await _row(run_id))[0].outcome == "completed"


async def test_a_used_up_limit_waits_for_its_reset_and_then_runs(signed_in, cfg, tmp_path) -> None:
    box = await signed_in(limits=limits(weekly=meter(100, True)))
    run_id = await _submit()
    await oc.run_next(cfg)
    waiting = (await _events(run_id))["run.waiting_quota"][0]
    assert waiting["reset_reported"] is True and _calls(tmp_path) == ""
    async with get_session() as s:
        (await s.get(DeepJobRow, run_id)).run_after = None
        for event in await list_events(run_id):
            if event.type == "run.waiting_quota":
                await s.delete(event)
    plan = tmp_path / "home" / "plan.json"
    plan.write_text(json.dumps({"limits": limits(), "lines": GOOD}))
    assert not box.runs
    await oc.run_next(cfg)
    assert (await _row(run_id))[0].outcome == "completed"


@pytest.mark.parametrize("error", [
    {"type": "provider.go-limit"}, {"type": "provider.budget-limit"}, {"type": "x", "status": 402}])
async def test_a_limit_reached_in_the_middle_waits(signed_in, cfg, error) -> None:
    await signed_in(lines=[text("a"), {"type": "error", "error": error}], exit=1)
    run_id = await _submit()
    await oc.run_next(cfg)
    assert "run.waiting_quota" in await _events(run_id) and (await _row(run_id))[0].outcome is None


async def test_an_answer_of_another_provider_fails_the_run(signed_in, cfg) -> None:
    await signed_in(lines=GOOD, provider="opencode")
    run_id = await _submit()
    await oc.run_next(cfg)
    events = await _events(run_id)
    assert "only models of the OpenCode Go" in events["run.failed"][0]["message"]
    assert "model.observed" not in events and "run.completed" not in events


@pytest.mark.parametrize("rest", [[], [{"model": {"id": "kimi"}}]])      # the next page fails, or this one is broken
async def test_another_provider_is_kept_when_the_rest_of_the_record_fails(rest) -> None:
    class Server:
        async def ask(self, _method: str, path: str) -> dict:
            if "cursor=" in path:
                raise runner.Refused("no_answer")
            if "/message" in path:
                return {"data": [{"model": {"providerID": "opencode", "id": "kimi"}}, *rest], "cursor": {"next": "2"}}
            return {"data": [{"id": "s1"}]}

    models: set[tuple[str, str]] = set()
    with pytest.raises(runner.Refused):
        await runner.answered_models(Server(), models, lambda item: True)
    assert models == {("opencode", "kimi")}


async def test_only_go_models_and_no_api_key(signed_in, cfg, tmp_path) -> None:
    box = await signed_in()
    assert await box.respond("POST", "/v1/run", json.dumps(
        {"id": 1, "model": "opencode/kimi", "prompt": "x"}).encode()) == (409, {"error": "provider"})
    run_id = await _submit(model="openai/gpt")
    await oc.run_next(cfg)
    assert (await _events(run_id))["run.failed"][0]["error_class"] == "billing_mode_refused"
    store = box.live / "opencode" / "store.json"
    data = json.loads(store.read_text())
    data[0]["connections"].append({"type": "credential", "id": "k", "label": "k", "method": "key"})
    store.write_text(json.dumps(data))
    run_id = await _submit()
    await oc.run_next(cfg)
    assert "API key" in (await _events(run_id))["run.failed"][0]["message"]
    assert _calls(tmp_path) == ""


# ─── stop, time, loss ────────────────────────────────────────────────────────


async def _until_text(run_id: int) -> None:
    for _ in range(600):
        if "message.delta" in await _events(run_id):
            return
        await asyncio.sleep(0.05)
    raise AssertionError("the task did not start")


async def test_a_cancel_ends_the_cli_and_leaves_nothing(signed_in, cfg, tmp_path) -> None:
    box = await signed_in(lines=[text("a")], hang=True)
    run_id = await _submit()
    lane = asyncio.create_task(oc.run_next(cfg))
    await _until_text(run_id)
    assert (await box.status())["logged_in"] is True            # a run does not hide the account
    with pytest.raises(ob.Refused, match="task_running"):
        await box.start(7)
    async with session_lock(*oc._lane(0)) as second:                # one run in a lane
        assert second is None
    run, _ = await _row(run_id)
    await cancel_run(run_id, run.project_id)
    await asyncio.wait_for(lane, 30)
    assert (await _row(run_id))[0].outcome == "cancelled"
    assert _last(box).over and not box.lock.locked() and "deleted ses_1" in _calls(tmp_path)
    assert not any(box.scratch.iterdir())


async def test_the_wall_time_ends_it(signed_in, cfg) -> None:
    box = await signed_in(lines=[text("a")], hang=True)
    run_id = await _submit(wall_timeout_s=2)
    await oc.run_next(cfg)
    assert (await _row(run_id))[0].outcome == "timed_out" and _last(box).over


async def test_a_restarted_container_fails_the_run_once(signed_in, cfg, make, tmp_path) -> None:  # noqa: F811
    box = await signed_in(lines=[text("a")], hang=True)
    run_id = await _submit()
    lane = asyncio.create_task(oc.run_next(cfg))
    await _until_text(run_id)
    make("ok")                          # a new process remembers nothing
    await asyncio.wait_for(lane, 30)
    failed = (await _events(run_id))["run.failed"]
    assert len(failed) == 1 and failed[0]["error_class"] == "worker_lost"
    assert _calls(tmp_path).count("run ") == 1
    await box.cancel_run(_last(box).id)


@pytest.mark.parametrize(("limit", "value", "plan", "error"), [
    ("LOST_S", 0.1, {}, "abandoned"),
    ("RUN_MAX_S", 0.1, {}, "timeout"),
    ("HOME_LIMIT", 5000, {"home": 10_000}, "disk"),
    ("WORK_LIMIT", 5000, {"files": {"a": "x" * 10_000}}, "workspace"),
])
async def test_the_container_stops_a_run_by_itself(
        signed_in, monkeypatch, tmp_path, limit, value, plan, error) -> None:
    box = await signed_in(lines=[text("a")], hang=True, **plan)
    monkeypatch.setattr(ob, limit, value)
    monkeypatch.setattr(ob, "WATCH_S", 0.1)
    await box.start_run(5, "opencode-go/kimi", "x")
    await asyncio.wait_for(_last(box).task, 40)
    assert _last(box).events[-1]["error"] == error
    assert not any(box.scratch.iterdir())


@pytest.mark.parametrize(("plan", "error"), [
    ({"limits": limits(budgets=[{"limit": 5, "coverage": "all"}])}, None),    # the owner's word decides, not this
    ({"limits": None}, "no_limits"),
    ({"limits": limits(weekly=meter(100, True))}, "limit"),
])
async def test_a_developer_run_needs_known_limits_that_are_not_used_up(signed_in, plan, error) -> None:
    box = await signed_in(**plan)
    await box.start_run(5, "opencode-go/kimi-k3.1-pro", "x", developer=True)
    await asyncio.wait_for(_last(box).task, 40)
    assert _last(box).events[-1]["error"] == error


async def test_a_repeated_request_never_runs_twice_and_events_are_numbered(signed_in, tmp_path) -> None:
    box = await signed_in()
    await box.start_run(5, "opencode-go/kimi", "x")
    await _last(box).task
    await box.start_run(5, "opencode-go/kimi", "x")
    assert _calls(tmp_path).count("run ") == 1
    first = _last(box).poll(0)
    assert _last(box).poll(0) == first and first["events"][-1]["type"] == "end"
    assert _last(box).poll(first["next"]) == {"events": [], "next": first["next"]}
    with pytest.raises(ob.Refused, match="unknown_run"):
        await box.cancel_run(9)


async def test_the_socket_takes_a_long_prompt_only_for_a_task() -> None:
    box = SimpleNamespace(respond=None)
    seen = []

    async def respond(method, path, body):
        seen.append((path, len(body)))
        return 200, {}

    box.respond = respond
    for path in ("/v1/run", "/v1/login"):
        reader = asyncio.StreamReader(limit=4096)
        body = b"x" * 900_000
        reader.feed_data(f"POST {path} HTTP/1.1\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
        reader.feed_eof()

        async def drain():
            pass

        await ob.Box.serve(box, reader, SimpleNamespace(write=lambda data: None, drain=drain, close=lambda: None))
    assert seen == [("/v1/run", 900_000)]


# ─── the list of models ──────────────────────────────────────────────────────


def _offer(name: object, provider: str = "opencode-go", output: str = "text", **kw) -> dict:
    return {"id": name, "providerID": provider, "capabilities": {"output": [output]}, "enabled": True,
            "limit": {"context": 200_000}} | kw


async def _table() -> dict[str, tuple[bool, bool]]:
    async with get_session() as s:
        return {r.id: (r.enabled, r.verified) for r in await s.scalars(
            select(BrokerModelRow).where(BrokerModelRow.provider == "opencode-sub"))}


async def test_the_table_follows_the_list_of_the_subscription(signed_in, cfg, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(runner, "MODELS_PAUSE_S", 0.01)
    paid = [_offer("gpt-paid", "opencode")]
    models = [[], paid, [*paid, _offer("kimi"), _offer("glm-5.3", limit={}), _offer("draw", output="image"),
                         _offer("off", enabled=False), _offer("../x"), _offer(None)]]
    await signed_in(models=models)
    driver = ol.Driver()
    await driver.step()
    assert await _table() == {"opencode-sub/kimi": (True, True), "opencode-sub/glm-5.3": (True, True)}
    spec = subscription_model("opencode-sub/kimi")
    assert spec is not None and "chat:smart" in spec.capabilities and "vision" not in spec.capabilities
    assert subscription_model_verified("opencode-sub/kimi") and subscription_model("claude-sub/claude-sonnet-5-5")
    async with get_session() as s:
        (await s.get(BrokerModelRow, "opencode-sub/kimi")).enabled = False      # the owner's switch
    plan = tmp_path / "home" / "plan.json"
    for offered, expected in (
            ([_offer("kimi")], {"kimi": (False, True), "glm-5.3": (True, False)}),      # glm-5.3 has left
            ([_offer("kimi"), _offer("glm-5.3")], {"kimi": (False, True), "glm-5.3": (True, True)})):
        plan.write_text(json.dumps(json.loads(plan.read_text()) | {"models": [offered]}))
        await driver.step()                 # not before its time
        driver.models_at = 0.0
        await driver.step()
        assert await _table() == {f"opencode-sub/{name}": state for name, state in expected.items()}
        assert not subscription_model_verified("opencode-sub/kimi")


async def test_an_unread_list_changes_nothing(signed_in, cfg, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(runner, "MODELS_PAUSE_S", 0.001)
    await signed_in(models=[[_offer("kimi")]])
    driver = ol.Driver()
    await driver.step()
    plan = tmp_path / "home" / "plan.json"
    for broken in ([], [{"id": "kimi"}], [_offer("gpt-paid", "opencode")]):
        plan.write_text(json.dumps(json.loads(plan.read_text()) | {"models": [broken]}))
        driver.models_at = 0.0
        await driver.step()
        assert driver.models_at and await _table() == {"opencode-sub/kimi": (True, True)}


# ─── off by default, run by the api itself ────────────────────────────────────────


async def test_it_has_its_own_switch_and_no_worker(signed_in, cfg, monkeypatch, tmp_path) -> None:
    assert type(get_settings()).model_fields["AGENT_OPENCODE_RUNS_ENABLED"].default is False
    assert OPENCODE_CAPABILITY not in {*AGENT_CAPABILITIES, *CAPABILITY_PROVIDER}
    assert ol.OPENCODE not in ACCOUNT_CHOICES
    await signed_in()
    monkeypatch.setattr(get_settings(), "AGENT_OPENCODE_RUNS_ENABLED", False)
    run_id = await _submit()
    assert await execute_run(run_id, cfg) == "failed"
    assert (await _events(run_id))["run.failed"][0]["error_class"] == "route_disabled"
    assert _calls(tmp_path) == ""


async def test_the_api_takes_a_plain_prompt_only_when_it_is_on(monkeypatch) -> None:
    from tests.test_agent_runs import _project, _submit

    key, _ = await _project([AGENT_SCOPE])
    body = {"capability": OPENCODE_CAPABILITY, "account_id": "owner", "model": "kimi"}
    assert (await _submit(key, **body)).status_code == 503
    monkeypatch.setattr(get_settings(), "AGENT_OPENCODE_RUNS_ENABLED", True)
    assert (await _submit(key, **body, allowed_tools=["Read"])).status_code == 422
    assert (await _submit(key, **body)).status_code == 202


def test_a_task_gets_no_shell_web_or_foreign_path() -> None:   # `broker_*`: what the client declared
    rules = {}
    for rule in ob.POLICY["permissions"]:       # the last matching rule wins
        rules[rule["action"]] = rule["effect"]
    assert next(iter(rules)) == "*" and rules["*"] == rules["external_directory"] == "deny"
    assert {a for a, effect in rules.items() if effect == "allow"} == {"read", "edit", "glob", "grep", "broker_*"}


# ─── several at once ─────────────────────────────────────────────────────────


async def test_tasks_go_side_by_side_and_do_not_touch_each_other(signed_in, tmp_path) -> None:
    box = await signed_in(lines=[text("a")], hang=True, files={"out/a.txt": "hello"})
    for number in range(ob.RUNS_MAX):
        await box.start_run(number, "opencode-go/kimi", "x")
    with pytest.raises(ob.Refused, match="busy"):
        await box.start_run(9, "opencode-go/kimi", "x")
    for _ in range(600):
        if all(any(e["type"] == "text" for e in run.events) for run in box.runs.values()):
            break
        await asyncio.sleep(0.05)
    folders = {run.folder for run in box.runs.values()}
    assert len(folders) == ob.RUNS_MAX and all((folder / "out" / "a.txt").exists() for folder in folders)
    assert (await box.check())["problem"] is None and (await box.status())["logged_in"] is True
    with pytest.raises(ob.Refused, match="busy"):
        await box.logout()
    await box.cancel_run(0)                     # the others go on, and so does the shared lock of the sign-in
    assert not box.runs[1].over and box.runs[1].folder.exists() and (box.scratch / "state").exists()
    await asyncio.gather(box.cancel_run(1), box.cancel_run(2))
    assert not any(box.scratch.iterdir()) and box.account is None
    assert _calls(tmp_path).count("run ") == ob.RUNS_MAX


async def test_only_the_oldest_finished_tasks_are_forgotten(signed_in, monkeypatch) -> None:
    box = await signed_in()
    monkeypatch.setattr(ob, "RUNS_KEPT", 1)
    for number in (1, 2, 3):
        await box.start_run(number, "opencode-go/kimi", "x")
        await _last(box).task
    assert list(box.runs) == [2, 3]


async def test_a_task_reads_and_deletes_only_its_own_sessions() -> None:
    deleted = []

    class Server:
        async def ask(self, method: str, path: str) -> dict:
            if method == "DELETE":
                deleted.append(path.rsplit("/", 1)[1])
            return {"data": [{"id": "s1"}, {"id": "s2", "title": "run 2"}, {"id": "s3", "title": "run 30"}]}

    run = runner.Run(2, "opencode-go/kimi", "x", session="s1")
    await runner.forget_sessions(Server(), run.owns)
    assert deleted == ["s1", "s2"]


async def test_the_lanes_run_at_the_same_time(signed_in, cfg, tmp_path) -> None:
    box = await signed_in(lines=[text("a")], hang=True)
    ids, lanes = [], []
    for lane in (0, 1):         # one after the other: SQLite has no SKIP LOCKED for two claims at once
        ids.append(await _submit())
        lanes.append(asyncio.create_task(oc.run_next(cfg, lane)))
        await _until_text(ids[-1])
    assert len(box._running()) == 2
    for run_id in ids:
        await cancel_run(run_id, (await _row(run_id))[0].project_id)
    await asyncio.wait_for(asyncio.gather(*lanes), 40)
    assert [(await _row(run_id))[0].outcome for run_id in ids] == ["cancelled"] * 2


# ─── the client's tools ──────────────────────────────────────────────────────


def _tool(name: str, **properties) -> dict:
    return {"type": "function", "function": {"name": name, "description": name, "parameters": {
        "type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}}}


CATALOG = [_tool("catalog_search"), _tool("lookup", id={"type": "integer"})]


# Usage comes after the calls here: SQLite has no row locks, so the two writes may not meet. That they
# may meet is tested on Postgres (test_agent_client_tools.py).
async def _with_tools(monkeypatch, choice: object = "required", terminal: tuple = ()) -> int:
    monkeypatch.setattr("aibroker.agent.executor.subscription_tools_accepted", lambda model, project: True)
    monkeypatch.setattr(oc, "TOOL_S", 0.05)
    run_id = await _submit()
    async with get_session() as s:
        job = await s.get(DeepJobRow, run_id)
        job.request = {**job.request, "client_job": {"tools": CATALOG, "tool_choice": choice, "provider": "opencode-sub",
                                                     "model": "opencode-sub/kimi", "terminal_tools": list(terminal)}}
    return run_id


async def _give(run_id: int, content: str, **kw) -> str:
    """The client's answer to the call that waits now -> the tool's name."""
    for _ in range(600):
        run, job = await _row(run_id)
        call = (job.result_meta or {}).get("client_tool")
        if call and call["state"] == "waiting":
            await submit_result(run_id, run.project_id, call["call_id"], kw.pop("ok", True), content, **kw)
            return call["name"]
        await asyncio.sleep(0.05)
    raise AssertionError("no tool call")


async def test_the_model_uses_the_tools_of_the_client(signed_in, cfg, monkeypatch, tmp_path) -> None:
    box = await signed_in(lines=[text("looking")], after=[step()], calls=[["catalog_search", {}], ["lookup", {"id": 7}]])
    run_id = await _with_tools(monkeypatch)
    lane = asyncio.create_task(oc.run_next(cfg))
    assert {await _give(run_id, "flat 1"), await _give(run_id, "none", ok=False)} == {"catalog_search", "lookup"}
    await asyncio.wait_for(lane, 30)
    run, job = await _row(run_id)
    assert run.outcome == "completed" and "looking" not in job.result_text
    assert sorted(line.split(": ")[1] for line in job.result_text.splitlines()) == ["flat 1 False", "none True"]
    calls = _calls(tmp_path)
    assert "Call at least one of the broker tools" in calls and "tools catalog_search,lookup" in calls
    events = await _events(run_id)
    assert len(events["tool.call"]) == 2 and "SECRET" not in json.dumps(events)
    assert not any(box.scratch.iterdir())


async def test_wrong_arguments_go_back_to_the_model(signed_in, cfg, monkeypatch) -> None:
    await signed_in(lines=[], after=[step()], calls=[["lookup", {"id": "x"}]])
    run_id = await _with_tools(monkeypatch, "auto")
    await asyncio.wait_for(oc.run_next(cfg), 30)
    run, job = await _row(run_id)
    assert run.outcome == "completed" and "Tool arguments rejected" in job.result_text
    assert (await _events(run_id))["tool.result"][0]["ok"] is False


@pytest.mark.parametrize(("calls", "message"), [
    ([], "required client tool was not called"), ([["other", {}]], "outside the declared schema")])
async def test_a_broken_exchange_fails_the_run(signed_in, cfg, monkeypatch, calls, message) -> None:
    await signed_in(lines=[text("a")], after=[step()], calls=calls)
    run_id = await _with_tools(monkeypatch)
    await asyncio.wait_for(oc.run_next(cfg), 30)
    failed = (await _events(run_id))["run.failed"][0]
    assert failed["error_class"] == "client_tool_protocol" and message in failed["message"]


async def test_a_terminal_result_ends_the_turn(signed_in, cfg, monkeypatch) -> None:
    await signed_in(lines=[text("a")], after=[step()], calls=[["catalog_search", {}]])
    run_id = await _with_tools(monkeypatch, terminal=("catalog_search",))
    lane = asyncio.create_task(oc.run_next(cfg))
    await _give(run_id, "done", terminal=True)
    await asyncio.wait_for(lane, 30)
    run, job = await _row(run_id)
    assert (run.outcome, job.result_text or "") == ("completed", "")


async def test_a_cancel_while_the_client_thinks(signed_in, cfg, monkeypatch) -> None:
    box = await signed_in(lines=[], after=[step()], calls=[["catalog_search", {}]])
    run_id = await _with_tools(monkeypatch)
    lane = asyncio.create_task(oc.run_next(cfg))
    for _ in range(600):
        if "tool.call" in await _events(run_id):
            break
        await asyncio.sleep(0.05)
    await cancel_run(run_id, (await _row(run_id))[0].project_id)
    await asyncio.wait_for(lane, 40)
    assert (await _row(run_id))[0].outcome == "cancelled" and not any(box.scratch.iterdir())


async def test_the_tool_server_answers_only_its_own_run() -> None:
    tools = [{"name": "a", "description": "a", "inputSchema": {}}]
    async with ToolServer(tools, lambda *_: None) as server:
        url = server.config()["mcp"]["servers"]["broker"]["url"]
        port = int(url.split(":")[2].split("/")[0])

        async def ask(head: str, body: str = "") -> int:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(f"{head}\r\nContent-Length: {len(body)}\r\n\r\n{body}".encode())
            code = int((await reader.readline()).split()[1])
            writer.close()
            return code

        key = f"Authorization: Bearer {server._token}"
        assert await ask("POST /mcp HTTP/1.1", "{}") == 401
        assert await ask(f"GET /mcp HTTP/1.1\r\n{key}") == 405
        assert await ask(f"POST /mcp HTTP/1.1\r\n{key}", "[]") == 400
        assert await ask(f"POST /mcp HTTP/1.1\r\n{key}", '{"id": 1, "method": "ping"}') == 200
        assert (await server.reply({"id": 1, "method": "x"}))["error"]["code"] == -32601
        assert server.answer(1, "x", False) is False


@pytest.mark.parametrize("tools", [
    {}, [1], [{"name": "a b", "description": "", "inputSchema": {}}], [{"name": "a", "inputSchema": {}}],
    [{"name": "a", "description": "", "inputSchema": {}}] * 2])
def test_only_well_formed_tools_reach_the_cli(tools) -> None:
    with pytest.raises(ValueError):
        clean_tools(tools)
