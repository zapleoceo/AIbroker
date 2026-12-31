"""The restricted Postgres role of the agent workers (infra/agent-db-role/).

Postgres only: every database operation of a worker runs while logged in as that role, and what
it must not reach is refused. Everywhere: compose falls back to today's URL, and apply.sh (run
against a fake docker) never puts the password into argv or output."""
from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import importlib.util
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import insert, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import aibroker.db.engine as engine_mod
from aibroker.agent import events as ev
from aibroker.agent import executor, policy, project_access, run_scopes, worker
from aibroker.agent import login_sessions as ls
from aibroker.agent.client_tools import clear_pending_call, publish_call, submit_result, take_result
from aibroker.agent.constants import AGENT_SCOPE
from aibroker.agent.executor import (
    ExecConfig,
    _cancel_flag,
    _request_access_problem,
    execute_run,
)
from aibroker.agent.fake import FakeAgentCLI
from aibroker.agent.lock import acquire_lease, owner_key, release_lease
from aibroker.agent.login_identity import LoginReport
from aibroker.agent.login_seal import new_key, public_pem
from aibroker.agent.login_status import known_email, record_status
from aibroker.agent.registry import clear_adapters, register_adapter
from aibroker.agent.runs import create_run, list_events
from aibroker.auth import generate_project_key, hash_project_key
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import (
    AgentRunRow,
    ApiKeyRow,
    DeepJobFileRow,
    DeepJobRow,
    ProjectRow,
)
from aibroker.providers.subscriptions import (
    NIGHTLY_MODELS,
    NIGHTLY_PROJECT,
    NIGHTLY_QUEUE,
    PROVIDERS,
    VIDEO_MODEL,
    VIDEO_PROJECT,
    VIDEO_QUEUE,
)
from aibroker.services import subscription_chain
from aibroker.services.project_gate import project_enabled

ROOT = Path(__file__).resolve().parent.parent
DIR = ROOT / "infra" / "agent-db-role"
MIGRATION_044 = ROOT / "infra" / "sql" / "migrations" / "044_agent_run_may_start.sql"
ROLE = "aibroker_agent"
PID = 9970
CAP = "agent:claude"
ON_POSTGRES = os.environ.get("DATABASE_URL", "").startswith("postgresql")
pg_only = pytest.mark.skipif(not ON_POSTGRES, reason="needs PostgreSQL (roles, row security)")
needs_bash = pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")


