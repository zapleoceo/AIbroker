"""Profile agent-executor on real PostgreSQL: concurrent Claude submits for one project key. The unique
partial index of migration 046 (not the submit pre-check) must leave exactly one unfinished run."""
from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace

import pytest
from sqlalchemy import func, insert, select

from aibroker.agent import events as ev
from aibroker.agent.constants import AGENT_SCOPE
from aibroker.agent.executor_profile import ExecutorProfileConfig, ExecutorRepo
from aibroker.agent.runs import ExecutorProjectBusy, ExecutorSlotsFull, append_event, create_run
from aibroker.auth import generate_project_key, hash_project_key
from aibroker.db import get_session
from aibroker.db.models import AgentRunRow, DeepJobRow, ProjectRow

pytestmark = pytest.mark.skipif(
    "postgres" not in os.environ.get("TEST_DATABASE_URL", ""),
    reason="requires isolated PostgreSQL *_test database",
)


async def _project(pid: int) -> SimpleNamespace:
    plain = generate_project_key()
    async with get_session() as s:
        await s.execute(insert(ProjectRow).values(
            id=pid, name=f"exec_pg_{pid}", project_key_hash=hash_project_key(plain),
            project_key_prefix=plain[:12], allowed_scopes=[AGENT_SCOPE], is_active=True, notes=""))
    return SimpleNamespace(id=pid, total_request_cap=None)


async def _submit(project: SimpleNamespace, idem: str, key: str = "vera3",
                  capability: str = "agent:claude", paths: list[str] | None = None,
                  executor: ExecutorProfileConfig | None = None) -> int:
    rid, _ = await create_run(
        project=project, capability=capability, prompt="p", task_id=idem, account_id="acc",
        session_id=None, idempotency_key=idem, wall_timeout_s=60, idle_timeout_s=60,
        allowed_tools=[], executor_project_key=key, executor_paths=paths, executor=executor)
    return rid


def _executor(*projects: SimpleNamespace) -> ExecutorProfileConfig:
    return ExecutorProfileConfig(
        workspace_root="", repos={"vera3": ExecutorRepo("vera3", "", project_ids=frozenset(p.id for p in projects))},
        credentials_dir="", allowed_tools=(), slots=5, git_timeout_s=60)


async def _unfinished(key: str) -> int:
    async with get_session() as s:
        return (await s.execute(select(func.count()).select_from(AgentRunRow).where(
            AgentRunRow.executor_project_key == key, AgentRunRow.outcome.is_(None)))).scalar_one()


async def test_concurrent_submits_leave_one_unfinished_run_per_project():
    projects = [await _project(19101), await _project(19102)]
    results = await asyncio.gather(
        *(_submit(projects[i % 2], f"office:{i}") for i in range(8)), return_exceptions=True)
    created = [r for r in results if isinstance(r, int)]
    assert len(created) == 1
    assert all(isinstance(r, ExecutorProjectBusy) for r in results if not isinstance(r, int))
    assert await _unfinished("vera3") == 1
    async with get_session() as s:     # a refused submit leaves no queue row behind
        jobs = (await s.execute(select(func.count()).select_from(DeepJobRow))).scalar_one()
    assert jobs == 1


async def test_concurrent_retries_with_one_idempotency_key_return_the_same_run():
    project = await _project(19103)
    results = await asyncio.gather(*(_submit(project, "office:same") for _ in range(6)))
    assert len(set(results)) == 1
    assert await _unfinished("vera3") == 1


async def test_a_finished_run_frees_the_project_key():
    project = await _project(19104)
    first = await _submit(project, "office:a")
    with pytest.raises(ExecutorProjectBusy):
        await _submit(project, "office:b")
    assert await _submit(project, "office:c", key="other") != first
    await append_event(first, ev.RunCancelled())
    assert await _submit(project, "office:b") != first
    assert await _unfinished("vera3") == 1


