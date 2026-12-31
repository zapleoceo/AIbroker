"""The Claude executor switch: which login serves what, when the container may claim, and its compose file.
Everything here is off by default; tests/test_agent_executor_profile.py covers that state."""
from __future__ import annotations

import contextlib
import json
import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from httpx import ASGITransport, AsyncClient
from sqlalchemy import insert

from aibroker.agent import claude_executor, db_role, worker
from aibroker.agent import events as ev
from aibroker.agent.accounts import excluded_accounts, pick_account
from aibroker.agent.constants import AGENT_SCOPE
from aibroker.agent.executor import ExecConfig, execute_run
from aibroker.agent.executor_profile import (
    ExecutorProfileRefused,
    check_executor_submit,
    claude_account_problem,
    executor_profile_config,
    reserved_run_problem,
    uses_agent_git,
)
from aibroker.agent.fake import FakeAgentCLI
from aibroker.agent.git_client import GitServiceDown
from aibroker.agent.registry import clear_adapters, register_adapter
from aibroker.agent.runs import append_event, create_run, list_events
from aibroker.auth import generate_project_key, hash_project_key
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AgentRunRow, DeepJobRow, ProjectRow
from aibroker.main import app
from aibroker.routes import agent as agent_routes
from aibroker.services import subscription_chain

ROOT = Path(__file__).resolve().parent.parent
BASE = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
CODEX_FILE = yaml.safe_load((ROOT / "docker-compose.executor.yml").read_text(encoding="utf-8"))
CLAUDE_TEXT = (ROOT / "docker-compose.executor-claude.yml").read_text(encoding="utf-8")
CLAUDE_FILE = yaml.safe_load(CLAUDE_TEXT)
_PID = [19300]


@pytest.fixture
def switched_on(monkeypatch, tmp_path):
    s = get_settings()
    for name, value in {
            "AGENT_EXECUTOR_ALLOW_FILE_REMOTES": True,
            "AGENT_EXECUTOR_CLAUDE_PROJECT": "muai", "AGENT_SUBSCRIPTION_CODEX_ENABLED": True,
            "AGENT_EXECUTOR_WORKSPACE_ROOT": str(tmp_path / "exec"),
            "AGENT_EXECUTOR_CREDENTIALS_DIR": str(tmp_path / "keys"),
            "AGENT_EXECUTOR_REPOS": json.dumps({
                "muai": {"url": "file:///o/muai.git", "project_ids": [7]},
                "aibroker": {"url": "file:///o/aibroker.git", "project_ids": [7]}}),
    }.items():
        monkeypatch.setattr(s, name, value)
    monkeypatch.setitem(claude_executor._STATE, "problem", "not checked")
    clear_adapters()
    yield s
    clear_adapters()


@pytest.fixture
def claude2(switched_on, monkeypatch):
    """This process is the worker of claude-2."""
    monkeypatch.setattr(switched_on, "AGENT_ACCOUNT_ID", "claude-2")
    monkeypatch.setattr(switched_on, "AGENT_WORKER_CAPABILITIES", "agent:claude")
    return switched_on


async def _project() -> tuple[dict[str, str], int]:
    _PID[0] += 1
    plain, pid = generate_project_key(), _PID[0]
    async with get_session() as db:
        await db.execute(insert(ProjectRow).values(
            id=pid, name=f"ce_{pid}", project_key_hash=hash_project_key(plain),
            project_key_prefix=plain[:12], allowed_scopes=[AGENT_SCOPE], is_active=True, notes=""))
    s = get_settings()
    repos = json.loads(s.AGENT_EXECUTOR_REPOS)
    for spec in repos.values():
        spec["project_ids"].append(pid)
    s.AGENT_EXECUTOR_REPOS = json.dumps(repos)
    return {"X-Project-Key": plain}, pid


async def _queued(pid: int, account: str, key: str | None = None, status: str = "pending", suffix: str = "") -> int:
    rid, created = await create_run(
        project=SimpleNamespace(id=pid, total_request_cap=None), capability="agent:claude",
        prompt=f"{account} {key} {status} {suffix}", task_id="T", account_id=account, session_id=None,
        idempotency_key=None, wall_timeout_s=30, idle_timeout_s=30, allowed_tools=[], executor_project_key=key)
    assert created            # an identical unfinished run would be returned instead of a second one
    async with get_session() as s:
        (await s.get(DeepJobRow, rid)).status = status
    return rid


