"""A project reads the OpenCode job it asked for: the gate with the project's REAL policy (docs/opencode-login.md,
"Who may use it"). The name of this file keeps it out of conftest's `_agent_allowlist`, which opens every policy
for `test_agent_*`."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from aibroker.agent import opencode_cli as oc
from aibroker.agent import opencode_qa as qa
from aibroker.agent import policy
from aibroker.agent.account_choices import ACCOUNT_ONLY
from aibroker.agent.constants import OPENCODE_CAPABILITY
from aibroker.agent.project_access import refresh_access
from aibroker.agent.runs import cancel_run
from aibroker.auth import generate_project_key, hash_project_key
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import DeepJobRow, ProjectRow
from aibroker.main import app
from aibroker.services import model_refresh, route_queues, subscription_chain
from tests.test_agent_opencode import cfg, make, signed_in  # noqa: F401 - fixtures
from tests.test_agent_opencode_qa import ANSWER, OPENCODE, QUEUE, _dispatch, _job
from tests.test_queue_subscription_steps import subscriptions  # noqa: F401 - a fixture

OTHER = 11
LABELS = {"task": "review"}
DASHBOARD = {"agent_enabled": True, "agent_models": [ACCOUNT_ONLY], "agent_accounts": ["claude-sub/owner"]}
LEGACY = {"agent_enabled": True, "agent_models": ["claude-sonnet-5-5"], "agent_accounts": ["owner"]}


@pytest.fixture(params=[DASHBOARD, LEGACY, "env"], ids=["accounts", "models", "dashboard-with-obsolete-env"])
async def keys(request, cfg, subscriptions, monkeypatch) -> dict[int, str]:  # noqa: F811
    """Projects 2 and 11 use dashboard grants, including alongside obsolete env settings."""
    s = get_settings()
    for name in ("AGENT_OPENCODE_ENABLED", "ROUTE_QUEUES_ENABLED"):
        monkeypatch.setattr(s, name, True)
    monkeypatch.setattr(subscription_chain, "_account", AsyncMock(return_value="owner"))
    await model_refresh.sync_offered("opencode-sub", {"kimi": None})
    values = request.param
    if values == "env":
        values = dict(LEGACY)
        monkeypatch.setattr(s, "AGENT_ALLOWED_PROJECT_IDS", f"{qa.PROJECT},{OTHER}")
        monkeypatch.setattr(s, "AGENT_PROJECT_POLICY", json.dumps({
            str(p): {"models": ["claude-sonnet-5-5"], "accounts": ["owner"]} for p in (qa.PROJECT, OTHER)}))
    monkeypatch.setattr(route_queues, "resolve", AsyncMock(return_value=QUEUE))
    out = {p: generate_project_key() for p in (qa.PROJECT, OTHER)}
    async with get_session() as db:
        for pid, key in out.items():
            db.add(ProjectRow(id=pid, name=f"p{pid}", project_key_hash=hash_project_key(key),
                              project_key_prefix=key[:12], allowed_scopes=["llm:chat", "llm:agent"],
                              is_active=True, **values))
    await refresh_access()
    # the model list of the project is about Claude and Codex: OpenCode is open to every agent project
    assert policy.policy_violation(qa.PROJECT, "kimi", "owner", OPENCODE_CAPABILITY) is None
    assert policy.policy_violation(qa.PROJECT, "kimi", "other", OPENCODE_CAPABILITY) == "account_not_allowed"
    assert policy.policy_violation(77, "kimi", "owner", OPENCODE_CAPABILITY) == "agent_policy_missing"
    return out


def _client(key: str) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"X-Project-Key": key})


async def _start() -> None:
    assert await _dispatch(901) == OPENCODE
    async with get_session() as s:
        (await s.get(DeepJobRow, 901)).labels = LABELS


async def _reads(client: AsyncClient) -> dict[str, object]:
    """What every read route says about job 901: its status, or the HTTP code of a refusal."""
    out: dict[str, object] = {}
    for name, path in (("job", "/v1/jobs/901"), ("deep", "/v1/deep/901"), ("run", "/v1/agent/runs/901"),
                       ("events", "/v1/agent/runs/901/events")):
        reply = await client.get(path)
        out[name] = reply.json().get("status", 200) if reply.status_code == 200 else reply.status_code
    waited = await client.post("/v1/jobs/wait", json={"ids": [901], "wait": 0})
    out["wait"] = [j["status"] for j in waited.json()["done"]] or waited.json()["pending"] \
        if waited.status_code == 200 else waited.status_code
    listed = (await client.get("/v1/jobs?label.task=review")).json()
    out["list"] = [j["status"] for j in listed["jobs"]]
    out["quiet"] = listed["no_nonterminal_in_filter"]
    return out


async def test_vera_reads_her_review_to_the_end(signed_in, keys, cfg, monkeypatch) -> None:  # noqa: F811
    await signed_in(lines=ANSWER)
    async with _client(keys[qa.PROJECT]) as client:
        await _start()
        waiting = {"job": "pending", "deep": "pending", "events": 200, "wait": [901], "list": ["pending"],
                   "quiet": False}
        seen = await _reads(client)
        assert seen == waiting | {"run": seen["run"]} and seen["run"] != 403
        assert await oc.run_next(cfg)
        assert "fallback_request" not in (await _job(901)).request["client_job"]
        # the model has left the subscription, or the switch is off: what has started stays readable
        await model_refresh.sync_offered("opencode-sub", {"glm-5.3": None})
        for name in ("AGENT_OPENCODE_RUNS_ENABLED", "AGENT_OPENCODE_ENABLED"):
            monkeypatch.setattr(get_settings(), name, False)
            seen = await _reads(client)
            assert seen == {"job": "done", "deep": "done", "run": seen["run"], "events": 200, "wait": ["done"],
                            "list": ["done"], "quiet": True} and seen["run"] != 403
        body = (await client.get("/v1/jobs/901")).json()
    assert json.loads(body["text"])["approved"] is True
    assert body["route"]["chosen"] == {"provider": "opencode-sub", "model": OPENCODE}


async def test_a_review_can_be_cancelled_and_read_after_it(keys) -> None:
    async with _client(keys[qa.PROJECT]) as client:
        await _start()
        assert (await client.post("/v1/jobs/901/cancel")).json()["state"] == "cancelled"
        assert (await client.get("/v1/jobs/901")).json()["status"] == "cancelled"


async def test_nobody_else_reads_it(keys) -> None:
    async with _client(keys[OTHER]) as client:
        await _start()
        assert await _reads(client) == {"job": 404, "deep": 404, "run": 404, "events": 404, "wait": [],
                                        "list": [], "quiet": True}
        assert (await client.post("/v1/jobs/901/cancel")).status_code == 404


async def test_a_project_without_agents_reads_nothing(keys, monkeypatch) -> None:
    await _start()
    await cancel_run(901, qa.PROJECT)
    monkeypatch.setattr(get_settings(), "AGENT_ALLOWED_PROJECT_IDS", "")
    async with get_session() as s:
        (await s.get(ProjectRow, qa.PROJECT)).agent_enabled = False
    await refresh_access()
    async with _client(keys[qa.PROJECT]) as client:
        assert (await client.get("/v1/jobs/901")).status_code == 403