def _scram_module():
    spec = importlib.util.spec_from_file_location("scram_verifier", DIR / "scram_verifier.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- everywhere -----------------------------------------------------------------------------------


def test_scram_verifier_matches_the_rfc_7677_exchange():
    salt = base64.b64decode("W22ZaJ0SNY7soEsUEjb6gQ==")
    verifier = _scram_module().scram_verifier("pencil", salt=salt)
    scheme, params, keys = verifier.split("$")
    assert (scheme, params) == ("SCRAM-SHA-256", "4096:W22ZaJ0SNY7soEsUEjb6gQ==")
    stored, server = (base64.b64decode(k) for k in keys.split(":"))
    nonce = "rOprNGfwEbeRWgbNEkqO%hvYDpWUa2RaTCAfuxFIlj)hNlF$k0"
    auth = (f"n=user,r=rOprNGfwEbeRWgbNEkqO,r={nonce},s=W22ZaJ0SNY7soEsUEjb6gQ==,i=4096,"
            f"c=biws,r={nonce}").encode()
    proof = base64.b64decode("dHzbZapWIk4jUhN+Ute9ytag9zjfMHgsqmmiz7AndVQ=")
    client_key = bytes(a ^ b for a, b in zip(proof, hmac.digest(stored, auth, "sha256"), strict=True))
    assert hashlib.sha256(client_key).digest() == stored
    assert base64.b64encode(hmac.digest(server, auth, "sha256")) == \
        b"6rriTRBi23WpRR/wtup+mMhUZUn/dB5nLTJRsjl95G4="


def test_compose_workers_fall_back_to_the_current_url_and_nothing_else_changes():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8").replace("\r\n", "\n")
    today = "postgresql+asyncpg://aibroker:${POSTGRES_PASSWORD}@pgbouncer:6432/aibroker"
    services = dict(re.findall(r"^  ([\w-]+):\n((?:(?:    .*)?\n)+)", compose, re.M))
    urls = {name: re.findall(r"^      DATABASE_URL: (.+)$", body, re.M)
            for name, body in services.items()}
    for name in ("agent-worker", "agent-worker-claude2", "agent-worker-codex"):
        assert urls[name] == [f"${{AGENT_DATABASE_URL:-{today}}}"], name
    assert urls["api"] == urls["monitor"] == [today]
    assert compose.count("AGENT_DATABASE_URL:-") == 3


# --- apply.sh against a fake docker --------------------------------------------------------------

STUB_DOCKER = r"""#!/bin/bash
echo "docker $*" >> "$STUB_DIR/argv.log"
case "$1" in
  inspect) case "$*" in *State.Running*) echo true ;; *) echo "DATABASE_URL=unrelated" ;; esac ;;
  network) echo "aibroker-pgbouncer " ;;
  compose) echo agent-worker ;;
  kill) ;;
  exec)
    shift; [ "$1" = "-i" ] && shift
    container="$1"; shift
    case "$container $1" in
      "aibroker-pgbouncer sed") echo plain ;;
      "aibroker-pgbouncer sh") script="${3//\/etc\/pgbouncer/$STUB_DIR}"; sh -c "$script" "$4" ;;
      "aibroker-api python") exec "$STUB_PYTHON" -c "$3" ;;
      "aibroker-postgres pg_dump") echo PGDMP; echo BACKUP >> "$STUB_DIR/sql.log" ;;
      "aibroker-postgres pg_restore") cat > /dev/null ;;
      "aibroker-postgres psql")
        sql="$(cat)"; printf '%s\n' "$sql" >> "$STUB_DIR/sql.log"
        case "$sql" in *rolsuper*) echo t ;; esac ;;
      "aibroker-postgres sh")
        IFS= read -r _password
        [ -f "$STUB_DIR/login-fails" ] && exit 2
        case "$5" in
          *current_user*) echo aibroker_agent ;;
          *project_key_hash*) echo 0 ;;
          *api_keys*|*public.projects*) exit 1 ;;
          *) echo "0|0" ;;
        esac ;;
    esac ;;
esac
exit 0
"""

STUB_NAS_GUARD = r"""#!/bin/bash
echo NAS_GUARD >> "$STUB_DIR/sql.log"
[ ! -f "$STUB_DIR/nas-unavailable" ]
"""

STUB_NAS_BACKUP = r"""#!/bin/bash
[ "$#" = 1 ] && [ "$1" = aibroker ] || exit 64
echo BACKUP >> "$STUB_DIR/sql.log"
[ ! -f "$STUB_DIR/nas-backup-fails" ] || exit 1
if [ -f "$STUB_DIR/nas-no-complete" ]; then
  echo 'SKIP project=aibroker'
else
  printf 'COMPLETE project=aibroker path=/mnt/vera-nas-backup/contabo-direct/aibroker/contabo-20270101T010101Z-ABC123 size=6 sha256=%064d\n' 0
fi
"""

ENV_BEFORE = "POSTGRES_PASSWORD=owner-pw\nTOKEN_SECRET=keep-me\n"


class _Server:
    def __init__(self, tmp_path: Path) -> None:
        self.dir = tmp_path
        bindir = tmp_path / "bin"
        bindir.mkdir()
        for name, body in (("docker", STUB_DOCKER), ("sleep", "#!/bin/bash\nexit 0\n"),
                           ("vera-nas-backup-ready", STUB_NAS_GUARD),
                           ("vera-direct-nas-backup", STUB_NAS_BACKUP)):
            (bindir / name).write_bytes(body.encode())
            (bindir / name).chmod(0o755)
        self.env_file = tmp_path / ".env"
        self.env_file.write_bytes(ENV_BEFORE.encode())
        self.env_file.chmod(0o600)
        (tmp_path / "docker-compose.yml").write_text("x: ${AGENT_DATABASE_URL:-y}\n")
        (tmp_path / "pgbouncer.ini").write_bytes(
            f"auth_file = {(tmp_path / 'userlist.txt').as_posix()}\n".encode())
        (tmp_path / "userlist.txt").write_bytes(b'"aibroker" "owner-pw"\n')
        self.env = {**os.environ,
                    "PATH": str(bindir) + os.pathsep + os.environ["PATH"],
                    "AIBROKER_DEPLOY_DIR": tmp_path.as_posix(),
                    "STUB_DIR": tmp_path.as_posix(),
                    "STUB_PYTHON": Path(sys.executable).as_posix()}
        self.output = ""

    def run(self, *args: str) -> int:
        proc = subprocess.run(
            [shutil.which("bash"), (DIR / "apply.sh").as_posix(), *args], env=self.env,
            capture_output=True, text=True, timeout=90, check=False)
        self.output += proc.stdout + proc.stderr
        return proc.returncode

    def password(self) -> str:
        found = re.search(r"^AGENT_DATABASE_URL=postgresql\+asyncpg://aibroker_agent:([0-9a-f]{64})"
                          r"@pgbouncer:6432/aibroker$", self.env_file.read_text(), re.M)
        assert found, "AGENT_DATABASE_URL was not written"
        return found.group(1)

    def read(self, name: str) -> str:
        return (self.dir / name).read_text()


@needs_bash
def test_apply_writes_the_variable_and_never_shows_the_password(tmp_path):
    server = _Server(tmp_path)
    assert server.run() == 0, server.output
    password = server.password()
    assert server.env_file.read_text().startswith(ENV_BEFORE)
    if os.name == "posix":
        assert stat.S_IMODE(server.env_file.stat().st_mode) == 0o600
    for seen in (server.output, server.read("argv.log"), server.read("sql.log")):
        assert password not in seen
    assert "PASSWORD 'SCRAM-SHA-256$4096:" in server.read("sql.log")
    assert server.read("userlist.txt") == f'"aibroker" "owner-pw"\n"aibroker_agent" "{password}"\n'
    assert "set: AGENT_DATABASE_URL" in server.output
    assert "up -d --no-deps agent-worker" in server.output
    assert not (tmp_path / "backups").exists()
    assert "COMPLETE project=aibroker" in server.output
    sql = server.read("sql.log")
    assert sql.index("NAS_GUARD") < sql.index("BACKUP") < sql.index("CREATE ROLE")
    assert not list(tmp_path.glob(".env.bak*"))

    assert server.run() == 0, server.output                     # a re-run keeps the password
    assert server.password() == password
    assert server.read("userlist.txt").count('"aibroker_agent"') == 1
    assert password not in server.output


@needs_bash
@pytest.mark.parametrize("failure", ["nas-unavailable", "nas-backup-fails", "nas-no-complete"])
def test_unverified_nas_backup_blocks_role_changes(tmp_path, failure):
    server = _Server(tmp_path)
    (tmp_path / failure).write_text("")
    assert server.run() != 0
    assert server.env_file.read_text() == ENV_BEFORE
    assert "CREATE ROLE" not in server.read("sql.log")
    assert not (tmp_path / "backups").exists()


@needs_bash
def test_a_failed_login_leaves_env_untouched(tmp_path):
    server = _Server(tmp_path)
    (tmp_path / "login-fails").write_text("")
    assert server.run() != 0
    assert server.env_file.read_text() == ENV_BEFORE
    assert "cannot connect through pgbouncer" in server.output


@needs_bash
def test_rollback_then_drop(tmp_path):
    server = _Server(tmp_path)
    assert server.run() == 0, server.output
    assert server.run("drop") != 0                              # still configured: refused
    assert server.run("rollback") == 0, server.output
    assert server.env_file.read_text() == ENV_BEFORE
    assert server.run("drop") == 0, server.output
    assert server.read("userlist.txt") == '"aibroker" "owner-pw"\n'
    assert "DROP ROLE aibroker_agent" in server.read("sql.log")


@needs_bash
def test_rollback_waits_until_the_claude_executor_is_off(tmp_path):
    server = _Server(tmp_path)
    assert server.run() == 0, server.output
    with server.env_file.open("a", newline="\n") as env:
        env.write("COMPOSE_FILE=docker-compose.yml:docker-compose.executor-claude.yml\n")
    before = server.env_file.read_text()
    assert server.run("rollback") != 0
    assert server.env_file.read_text() == before and "turn it off first" in server.output


# --- the role itself, on PostgreSQL --------------------------------------------------------------


@dataclass
class _Role:
    name: str
    engine: AsyncEngine
    migration: str            # 044, written for this role name

    @contextlib.asynccontextmanager
    async def worker(self):
        """get_session() hands out connections logged in as the restricted role."""
        owner = engine_mod._sessionmaker
        engine_mod._sessionmaker = async_sessionmaker(self.engine, expire_on_commit=False)
        try:
            yield
        finally:
            engine_mod._sessionmaker = owner

    async def refused(self, sql: str) -> None:
        async with self.engine.connect() as conn:
            with pytest.raises(DBAPIError, match="permission denied|must be owner"):
                await conn.execute(text(sql))

    async def rows(self, sql: str) -> list[tuple]:
        async with self.engine.begin() as conn:
            result = await conn.execute(text(sql))
            return [tuple(r) for r in result] if result.returns_rows else [("rowcount", result.rowcount)]


async def _script(sql: str) -> None:
    """A multi-statement SQL file as the owner (what `psql < file` does on the server)."""
    import asyncpg

    dsn = make_url(os.environ["DATABASE_URL"]).set(drivername="postgresql")
    conn = await asyncpg.connect(dsn.render_as_string(hide_password=False))
    try:
        await conn.execute(sql)
    finally:
        await conn.close()


@pytest_asyncio.fixture
async def role(db, monkeypatch):
    del db  # requested for its effect: the schema must exist first
    # a unique name: the test never touches a role called aibroker_agent on a shared cluster
    name = f"{ROLE}_t{uuid4().hex[:8]}"
    password = secrets.token_hex(24)

    def sql(file: str) -> str:
        return (DIR / file).read_text(encoding="utf-8").replace(ROLE, name)

    migration = MIGRATION_044.read_text(encoding="utf-8").replace(ROLE, name)

    monkeypatch.setattr(project_access, "_snapshot", None)
    monkeypatch.setattr(get_settings(), "AGENT_ACCOUNT_ID", "owner")
    clear_adapters()
    try:
        await _script(migration)                                # before the role exists
        await _script(sql("role.sql"))
        await _script(sql("role.sql"))                          # idempotent
        await _script(f"ALTER ROLE {name} PASSWORD '{_scram_module().scram_verifier(password)}'")
        url = make_url(os.environ["DATABASE_URL"]).set(username=name, password=password)
        engine = create_async_engine(url, poolclass=NullPool)
        try:
            yield _Role(name, engine, migration)
        finally:
            await engine.dispose()
    finally:
        clear_adapters()
        await _script(sql("drop.sql"))
        await _script("DROP FUNCTION IF EXISTS public.agent_run_may_start(bigint, text)")


async def _project(pid: int = PID) -> None:
    key = generate_project_key()
    async with get_session() as s:
        await s.execute(insert(ProjectRow).values(
            id=pid, name="role-test", project_key_hash=hash_project_key(key),
            project_key_prefix=key[:12], allowed_scopes=[AGENT_SCOPE], is_active=True, notes="",
            owner_email="owner@example.test", daily_cost_cap_usd=3.5, agent_enabled=True,
            agent_models=["*"], agent_accounts=["owner"]))


async def _run(task: str, *, account: str = "owner", session_id: str | None = None,
               client_job: dict | None = None) -> int:
    """What the API does (as the owner role): enqueue one run."""
    rid, _ = await create_run(
        project=SimpleNamespace(id=PID), capability=CAP, prompt=task, task_id=task,
        account_id=account, session_id=session_id, idempotency_key=None, wall_timeout_s=30,
        idle_timeout_s=30, allowed_tools=[], client_job=client_job)
    return rid


async def _drive(role: _Role, script: list[object], cfg: ExecConfig) -> tuple[int, str | None]:
    """One worker tick: claim a run and execute it, both as the restricted role."""
    register_adapter(CAP, lambda: FakeAgentCLI(script))
    async with role.worker():
        ids = await worker.claim_for_lane(CAP, 1, 1)
        assert len(ids) == 1
        return ids[0], await execute_run(ids[0], cfg)


def _cfg(tmp_path: Path) -> ExecConfig:
    return ExecConfig(workspace_root=str(tmp_path), env={}, paid_continuation_verified_off=True,
                      cancel_poll_s=0.05, session_busy_delay_s=0.0)


async def _job(rid: int) -> tuple[DeepJobRow, AgentRunRow]:
    async with get_session() as s:
        return await s.get(DeepJobRow, rid), await s.get(AgentRunRow, rid)


@pg_only
async def test_a_run_from_claim_to_files_usage_and_resume(role, tmp_path):
    await _project()
    first = await _run("first")
    script = [ev.SessionAssigned(session_id="S1"),
              ev.ModelObserved(model="m-1", kind="response", source="test"),
              ("write", "out/a.png", "hello"), ev.FileChanged(path="out/a.png", action="created"),
              ev.MessageDelta(text="hi"), ev.Usage(input_tokens=3, output_tokens=4, total_tokens=7),
              ("sleep", 0.2), ev.RunCompleted(final_text="done")]
    async with role.worker():
        await project_access.refresh_access()
        assert project_access.access_for(PID).accounts == ("owner",)
    assert await _drive(role, script, _cfg(tmp_path)) == (first, "completed")
    job, run = await _job(first)
    assert (job.status, job.result_text, run.session_id, run.usage_input_tokens) == \
        ("done", "done", "S1", 3)
    async with get_session() as s:
        assert (await s.execute(select(DeepJobFileRow.data))).scalar_one() == b"hello"
    events = await list_events(first)
    attested = next(e for e in events if e.type == "billing.attested")
    assert attested.payload["project_daily_cap_usd"] == 3.5     # read through the masked view
    assert events[-1].type == "run.completed"

    resumed = await _run("second", session_id="S1")
    held = await acquire_lease("owner", "S1", 4242, ttl_s=60)
    assert await _drive(role, [ev.RunCompleted()], _cfg(tmp_path)) == (resumed, None)   # requeued
    job, _ = await _job(resumed)
    assert (job.status, job.retry_count) == ("pending", 1)
    await release_lease(held)
    assert await _drive(role, [ev.RunCompleted()], _cfg(tmp_path)) == (resumed, "completed")


@pg_only
async def test_failure_quota_wait_and_subscription_first_revert(role, tmp_path):
    await _project()
    quota = ev.RunFailed(error_class="quota_exhausted", message="usage limit reached")
    failed = await _run("fails")
    assert await _drive(role, [("raise", "boom")], _cfg(tmp_path)) == (failed, "failed")
    assert (await _job(failed))[0].status == "error"

    waiting = await _run("waits")
    assert await _drive(role, [quota], _cfg(tmp_path)) == (waiting, "waiting_quota")
    job, run = await _job(waiting)
    assert (job.status, run.quota_waits) == ("pending", 1)

    reverted = await _run("first try", client_job={
        "provider": "claude-sub", "model": "m-1", "subscription_first": True,
        "fallback_request": {"messages": []}, "fallback_capability": "chat:smart"})
    assert await _drive(role, [quota], _cfg(tmp_path)) == (reverted, "failed")
    job, run = await _job(reverted)
    assert (job.status, job.capability, run.outcome) == ("pending", "chat:smart", "failed")


@pg_only
async def test_the_masked_view_hides_is_active_so_the_worker_refuses_nothing(role):
    await _project()
    async with get_session() as s:
        await s.execute(update(ProjectRow).where(ProjectRow.id == PID).values(is_active=False))
    async with role.worker():
        assert await project_enabled(PID)                    # NULL through the view
    assert not await project_enabled(PID)                    # the dispatcher's role sees it


def _queue_case(model: str, queue: str, **client) -> dict:
    """create_run() arguments of a run as services/subscription_primary.py hands it off."""
    provider, _, cli_model = model.partition("/")
    return {"capability": PROVIDERS[provider], "model": cli_model, "client_job": {
        "provider": provider, "model": model, "subscription_first": True, "no_shell": True,
        "route": {"queue": queue, "steps": []}, "fallback_request": {"queue": queue}, **client}}


# The OpenCode leg runs in the API process, not under the restricted role of the agent worker.
WORKER_MODELS = tuple(m for m in NIGHTLY_MODELS if not m.startswith("opencode-sub/"))
QUEUE_CASES = {
    **{m: _queue_case(m, NIGHTLY_QUEUE, capability="chat:smart", workflow="office.nightly")
       for m in WORKER_MODELS},
    VIDEO_QUEUE: _queue_case(VIDEO_MODEL, VIDEO_QUEUE, capability="vision", confirm_video_model=True) | {
        "attachments": [{"name": "frame.png", "media_type": "image/png",
                         "data_b64": base64.b64encode(b"\x89PNG\r\n\x1a\nx").decode()}]},
}
FULL = {NIGHTLY_QUEUE: ["llm:agent", "llm:chat"], VIDEO_QUEUE: ["llm:agent", "llm:vision"]}
SCOPE_FUNCTION = "public.agent_run_may_start(bigint, text)"
every_queue = pytest.mark.parametrize("case", list(QUEUE_CASES.values()), ids=list(QUEUE_CASES))


@pytest.fixture
def queues(monkeypatch):
    settings = get_settings()
    for flag in ("AGENT_SUBSCRIPTION_CODEX_ENABLED", "AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF",
                 "AGENT_PAID_CONTINUATION_VERIFIED_OFF"):
        monkeypatch.setattr(settings, flag, True)
    monkeypatch.setattr(settings, "CLAUDE_HANDOFF_PROJECT_ID", NIGHTLY_PROJECT)
    monkeypatch.setattr(subscription_chain, "subscription_model_verified", lambda _model: True)
    monkeypatch.setattr(policy, "policy_for", lambda _pid: policy.ProjectPolicy(
        frozenset({"other"}), frozenset({"owner"})))
    assert NIGHTLY_PROJECT == VIDEO_PROJECT
    return settings


def _full(case: dict) -> list[str]:
    return FULL[case["client_job"]["route"]["queue"]]


async def _set_scopes(scopes: list[str] | None, active: bool = True) -> None:
    value = "null" if scopes is None else json.dumps(scopes)
    await _script(f"UPDATE public.projects SET allowed_scopes = '{value}'::jsonb, is_active = {active} "
                  f"WHERE id = {NIGHTLY_PROJECT}")


async def _enqueue(case: dict, **changes) -> int:
    rid, _ = await create_run(**({
        "project": SimpleNamespace(id=NIGHTLY_PROJECT), "prompt": "x", "task_id": "jobs",
        "account_id": "owner", "session_id": None, "idempotency_key": None, "wall_timeout_s": 30,
        "idle_timeout_s": 30, "allowed_tools": []} | case | changes))
    return rid


async def _claim(role: _Role, rid: int, case: dict) -> tuple[AgentRunRow, dict]:
    async with role.worker():
        assert await worker.claim_for_lane(case["capability"], 1, 1) == [rid]
        async with get_session() as s:
            return await s.get(AgentRunRow, rid), dict((await s.get(DeepJobRow, rid)).request)


async def _execute(role: _Role, rid: int, case: dict, tmp_path: Path, **cfg) -> tuple[str | None, bool]:
    """One worker tick as the restricted role -> the outcome, and whether the CLI was started."""
    cli = FakeAgentCLI([ev.RunCompleted(final_text="done")])
    register_adapter(case["capability"], lambda: cli)
    await _claim(role, rid, case)
    async with role.worker():
        await project_access.refresh_access()
        config = replace(_cfg(tmp_path), **({"codex_paid_continuation_verified_off": True} | cfg))
        return await execute_run(rid, config), cli.started is not None


@pg_only
@every_queue
async def test_scopes_are_checked_when_the_worker_starts_the_run(role, queues, tmp_path, case):
    await _project(NIGHTLY_PROJECT)
    for scopes, active, passes in (
            (_full(case), True, True), ([*_full(case), "llm:embed"], True, True),
            (["llm:agent"], True, False), ([s for s in _full(case) if s != "llm:agent"], True, False),
            ([], True, False), (None, True, False), (_full(case), False, False)):
        await _set_scopes(_full(case))                      # admitted with every scope ...
        rid = await _enqueue(case)
        await _set_scopes(scopes, active)                   # ... and changed while the run waits
        outcome, started = await _execute(role, rid, case, tmp_path)
        assert (outcome, started) == (("completed", True) if passes else ("failed", False)), scopes
        job, _ = await _job(rid)
        assert job.status == ("done" if passes else "error")
        if not passes:
            assert "revoked" in job.error_message


@pg_only
@every_queue
async def test_scopes_are_checked_again_after_the_start_up_wait(role, queues, tmp_path, case, monkeypatch):
    await _project(NIGHTLY_PROJECT)
    await _set_scopes(_full(case))
    billing = executor.check_billing_mode

    async def revoked_meanwhile(*args, **kwargs):
        await _set_scopes(["llm:agent"])
        return await billing(*args, **kwargs)

    monkeypatch.setattr(executor, "check_billing_mode", revoked_meanwhile)
    rid = await _enqueue(case)
    assert await _execute(role, rid, case, tmp_path) == ("failed", False)
    assert "revoked" in (await _job(rid))[0].error_message


@pg_only
@pytest.mark.parametrize("local, stored", [
    (QUEUE_CASES[WORKER_MODELS[0]], VIDEO_QUEUE), (QUEUE_CASES[WORKER_MODELS[1]], VIDEO_QUEUE),
    (QUEUE_CASES[VIDEO_QUEUE], NIGHTLY_QUEUE)], ids=["nightly-codex", "nightly-claude", "video"])
async def test_a_queue_changed_after_the_request_was_loaded_is_refused(
        role, queues, tmp_path, monkeypatch, local, stored):
    """The scopes of the stored queue must never admit the request the worker holds in memory."""
    await _project(NIGHTLY_PROJECT)
    await _set_scopes(_full(local))
    billing = executor.check_billing_mode
    rid = await _enqueue(local)

    async def changed_meanwhile(*args, **kwargs):
        await _set_scopes(FULL[stored])
        await _script("UPDATE deep_jobs SET request = jsonb_set(request, '{client_job,route,queue}', "
                      f"'\"{stored}\"') WHERE id = {rid}")
        assert await role.rows(f"SELECT public.agent_run_may_start({rid}, '{stored}')") == [(True,)]
        return await billing(*args, **kwargs)

    monkeypatch.setattr(executor, "check_billing_mode", changed_meanwhile)
    assert await _execute(role, rid, local, tmp_path) == ("failed", False)
    assert "revoked" in (await _job(rid))[0].error_message


@pg_only
@every_queue
async def test_no_answer_to_the_scope_check_is_a_refusal(role, queues, tmp_path, case, monkeypatch):
    """The same refusal when a worker starts before migration 044."""
    await _project(NIGHTLY_PROJECT)
    await _set_scopes(_full(case))
    head = ("CREATE OR REPLACE FUNCTION public.agent_run_may_start(p_run_id bigint, p_queue text) "
            "RETURNS boolean SECURITY DEFINER ")
    monkeypatch.setattr(run_scopes, "CHECK_TIMEOUT_S", 1.0)
    for broken in (f"REVOKE EXECUTE ON FUNCTION {SCOPE_FUNCTION} FROM {role.name}",
                   f"DROP FUNCTION {SCOPE_FUNCTION}",
                   head + "LANGUAGE sql AS 'SELECT NULL::boolean'",
                   head + "LANGUAGE sql AS 'SELECT 1 / (p_run_id - p_run_id) = 1'",
                   head + "LANGUAGE sql AS 'SELECT pg_sleep(30) IS NOT NULL'"):
        await _script(broken)
        rid = await _enqueue(case)
        assert await _execute(role, rid, case, tmp_path) == ("failed", False), broken
        assert "scope check unavailable" in (await _job(rid))[0].error_message, broken
        await _script(f"DROP FUNCTION IF EXISTS {SCOPE_FUNCTION}")
        await _script(role.migration)                       # the role exists: the migration grants it
    rid = await _enqueue(case)
    assert await _execute(role, rid, case, tmp_path) == ("completed", True)


@pg_only
@every_queue
async def test_scopes_do_not_replace_any_other_check(role, queues, tmp_path, case, monkeypatch):
    await _project(NIGHTLY_PROJECT)
    await _set_scopes(_full(case))
    rid = await _enqueue(case)
    run, req = await _claim(role, rid, case)
    client = req["client_job"]
    async with role.worker():
        await project_access.refresh_access()
        assert await _request_access_problem(run, req) is None
        for field, value in (("project_id", PID), ("model", "other"), ("account_id", "claude-2")):
            wrong = SimpleNamespace(**{k: getattr(run, k) for k in (
                "run_id", "project_id", "capability", "account_id", "model", "resume_session_id")})
            setattr(wrong, field, value)
            assert await _request_access_problem(wrong, req), field
        for changes in ({"client_job": client | {"model": "codex-sub/other"}},
                        {"client_job": client | {"subscription_first": False}},
                        {"allowed_tools": ["shell"]}):
            assert await _request_access_problem(run, req | changes), changes
        if client["route"]["queue"] == NIGHTLY_QUEUE:
            assert await _request_access_problem(run, req | {"accept_paid_continuation_risk": True})
            with monkeypatch.context() as m:
                for flag in ("AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF",
                             "AGENT_PAID_CONTINUATION_VERIFIED_OFF"):
                    m.setattr(queues, flag, False)
                assert await _request_access_problem(run, req)
    await _script(f"UPDATE deep_jobs SET status = 'error' WHERE id = {rid}")
    rid = await _enqueue(case)                              # the billing gate of the start itself
    outcome = await _execute(role, rid, case, tmp_path, codex_paid_continuation_verified_off=False,
                             paid_continuation_verified_off=False)
    assert outcome == ("failed", False)


@pg_only
async def test_the_scope_function_answers_only_for_a_running_nightly_or_video_run(role, queues):
    case = QUEUE_CASES[WORKER_MODELS[0]]
    await _project(NIGHTLY_PROJECT)
    every = sorted({scope for scopes in FULL.values() for scope in scopes})
    await _set_scopes(every)
    rid = await _enqueue(case)

    async def ask(expected: str | None = NIGHTLY_QUEUE, run_id: int = rid) -> bool:
        value = "NULL" if expected is None else f"'{expected}'"
        return (await role.rows(f"SELECT public.agent_run_may_start({run_id}, {value})"))[0][0]

    async def queue(value: str) -> None:                    # `value` is JSON
        await _script("UPDATE deep_jobs SET request = jsonb_set(request, '{client_job,route,queue}', "
                      f"'{value}') WHERE id = {rid}")

    assert await ask() is False                             # still waiting
    await _claim(role, rid, case)
    assert await ask() is True
    assert await ask(run_id=rid + 1000) is False
    for name in FULL:
        await queue(f'"{name}"')
        await _set_scopes(every)
        assert await ask(name) is True, name
        for other in ({*FULL} - {name}) | {None, "", "chat.default"}:      # every scope is there, still no
            assert await ask(other) is False, (name, other)
        for missing in FULL[name]:                          # every scope of the fixed set counts
            await _set_scopes([scope for scope in every if scope != missing])
            assert await ask(name) is False, (name, missing)
    await _set_scopes(every)
    for stored, asked in (('"chat.default"', "chat.default"), ('""', ""), ("null", None),
                          ('["agent.office.nightly"]', NIGHTLY_QUEUE)):
        await queue(stored)
        for expected in (asked, *FULL):
            assert await ask(expected) is False, (stored, expected)
    await _script(f"UPDATE deep_jobs SET request = request #- '{{client_job,route}}' WHERE id = {rid}")
    assert await ask() is False                             # an ordinary run has no queue
    await _script(f"UPDATE deep_jobs SET request = jsonb_set(request, '{{client_job,route}}', "
                  f"'{{\"queue\": \"{NIGHTLY_QUEUE}\"}}') WHERE id = {rid}")
    assert await ask() is True
    await _set_scopes(every, active=False)
    assert await ask() is False
    await _set_scopes(every)
    await _script(f"UPDATE agent_runs SET outcome = 'completed' WHERE run_id = {rid}")
    assert await ask() is False

    assert await role.rows("SELECT allowed_scopes FROM projects") == [(None,)]
    for sql in ("SELECT allowed_scopes FROM public.projects",
                "UPDATE public.projects SET allowed_scopes = '[]'",
                f"DROP FUNCTION {SCOPE_FUNCTION}"):
        await role.refused(sql)
    async with role.engine.connect() as conn:               # a computed column of the view
        with pytest.raises(DBAPIError, match="cannot update column"):
            await conn.execute(text("UPDATE projects SET allowed_scopes = '[]'"))


@pg_only
async def test_public_may_not_run_the_scope_function(role):
    other = f"{role.name}_other"
    async with engine_mod._engine.connect() as conn:        # rolled back: nothing remains
        await conn.execute(text(f"CREATE ROLE {other}"))
        await conn.execute(text(f"GRANT USAGE ON SCHEMA public TO {other}"))
        await conn.execute(text(f"SET LOCAL ROLE {other}"))
        with pytest.raises(DBAPIError, match="permission denied for function"):
            await conn.execute(text("SELECT public.agent_run_may_start(1, 'video.recognize')"))
        await conn.rollback()


@pg_only
async def test_the_deploy_check_accepts_only_the_exact_safe_function(role):
    """The deploy script's question and the documented verify query, on a real database."""
    gate = re.search(r'function\).*?\n\s+SQL="(.+)" ;;', (ROOT / "infra" / "aibroker-deploy.sh").read_text(
        encoding="utf-8")).group(1).replace("$name", SCOPE_FUNCTION.replace(" ", ""))
    docs = (ROOT / "docs" / "deploy-ops.md").read_text(encoding="utf-8")
    verify = re.search(r"SELECT to_regprocedure\('public\.agent_run_may_start.*?;", docs, re.S).group(0)
    gate, verify = (sql.replace(f"'{ROLE}'", f"'{role.name}'") for sql in (gate, verify))

    async def passes() -> tuple[bool, bool]:
        async with engine_mod._engine.connect() as conn:
            row = (await conn.execute(text(verify))).one()
            return await conn.scalar(text(gate)), all(value is True for value in row)

    assert await passes() == (True, True)
    alter = f"ALTER FUNCTION {SCOPE_FUNCTION} "
    for broken in (alter + "SECURITY INVOKER", alter + "RESET search_path",
                   alter + "SET search_path = public, pg_catalog",
                   f"GRANT EXECUTE ON FUNCTION {SCOPE_FUNCTION} TO PUBLIC",
                   f"REVOKE EXECUTE ON FUNCTION {SCOPE_FUNCTION} FROM {role.name}",
                   f"DROP FUNCTION {SCOPE_FUNCTION}"):
        await _script(broken)
        assert await passes() == (False, False), broken
        await _script(role.migration)                       # idempotent: repairs each of them
        assert await passes() == (True, True), broken
    try:                                                    # the right name with another signature
        await _script(f"DROP FUNCTION {SCOPE_FUNCTION}")
        await _script(role.migration.replace("bigint", "integer"))
        assert await passes() == (False, False)
        await _script("CREATE FUNCTION public.agent_run_may_start(bigint) RETURNS boolean LANGUAGE sql "
                      "SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS 'SELECT true'")
        assert await passes() == (False, False)
        await _script(role.migration)                       # replaces the one-argument draft
        assert await passes() == (True, True)
        assert await role.rows("SELECT to_regprocedure('public.agent_run_may_start(bigint)') IS NULL") == [(True,)]
    finally:
        await _script("DROP FUNCTION IF EXISTS public.agent_run_may_start(integer, text)")


@pg_only
async def test_the_housekeeping_sweeps(role):
    await _project()
    long_ago = datetime(2000, 1, 1)
    orphan, overrun, overdue = [await _run(t) for t in ("orphan", "overrun", "overdue")]
    unclaimed = await _run("unclaimed", account="ghost")
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    async with get_session() as s:
        for rid, started in ((orphan, now), (overrun, long_ago)):
            await s.execute(update(DeepJobRow).where(DeepJobRow.id == rid)
                            .values(status="running", started_at=started))
        await s.execute(update(DeepJobRow).where(DeepJobRow.id.in_((overdue, unclaimed)))
                        .values(created_at=long_ago))
        await s.execute(update(AgentRunRow).where(AgentRunRow.run_id == overdue)
                        .values(quota_waits=1))
    async with role.worker():
        assert await acquire_lease("owner", owner_key(orphan, now), orphan, ttl_s=-5)
        assert not await _cancel_flag(orphan)
        assert await worker.fail_stale_agent_runs() == 2
        assert await worker.expire_overdue_waiting() == 2
    for rid in (orphan, overrun, overdue, unclaimed):
        assert (await _job(rid))[0].status == "error", rid


@pg_only
async def test_client_tools_and_the_login_flow(role):
    await _project()
    tools = [{"type": "function", "function": {"name": "lookup", "parameters": {
        "type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}}}]
    async with get_session() as s:
        row = DeepJobRow(project_id=PID, capability=CAP, status="running",
                         request={"client_job": {"tools": tools, "tool_choice": "auto"}})
        s.add(row)
        await s.flush()
        s.add(AgentRunRow(run_id=row.id, project_id=PID, capability=CAP, task_id="t",
                          account_id="owner"))
        jid = row.id
    async with role.worker():
        await publish_call(jid, "c1", "lookup", {"id": 3})
    assert await submit_result(jid, PID, "c1", True, "ok")      # the API side
    async with role.worker():
        assert await take_result(jid, "c1") == (True, "ok", False)
        await publish_call(jid, "c2", "lookup", {"id": 4})
        await clear_pending_call(jid)

    session_id = await ls.start_session("claude-sub", "owner")  # the dashboard side
    async with role.worker():
        assert await ls.expire_orphans("claude-sub", "owner") == 0
        assert (await ls.claim_requested("claude-sub", "owner")).id == session_id
        assert await ls.advance(session_id, (ls.STARTING,), state=ls.AWAITING,
                                verify_url="https://claude.ai/x", public_key=public_pem(new_key()))
    assert await ls.submit_code(session_id, "pasted-code") is None
    async with role.worker():
        assert await ls.take_code(session_id)
        assert await ls.finish(session_id, ls.DONE, "signed in")
        for logged_in in (True, False):                         # insert, then update
            await record_status("claude-sub", "owner",
                                LoginReport(logged_in, "a@example.test" if logged_in else None))
        assert await known_email("claude-sub", "owner") == "a@example.test"


@pg_only
async def test_everything_else_is_refused(role):
    await _project()
    async with get_session() as s:
        s.add(ApiKeyRow(provider="p", label="l", token_encrypted="sealed", scopes=[]))
        s.add(DeepJobRow(project_id=PID, capability="chat:fast", status="pending",
                         request={"messages": ["another client's prompt"]}))
    for sql in (
        "SELECT token_encrypted FROM api_keys",
        "SELECT count(*) FROM api_keys",
        "SELECT project_key_hash FROM public.projects",
        "SELECT count(*) FROM usage_log",
        "SELECT count(*) FROM audit_log",
        "SELECT data FROM deep_job_files",
        "UPDATE projects SET agent_enabled = true",
        "UPDATE public.projects SET agent_enabled = true",
        "INSERT INTO deep_jobs (project_id, capability, status, request) "
        f"VALUES ({PID}, 'chat:fast', 'pending', '{{}}')",
        "DELETE FROM deep_jobs",
        "UPDATE deep_jobs SET project_id = 1",
        "UPDATE agent_runs SET run_id = 1",
        "UPDATE agent_runs SET account_id = 'x'",
        "DELETE FROM agent_run_events",
        "DELETE FROM agent_login_status",
        "DROP TABLE agent_runs",
        "TRUNCATE agent_session_leases",
        "CREATE TABLE public.nope (x int)",
    ):
        await role.refused(sql)

    # the key hash and every other unneeded column read as NULL through the view
    assert await role.rows("SELECT id, project_key_hash, project_key_prefix, owner_email, "
                           "daily_cost_cap_usd FROM projects") == [(PID, None, None, None, 3.5)]
    # other projects' LLM jobs (no agent_runs row) do not exist for this role
    assert await role.rows("SELECT count(*) FROM deep_jobs") == [(0,)]
    assert await role.rows("UPDATE deep_jobs SET status = 'error'") == [("rowcount", 0)]

    reachable = await role.rows(
        "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'v', 'm', 'p') AND "
        "(has_table_privilege(c.oid, 'SELECT, INSERT, UPDATE, DELETE, TRUNCATE') "
        "OR has_any_column_privilege(c.oid, 'SELECT, INSERT, UPDATE'))")
    assert {r[0] for r in reachable} == {
        "deep_jobs", "agent_runs", "agent_run_events", "agent_session_leases", "deep_job_files",
        "agent_login_status", "agent_login_sessions", "broker_models", "broker_providers"}


@pg_only
async def test_other_roles_keep_every_job_and_new_project_columns_stay_masked(role):
    await _project()
    async with get_session() as s:
        s.add(DeepJobRow(project_id=PID, capability="chat:fast", status="pending", request={}))
    other = f"{role.name}_other"
    async with engine_mod._engine.connect() as conn:             # rolled back: nothing remains
        for sql in (f"CREATE ROLE {other}", f"GRANT SELECT ON deep_jobs TO {other}",
                    f"SET LOCAL ROLE {other}"):
            await conn.execute(text(sql))
        assert await conn.scalar(text("SELECT count(*) FROM deep_jobs")) == 1
        await conn.rollback()

    async with get_session() as s:                              # a later migration
        await s.execute(text("ALTER TABLE public.projects ADD COLUMN probe_secret text"))
        await s.execute(text("UPDATE public.projects SET probe_secret = 'x'"))
    assert await role.rows("SELECT id, probe_secret FROM projects") == [(PID, None)]
