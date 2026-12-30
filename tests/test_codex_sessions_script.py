"""infra/aibroker-codex-sessions.py: only sessions with a known, finished and old enough last run go."""
from __future__ import annotations

import importlib.util
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from aibroker.db import engine
from aibroker.db.engine import get_session
from aibroker.db.models import AgentRunEventRow, AgentRunRow, DeepJobRow, ProjectRow

pg_only = pytest.mark.skipif("postgres" not in os.environ.get("DATABASE_URL", ""), reason="needs PostgreSQL")
SCRIPT = Path(__file__).resolve().parents[1] / "infra" / "aibroker-codex-sessions.py"
spec = importlib.util.spec_from_file_location("codex_sessions", SCRIPT)
script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(script)


def sid(n: int) -> str:
    return f"01a2c33b-0000-7000-8000-{n:012d}"


OK, FAILED, RECENT, LIVE, CARD, UNKNOWN = map(sid, range(6))


@pytest.fixture
def host(monkeypatch):
    """The answers of docker; `deleted` is what really went."""
    class Host:
        states = {OK: "due_ok|", FAILED: "due_failed|", RECENT: "recent|", LIVE: "live|", CARD: "due_ok|done,open"}
        broken: set[str] = set()
        deleted: list[str] = []
        asked = 0

    fake = Host()
    fake.states, fake.deleted = dict(Host.states), []

    def psql(container, database, sql):
        if database == "vera":
            return ["open"]
        fake.asked += 1
        return [f"{s}|{state}" for s, state in fake.states.items()]

    def files(*args):
        return "".join(f"1048576 rollout-2026-12-29T10-00-00-{s}.jsonl\n" for s in (*fake.states, UNKNOWN))

    def run(command, **_):
        assert command[:6] == ["docker", "exec", script.WORKER, "codex", "delete", "--force"]
        fake.deleted.append(command[6])
        return subprocess.CompletedProcess(command, int(command[6] in fake.broken))

    monkeypatch.setattr(script, "_psql", psql)
    monkeypatch.setattr(script, "_docker", files)
    monkeypatch.setattr(script.subprocess, "run", run)
    return fake


def test_without_delete_it_only_counts(host, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["x"])
    assert script.main() == 0
    out = capsys.readouterr().out
    for name in ("due_ok", "due_failed", "recent", "card_open", "live", "unknown"):
        assert f"{name}: 1 sessions, 1.0 MiB" in out
    assert host.deleted == []


def test_only_due_sessions_go(host, monkeypatch):
    monkeypatch.setattr("sys.argv", ["x", "--delete"])
    assert script.main() == 0
    assert host.deleted == [OK, FAILED]


def test_a_session_resumed_meanwhile_stays(host):
    host.states[OK] = "live|"
    assert script.delete([OK, FAILED]) == (1, 0)
    assert host.deleted == [FAILED]


def test_a_failed_delete_is_reported_and_the_rest_goes_on(host, monkeypatch):
    host.broken = {OK}
    monkeypatch.setattr("sys.argv", ["x", "--delete"])
    assert script.main() == 1
    assert host.deleted == [OK, FAILED]


def test_nothing_goes_when_a_database_does_not_answer(host, monkeypatch):
    def down(*_):
        raise subprocess.CalledProcessError(1, "docker")
    monkeypatch.setattr(script, "_psql", down)
    monkeypatch.setattr("sys.argv", ["x", "--delete"])
    with pytest.raises(subprocess.CalledProcessError):
        script.main()
    assert host.deleted == []


@pg_only
async def test_the_last_run_decides():
    now = datetime.now(UTC).replace(tzinfo=None)

    async def run(session, outcome, hours, status="done", *, resume=None, card=None, earlier=None):
        async with get_session() as s:
            job = DeepJobRow(project_id=1, capability="agent:codex", status=status, request={}, payload_hash="h",
                             completed_at=now - timedelta(hours=hours) if outcome else None)
            s.add(job)
            await s.flush()
            s.add(AgentRunRow(run_id=job.id, project_id=1, capability="agent:codex", task_id=card or "jobs",
                              account_id="owner", session_id=session, resume_session_id=resume, outcome=outcome,
                              executor_project_key="muai" if card else None,
                              last_event_at=now - timedelta(hours=hours)))
            if earlier:
                s.add(AgentRunEventRow(run_id=job.id, seq=1, ts=now, type="session.assigned",
                                       payload={"session_id": earlier}))
            await s.commit()

    async with get_session() as s:
        s.add(ProjectRow(id=1, name="p", project_key_hash="h", project_key_prefix="p"))
        await s.commit()
    await run("ok-25", "completed", 25)
    await run("ok-23", "completed", 23)
    await run("failed-55", "failed", 55, "error")
    await run("failed-57", "failed", 57, "error", earlier="retried-57")
    await run("cancelled-57", "cancelled", 57, "cancelled")
    await run("again", "completed", 90)
    await run("again", "failed", 30, resume="again")
    await run("waits", None, 90, "pending", resume="waits")
    await run("card", "completed", 25, card="card-1")

    async with engine._engine.connect() as c:
        rows = {r[0]: (r[1], r[2]) for r in await c.exec_driver_sql(script.SESSIONS_SQL)}
    assert rows == {
        "ok-25": ("due_ok", ""), "ok-23": ("recent", ""), "failed-55": ("recent", ""),
        "failed-57": ("due_failed", ""), "retried-57": ("due_failed", ""), "cancelled-57": ("due_failed", ""),
        "again": ("recent", ""), "waits": ("live", ""), "card": ("due_ok", "card-1"),
    }
