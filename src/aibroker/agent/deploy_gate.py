"""Keeps a deploy apart from executor runs: it would stop them half-way, and they start again from zero.

infra/aibroker-deploy.sh writes this lease (agent/lock.py), waits until no executor run is on, then
replaces the workers. Meanwhile they claim no new executor run; chats and other short runs go on. The
script renews the lease and removes it at its end. When it dies the lease expires and claims resume.
"""
from __future__ import annotations

from sqlalchemy import select

from aibroker.agent.lock import lease_live
from aibroker.db import get_session
from aibroker.db.models import AgentRunRow

LEASE = ("__deploy__", "executor-runs")      # the same two values are in infra/aibroker-deploy.sh


async def deploy_waiting() -> bool:
    return await lease_live(*LEASE)


async def executor_runs_among(run_ids: list[int]) -> list[int]:
    async with get_session() as s:
        return list((await s.execute(select(AgentRunRow.run_id).where(
            AgentRunRow.run_id.in_(run_ids), AgentRunRow.executor_project_key.is_not(None)))).scalars())