# --- which login serves what -----------------------------------------------------


def test_with_the_setting_off_no_login_is_reserved():
    assert get_settings().AGENT_EXECUTOR_CLAUDE_PROJECT == "" and excluded_accounts() == frozenset()
    assert reserved_run_problem("claude-2", None) is None
    assert claude_account_problem("agent:claude", "claude-2", "ephemeral") is None
    assert not executor_profile_config().allows("agent:claude")
    assert not claude_executor.is_claude_executor_worker()
    assert not uses_agent_git("agent:codex") and uses_agent_git("agent:claude")


async def test_ordinary_runs_go_to_owner_even_while_it_is_paused(switched_on, monkeypatch):
    async def paused(*_a, **_k):
        raise AssertionError("one candidate: its pause does not matter, the run waits on it")

    monkeypatch.setattr("aibroker.agent.accounts.quota_resets", paused)
    assert excluded_accounts() == {"claude-2"}
    assert await pick_account(("claude-2", "owner"), "agent:claude") == "owner"
    assert await pick_account(("claude-2",), "agent:claude") is None


@pytest.mark.parametrize("accounts, usable", [(("claude-2",), False), (("claude-2", "owner"), True)])
def test_a_project_with_only_the_reserved_login_has_no_claude_route(switched_on, monkeypatch, accounts, usable):
    monkeypatch.setattr(subscription_chain, "_route_problem", lambda *_a, **_k: None)
    monkeypatch.setattr(subscription_chain, "_billing_gate", lambda *_a: None)
    monkeypatch.setattr(subscription_chain, "_policy_allows", lambda *_a: True)
    monkeypatch.setattr(subscription_chain, "policy_for",
                        lambda _p: SimpleNamespace(ordered_accounts=lambda _c: accounts))
    assert subscription_chain.route_configured(SimpleNamespace(id=1), "claude-sub/m") is usable


def test_the_login_and_the_project_belong_together(switched_on):
    assert reserved_run_problem("claude-2", "muai") is None and reserved_run_problem("owner", None) is None
    for account, key in (("claude-2", None), ("claude-2", "aibroker"), ("owner", "muai")):
        assert "reserved" in reserved_run_problem(account, key)
    cfg = executor_profile_config()
    assert check_executor_submit(cfg, 7, "agent:claude", "muai", []) == list(cfg.allowed_tools)
    for key in ("aibroker", "muai"):      # Codex may serve the Claude project too
        assert check_executor_submit(cfg, 7, "agent:codex", key, []) == []
    with pytest.raises(ExecutorProfileRefused, match="not served") as refused:
        check_executor_submit(cfg, 7, "agent:claude", "aibroker", [])
    assert refused.value.status == 422


def test_a_claude_project_without_a_repo_enables_nothing_but_keeps_the_login_reserved(switched_on, monkeypatch):
    monkeypatch.setattr(switched_on, "AGENT_EXECUTOR_CLAUDE_PROJECT", "typo")
    assert not executor_profile_config().enabled_for("agent:claude")
    assert excluded_accounts() == {"claude-2"}


# --- the API ------------------------------------------------------------------------