async def test_codex_concurrent_paths_reserve_parent_and_children_across_api_projects():
    projects = (await _project(19107), await _project(19108))
    executor = _executor(*projects)
    results = await asyncio.gather(
        _submit(projects[0], "office:parent", capability="agent:codex", paths=["src"], executor=executor),
        _submit(projects[1], "office:child", capability="agent:codex", paths=["src/sub/file.py"], executor=executor),
        return_exceptions=True,
    )
    assert await _unfinished("vera3") == 1
    assert sum(isinstance(r, ExecutorProjectBusy) for r in results) == 1


async def test_concurrent_submits_never_take_more_than_the_slots():
    projects = [await _project(19106), await _project(19107)]
    executor = _executor(*projects)
    results = await asyncio.gather(
        *(_submit(projects[i % 2], f"office:{i}", capability="agent:codex", paths=[f"src/{i}.py"], executor=executor)
          for i in range(12)),
        return_exceptions=True)
    assert sum(isinstance(r, int) for r in results) == 5 == await _unfinished("vera3")
    assert all(isinstance(r, ExecutorSlotsFull) for r in results if not isinstance(r, int))
    async with get_session() as s:     # a refused submit leaves no queue row behind
        assert (await s.execute(select(func.count()).select_from(DeepJobRow))).scalar_one() == 5


async def test_migration_036_applies_after_the_other_035_and_twice():
    """035 is taken by AIbroker #214 (deep_jobs.worker_deaths); 036 must apply on top of it,
    twice, in its own schema, and leave a VALID partial index (CONCURRENTLY needs autocommit)."""
    from pathlib import Path
    from uuid import uuid4

    from sqlalchemy import text

    from aibroker.db import engine as db_engine

    root = Path(__file__).resolve().parents[1] / "infra/sql/migrations"

    def read(name: str) -> list[str]:
        body = "\n".join(line for line in (root / name).read_text().splitlines()
                         if not line.lstrip().startswith("--"))
        return [s.strip() for s in body.split(";") if s.strip()]

    statements = read("036_agent_runs_executor_project.sql")
    schema = "exec036_" + uuid4().hex
    async with db_engine._engine.connect() as raw:
        conn = await raw.execution_options(isolation_level="AUTOCOMMIT")
        assert (await conn.scalar(text("SELECT current_database()"))).endswith("_test")
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        try:
            await conn.execute(text(f'SET search_path TO "{schema}"'))
            await conn.execute(text("CREATE TABLE deep_jobs (id BIGINT PRIMARY KEY)"))
            await conn.execute(text("CREATE TABLE agent_runs (run_id BIGINT PRIMARY KEY, "
                                    "outcome TEXT, capability TEXT)"))
            # AIbroker #214's 035, already applied
            await conn.execute(text("ALTER TABLE deep_jobs ADD COLUMN IF NOT EXISTS "
                                    "worker_deaths INTEGER NOT NULL DEFAULT 0"))
            for _ in range(2):
                for statement in statements:
                    await conn.execute(text(statement))
            valid = await conn.scalar(text(
                "SELECT indisvalid FROM pg_index WHERE indexrelid = "
                f"'\"{schema}\".ux_agent_runs_executor_project'::regclass"))
            assert valid is True
            await conn.execute(text("INSERT INTO agent_runs VALUES (1, NULL)"))
            for _ in range(2):          # 046 before the deploy, 047 after it
                for name in ("046_agent_runs_claude_executor_project.sql",
                             "047_drop_agent_runs_executor_project.sql"):
                    for statement in read(name):
                        await conn.execute(text(statement))
            assert list((await conn.execute(text(
                "SELECT indexname FROM pg_indexes WHERE indexname LIKE 'ux_agent_runs_%project' "
                f"AND schemaname = '{schema}'"))).scalars()) == ["ux_agent_runs_claude_executor_project"]
            cols = set((await conn.execute(text(
                "SELECT column_name FROM information_schema.columns "
                f"WHERE table_schema = '{schema}'"))).scalars())
            assert {"executor_project_key", "worker_deaths"} <= cols
        finally:
            await conn.execute(text("RESET search_path"))
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