@pytest.mark.parametrize("ready", [False, True])
async def test_capacity_and_submit_follow_the_containers_checks(switched_on, monkeypatch, ready):
    async def is_ready():
        return ready

    monkeypatch.setattr(agent_routes, "claude_executor_ready", is_ready)
    headers, _ = await _project()
    body = {"capability": "agent:claude", "prompt": "p", "task_id": "T", "account_id": "claude-2",
            "profile": "agent-executor", "project_key": "muai"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        async def capacity(capability):
            return (await c.get("/v1/agent/executor/capacity", params={"capability": capability},
                                headers=headers)).json()

        claude, codex = await capacity("agent:claude"), await capacity("agent:codex")
        assert (claude["enabled"], claude["free"], claude["projects"]) == (ready, int(ready), ["muai"])
        assert codex["enabled"] and codex["projects"] == ["aibroker", "muai"]
        for change, code in (({"account_id": "owner"}, 422), ({"project_key": "aibroker"}, 422),
                             ({"profile": "ephemeral", "project_key": None}, 503)):
            assert (await c.post("/v1/agent/runs", json=body | change, headers=headers)).status_code == code
        submitted = await c.post("/v1/agent/runs", json=body, headers=headers)
        assert submitted.status_code == (202 if ready else 503)


async def test_a_repeated_submit_finds_its_run_while_agent_git_is_away(switched_on, monkeypatch):
    ready = [True]

    async def is_ready():
        return ready[0]

    monkeypatch.setattr(agent_routes, "claude_executor_ready", is_ready)
    headers, _ = await _project()
    body = {"capability": "agent:claude", "prompt": "p", "task_id": "T", "account_id": "claude-2",
            "profile": "agent-executor", "project_key": "muai", "idempotency_key": "k1"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        async def submit(**change):
            return await c.post("/v1/agent/runs", json=body | change, headers=headers)

        first = await submit()
        assert first.status_code == 202 and not first.json()["deduplicated"]
        rid = first.json()["run_id"]

        async def finds_its_run():
            again = await submit()
            return again.status_code == 202 and again.json()["deduplicated"] and again.json()["run_id"] == rid

        ready[0] = False
        assert await finds_its_run()
        assert (await submit(prompt="other")).status_code == 409             # the key's run is another one
        await append_event(rid, ev.RunCancelled())
        assert await finds_its_run()
        assert (await submit(idempotency_key="k2")).status_code == 503       # a new run is not taken
        ready[0] = True
        assert (await submit(idempotency_key="k2")).status_code == 202
        assert await finds_its_run()                                         # though k2 holds the project


# --- the worker -----------------------------------------------------------------------


async def test_the_container_claims_only_its_projects_runs_and_only_when_open(claude2, monkeypatch):
    _, pid = await _project()
    await _queued(pid, "claude-2")
    wanted = await _queued(pid, "claude-2", "muai")
    assert await worker.claim_agent_runs("agent:claude", 5) == []
    monkeypatch.setitem(claude_executor._STATE, "problem", None)
    assert await worker.claim_agent_runs("agent:claude", 5) == [wanted]


async def test_with_the_setting_off_claude2_claims_ordinary_runs(claude2, monkeypatch):
    monkeypatch.setattr(claude2, "AGENT_EXECUTOR_CLAUDE_PROJECT", "")
    _, pid = await _project()
    rid = await _queued(pid, "claude-2")
    assert await worker.claim_agent_runs("agent:claude", 5) == [rid]


async def test_queued_ordinary_runs_on_the_reserved_login_end_visibly(switched_on):
    _, pid = await _project()
    ordinary, good = await _queued(pid, "claude-2"), await _queued(pid, "claude-2", "muai")
    other = await _queued(pid, "owner")
    running = await _queued(pid, "claude-2", status="running")
    assert await claude_executor.fail_reserved_runs() == 1
    last = (await list_events(ordinary))[-1].payload
    assert last["error_class"] == "account_unavailable" and "reserved" in last["message"]
    async with get_session() as s:
        for rid in (good, other, running):
            assert (await s.get(AgentRunRow, rid)).outcome is None


async def test_an_ordinary_run_never_starts_a_cli_on_the_reserved_login(switched_on, tmp_path):
    _, pid = await _project()
    rid = await _queued(pid, "claude-2", status="running")
    fake = FakeAgentCLI([ev.RunCompleted(final_text="x")])
    register_adapter("agent:claude", lambda: fake)
    assert await execute_run(rid, ExecConfig(workspace_root=str(tmp_path), env={})) == "failed"
    assert (await list_events(rid))[-1].payload["error_class"] == "account_unavailable"
    assert fake.started is None


# --- the isolation checks -----------------------------------------------------------------


async def _no_problem():
    """The container is connected as the worker role."""


@pytest.fixture
def isolated(claude2, monkeypatch, tmp_path):
    monkeypatch.setattr(claude_executor, "database_role_problem", _no_problem)    # not the test database's user
    (tmp_path / "exec").mkdir()
    status = tmp_path / "status"
    status.write_text("Name:\tpython\nCapBnd:\t0000000000000000\nNoNewPrivs:\t1\n")
    monkeypatch.setattr(claude_executor, "PROC_STATUS", status)
    monkeypatch.setattr(claude_executor, "GIT_STORES_ROOT", tmp_path / "stores")
    return tmp_path


def test_an_isolated_container_passes_also_after_runs(isolated):
    assert claude_executor.container_problem() is None
    (isolated / "exec" / "muai").mkdir()
    beside = isolated / "exec" / ".git-store"
    beside.mkdir()
    (beside / "muai.run").write_text("1 a")
    (beside / "muai.git.trash").mkdir()
    (beside / "muai.unsaved").write_text("1")
    (beside / "muai.unsaved-1").mkdir()
    (isolated / "keys").mkdir()                       # an empty mount point of the image is no key
    assert claude_executor.container_problem() is None


@pytest.mark.parametrize("fault, text", [
    ("key", "deploy keys"), ("store", "git stores"), ("own-store", "holds more"), ("project", "holds more"),
    ("caps", "capabilities"), ("privs", "no-new-privileges"), ("unreadable", "cannot be read"),
    ("volume", "volume"), ("unbound", "binds no"), ("tools", "ALLOWED_TOOLS"), ("codex", "capabilities")])
def test_each_missing_boundary_closes_the_container(isolated, claude2, monkeypatch, fault, text):
    if fault == "key":
        (isolated / "keys").mkdir()
        (isolated / "keys" / "muai").write_text("k")
    elif fault == "store":
        (isolated / "stores" / ".git-store").mkdir(parents=True)
    elif fault == "own-store":
        (isolated / "exec" / ".git-store" / "muai.git").mkdir(parents=True)
    elif fault == "project":
        (isolated / "exec" / "aibroker").mkdir()
    elif fault == "caps":
        claude_executor.PROC_STATUS.write_text("CapBnd:\t00000000a80425fb\nNoNewPrivs:\t1\n")
    elif fault == "privs":
        claude_executor.PROC_STATUS.write_text("CapBnd:\t0000000000000000\nNoNewPrivs:\t0\n")
    elif fault == "unreadable":
        claude_executor.PROC_STATUS.unlink()
    elif fault == "volume":
        (isolated / "exec").rmdir()
    elif fault == "unbound":
        monkeypatch.setattr(claude2, "AGENT_EXECUTOR_REPOS", json.dumps({
            "muai": {"url": "file:///o/muai.git", "project_ids": []},
            "aibroker": {"url": "file:///o/a.git", "project_ids": [7]}}))
    elif fault == "tools":
        monkeypatch.setattr(claude2, "AGENT_EXECUTOR_ALLOWED_TOOLS", "Read(**),Bash(*)")
    else:
        monkeypatch.setattr(claude2, "AGENT_WORKER_CAPABILITIES", "agent:claude,agent:codex")
    assert text in claude_executor.container_problem()


async def test_the_claim_opens_and_closes_with_the_checks(isolated, monkeypatch):
    told, down = [], [False]

    async def announce(key):
        if down[0]:
            raise GitServiceDown("agent-git is not reachable")
        told.append(key)

    monkeypatch.setattr(claude_executor, "announce_claude_worker", announce)
    assert not claude_executor.claude_executor_open()
    assert await claude_executor.refresh_isolation() is None
    assert claude_executor.claude_executor_open() and told == ["muai"]
    down[0] = True
    assert "agent-git" in await claude_executor.refresh_isolation()
    assert not claude_executor.claude_executor_open()
    down[0] = False
    (isolated / "exec" / "aibroker").mkdir()
    await claude_executor.refresh_isolation()
    assert told == ["muai"] and not claude_executor.claude_executor_open()   # a faulty container reports nothing


async def test_the_database_owner_never_claims_an_executor_run(isolated, monkeypatch):
    async def announce(_key):
        raise AssertionError("a container with the owner's database URL must not report itself ready")

    async def owner():
        return "the database user is not aibroker_agent (AGENT_DATABASE_URL)"

    monkeypatch.setattr(claude_executor, "announce_claude_worker", announce)
    monkeypatch.setattr(claude_executor, "database_role_problem", owner)
    assert "AGENT_DATABASE_URL" in await claude_executor.refresh_isolation()
    assert not claude_executor.claude_executor_open()


@pytest.mark.parametrize("user, text", [("aibroker_agent", None), ("aibroker", "AGENT_DATABASE_URL"),
                                        (None, "cannot be checked")])
async def test_only_the_worker_role_passes_the_database_check(monkeypatch, user, text):
    class Session:
        async def execute(self, _sql):
            if user is None:
                raise OSError("no route")
            return SimpleNamespace(scalar_one=lambda: user)

    @contextlib.asynccontextmanager
    async def session():
        yield Session()

    monkeypatch.setattr(db_role, "get_session", session)
    problem = await db_role.database_role_problem()
    assert problem is None if text is None else text in problem


# --- compose -------------------------------------------------------------------------------


def _mounts(service: dict) -> dict[str, str]:
    return dict(re.match(r"(.+):(/[^:]+)(?::ro)?$", v).group(2, 1) for v in service.get("volumes", []))


def test_only_agent_git_gets_the_claude_projects_key_and_stores():
    services = CLAUDE_FILE["services"]
    git = _mounts(services["agent-git"])
    assert git["/var/lib/aibroker/git-stores"] == "agent_git_stores"
    assert "AGENT_GIT_CREDENTIALS_HOST_DIR" in git["/run/secrets/aibroker-executor"]
    codex_keys = _mounts(CODEX_FILE["services"]["agent-worker-codex"])["/run/secrets/aibroker-executor"]
    assert codex_keys != git["/run/secrets/aibroker-executor"]
    assert _mounts(services["agent-worker-claude2"]) == {
        "/var/lib/aibroker/executor-workspaces": "agent_claude2_executor",
        "/run/aibroker-agent-git/worker": "agent_git_worker"}
    assert _mounts(services["api"]) == {"/run/aibroker-agent-git/api": "agent_git_api"}
    for name in ("agent-worker", "agent-worker-codex"):
        assert set(services[name]) == {"environment"}
        assert set(services[name]["environment"]) == {"AGENT_EXECUTOR_CLAUDE_PROJECT"}
    assert git["/var/lib/aibroker/run-workspaces/claude"] == "agent_claude2_executor"
    assert not any("auth" in source for source in git.values())            # no model login


def test_agent_git_is_as_locked_down_as_a_worker_and_small():
    git, second = CLAUDE_FILE["services"]["agent-git"], BASE["services"]["agent-worker-claude2"]
    for name in ("read_only", "init", "cap_drop", "security_opt", "networks", "image", "build", "profiles"):
        assert git[name] == second[name], name
    assert "ports" not in git and git["mem_limit"] == "${AGENT_GIT_MEM_LIMIT:-384m}" and git["pids_limit"] == 64
    assert git["command"] == ["python", "-m", "aibroker.agent.git_service"]
    assert "AGENT_WORKER_ENABLED" not in git["environment"]
    for secret in ("TOKEN_SECRET", "ADMIN_KEY", "INTERNAL_SECRET"):
        assert "placeholder" in git["environment"][secret]


def test_the_claude_file_weakens_nothing_and_cannot_be_half_enabled():
    second = CLAUDE_FILE["services"]["agent-worker-claude2"]
    assert set(second) == {"environment", "volumes"}                      # hardening stays the base's
    assert "AGENT_EXECUTOR_CREDENTIALS_DIR" not in second["environment"]
    for service in CLAUDE_FILE["services"].values():
        assert service["environment"]["AGENT_EXECUTOR_CLAUDE_PROJECT"].startswith(
            "${AGENT_EXECUTOR_CLAUDE_PROJECT:-*")
    assert not re.search(r"\$\{\w+:-[^}$]*\{", CLAUDE_TEXT)


def test_both_executor_containers_need_the_worker_role_url():
    """The base file falls back to the owner of the database, a superuser."""
    for name in ("agent-git", "agent-worker-claude2"):
        url = CLAUDE_FILE["services"][name]["environment"]["DATABASE_URL"]
        assert url.startswith("${AGENT_DATABASE_URL:?"), name
    assert "POSTGRES_PASSWORD" not in CLAUDE_TEXT


def test_the_agent_git_healthcheck_is_a_program_that_asks_its_api_socket():
    check = CLAUDE_FILE["services"]["agent-git"]["healthcheck"]["test"]
    assert check[:3] == ["CMD", "python", "-c"] and "$" not in check[3]
    compile(check[3], "healthcheck", "exec")
    assert '"/run/aibroker-agent-git/api/git.sock"' in check[3] and "GET /internal/v1/health " in check[3]


@pytest.mark.parametrize("path", ["/run/aibroker-agent-git/worker", "/run/aibroker-agent-git/api"])
def test_the_base_image_owns_the_private_socket_directories(path):
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert dockerfile.count(path) == 2                                     # made, and set to 0700
    assert "/run/aibroker-agent-git \\\n" in dockerfile.replace("\r\n", "\n")
    assert os.path.basename(path) in ("worker", "api")


def test_all_repositories_are_available_to_the_claude_executor(switched_on, monkeypatch):
    monkeypatch.setattr(switched_on, "AGENT_EXECUTOR_CLAUDE_PROJECT", "*")
    cfg = executor_profile_config()
    for key in cfg.repos:
        assert check_executor_submit(cfg, 7, "agent:claude", key, []) == list(cfg.allowed_tools)
        assert reserved_run_problem("claude-2", key) is None
        assert reserved_run_problem("owner", key) is not None
    assert reserved_run_problem("claude-2", None) is not None
    assert reserved_run_problem("owner", None) is None
    with pytest.raises(ExecutorProfileRefused, match="not allowed"):
        check_executor_submit(cfg, 8, "agent:claude", "muai", [])


def test_the_claude_executor_gets_no_shell(switched_on, monkeypatch):
    """Claude Code has no sandbox here: a shell would read the subscription login and the worker's database URL."""
    from aibroker.agent.adapter import AgentRunSpec
    from aibroker.agent.real_cli import build_claude_argv

    monkeypatch.setattr(switched_on, "AGENT_EXECUTOR_ALLOWED_TOOLS", "Read(**),Bash(*)")
    assert executor_profile_config().allowed_tools == ()      # one refused entry: no tools at all
    spec = AgentRunSpec(1, "agent:claude", "p", "/w", "claude-2",
                        allowed_tools=["Read(**)", "Bash(*)"], executor_project=True)
    with pytest.raises(ValueError, match="allow-list"):
        build_claude_argv(spec)
    for service in ("api", "agent-worker-claude2"):
        assert "Bash" not in CLAUDE_FILE["services"][service]["environment"]["AGENT_EXECUTOR_ALLOWED_TOOLS"]


def test_all_project_container_accepts_slots_but_never_keys_or_stores(isolated, claude2, monkeypatch):
    monkeypatch.setattr(claude2, "AGENT_EXECUTOR_CLAUDE_PROJECT", "*")
    root = isolated / "exec"
    for key in ("muai", "muai.2", "aibroker", "aibroker.3"):
        (root / key).mkdir()
    own = root / ".git-store"
    own.mkdir()
    (own / "muai.2.run").write_text("1 a")
    (own / "aibroker.3.unsaved-1").mkdir()
    assert claude_executor.container_problem() is None
    (own / "muai.2.git").mkdir()
    assert "holds more" in claude_executor.container_problem()


async def test_five_claude_workspaces_are_distinct_and_occupied_slots_are_kept(switched_on, monkeypatch):
    from aibroker.agent import run_workspace
    from aibroker.agent.executor_capacity import executor_capacity

    monkeypatch.setattr(switched_on, "AGENT_EXECUTOR_CLAUDE_PROJECT", "*")
    monkeypatch.setattr(switched_on, "AGENT_CONCURRENCY_CLAUDE", 5)
    monkeypatch.setattr(run_workspace, "_BUSY", {})
    _, pid = await _project()
    workspaces = []
    try:
        for i in range(5):
            rid = await _queued(pid, "claude-2", "muai", status="running", suffix=str(i))
            slot = await run_workspace.free_slot("agent:claude", "muai", rid)
            ws = run_workspace.open_run_workspace("/unused", rid, "muai", slot=slot)
            workspaces.append(ws)
            async with get_session() as s:
                (await s.get(AgentRunRow, rid)).workspace = ws.path
        assert len({ws.path for ws in workspaces}) == 5
        cap = await executor_capacity(executor_profile_config(), "agent:claude", pid)
        assert (cap.in_flight, cap.free, cap.projects) == (5, 0, ["aibroker", "muai"])
        run_workspace.close_run_workspace(workspaces[1])
        assert await run_workspace.free_slot("agent:claude", "muai") == 6
        assert await run_workspace.free_slot("agent:claude", "muai", workspaces[1].run_id) == 2
    finally:
        for ws in workspaces:
            run_workspace.close_run_workspace(ws)


async def test_agent_git_uses_each_runs_validated_slot(switched_on, monkeypatch):
    from aibroker.agent import git_service

    monkeypatch.setattr(switched_on, "AGENT_EXECUTOR_CLAUDE_PROJECT", "*")
    _, pid = await _project()
    rid = await _queued(pid, "claude-2", "aibroker", status="running")
    async with get_session() as s:
        (await s.get(AgentRunRow, rid)).workspace = "/worker/aibroker.3"
    run = await git_service._running(rid)
    assert run.slot == 3
    assert run.staging.name == run.shared.name == "aibroker.3"
    for invalid in ("muai.3", "aibroker.0", "aibroker.03", "aibroker.other"):
        async with get_session() as s:
            (await s.get(AgentRunRow, rid)).workspace = "/worker/" + invalid
        with pytest.raises(git_service._Refused, match="slot"):
            await git_service._running(rid)


def test_all_projects_need_usable_keys_before_readiness(switched_on, monkeypatch):
    from aibroker.agent import git_service

    monkeypatch.setattr(switched_on, "AGENT_EXECUTOR_CLAUDE_PROJECT", "*")
    assert not git_service._claude_projects_ready(["muai"])
    assert git_service._claude_projects_ready(["muai", "aibroker"])
    assert not git_service._keeps_key_from("agent:codex", "muai")


def test_opencode_serves_the_claude_project_and_codex_gets_no_key_of_it(switched_on, monkeypatch):
    from aibroker.agent import git_service
    from aibroker.agent.executor_profile import executor_profile_config

    monkeypatch.setattr(switched_on, "AGENT_EXECUTOR_CLAUDE_PROJECT", "muai")
    assert executor_profile_config().serves("agent:opencode", "muai")
    assert not git_service._keeps_key_from("agent:opencode", "muai")
    assert git_service._keeps_key_from("agent:codex", "muai")


def test_claude_executor_has_the_limits_of_the_codex_worker_and_five_slots():
    worker = BASE["services"]["agent-worker-claude2"]
    codex = BASE["services"]["agent-worker-codex"]
    for limit in ("cpus", "cpu_shares", "mem_limit", "pids_limit"):
        assert worker[limit] == codex[limit], limit
    assert (worker["cpus"], worker["mem_limit"]) == (1, "3g")
    env = CLAUDE_FILE["services"]["agent-worker-claude2"]["environment"]
    assert not [k for file in (CLAUDE_FILE, BASE) for svc in file["services"].values()
                for k in svc.get("environment", {}) if k == "AGENT_EXECUTOR_SLOTS"]
    assert env["AGENT_CONCURRENCY_CLAUDE"] == "${AGENT_CONCURRENCY_CLAUDE:-5}"
    # the api reports the load of the lanes, so it has the numbers of the workers
    assert CLAUDE_FILE["services"]["api"]["environment"]["AGENT_CONCURRENCY_CLAUDE"] == env["AGENT_CONCURRENCY_CLAUDE"]
    assert (BASE["services"]["api"]["environment"]["AGENT_CONCURRENCY_CODEX"]
            == codex["environment"]["AGENT_CONCURRENCY_CODEX"])
