"""Read-only load of the agent-executor profile: the concurrency of its worker lane and
the executor runs in it, so Office can decline an offer instead of queueing behind the broker."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from sqlalchemy import func, or_, select

from aibroker.agent.constants import OPENCODE_CAPABILITY
from aibroker.agent.executor_profile import (
    EXECUTOR_CAPABILITIES,
    PROFILE_EXECUTOR,
    ExecutorProfileConfig,
    parallel_runs,
)
from aibroker.agent.worker import concurrency_for
from aibroker.db import get_session
from aibroker.db.models import AgentRunRow


@dataclass(frozen=True)
class ExecutorCapacity:
    profile: str
    capability: str
    enabled: bool
    slots: int
    in_flight: int
    waiting_quota: int
    free: int
    projects: list[str]

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _unfinished_executor_runs() -> Any:
    return (select(AgentRunRow.capability, AgentRunRow.quota_waits,
                   AgentRunRow.executor_project_key)
            .where(AgentRunRow.outcome.is_(None), AgentRunRow.executor_project_key.is_not(None)))


def _rivals(capability: str) -> list[str]:
    """Capabilities whose unfinished run holds a project against `capability`. OpenCode works in a volume and
    a git namespace of its own (`_git_config`), so it meets only itself; `parallel_runs` meet nobody."""
    if parallel_runs(capability):
        return []
    if capability == OPENCODE_CAPABILITY:
        return [capability]
    return [c for c in EXECUTOR_CAPABILITIES | {"agent:claude"} if not parallel_runs(c)]


async def project_key_in_flight(project_key: str, capability: str, *, project_id: int | None = None,
                                idempotency_key: str | None = None) -> bool:
    """True while an unfinished run holds this project for `capability`: never for one with
    `parallel_runs`, whose runs hold nothing for the others either. The
    caller's own run under the same idempotency key does not count: its retry must dedupe.
    A fast pre-check only: the unique index of migration 046 closes the race for Claude."""
    rivals = _rivals(capability)
    if not rivals:
        return False
    query = (select(func.count()).select_from(AgentRunRow)
             .where(AgentRunRow.outcome.is_(None), AgentRunRow.capability.in_(rivals),
                    AgentRunRow.executor_project_key == project_key))
    if idempotency_key is not None:
        query = query.where(or_(AgentRunRow.project_id != project_id,
                                AgentRunRow.idempotency_key.is_(None),
                                AgentRunRow.idempotency_key != idempotency_key))
    async with get_session() as s:
        return bool((await s.execute(query)).scalar_one())


async def executor_capacity(cfg: ExecutorProfileConfig, capability: str,
                            project_id: int) -> ExecutorCapacity:
    """`slots` = AGENT_CONCURRENCY_* of the lane, `free` = slots minus unfinished executor runs of this capability (a run parked
    in waiting_quota still holds its slot and is counted in `waiting_quota` too). `projects`
    lists the keys bound to THIS project that can take one more run (`project_key_in_flight`).
    A capability the profile does not allow reads enabled=false, free=0."""
    enabled = cfg.enabled_for(capability)
    slots = 1 if capability == OPENCODE_CAPABILITY else concurrency_for(capability)
    async with get_session() as s:
        every = (await s.execute(_unfinished_executor_runs())).all()
    rows = [r for r in every if r[0] == capability]
    in_flight = len(rows)
    waiting = sum(1 for r in rows if (r[1] or 0) > 0)
    busy_projects = {r[2] for r in every if r[0] in _rivals(capability)}
    return ExecutorCapacity(
        profile=PROFILE_EXECUTOR, capability=capability, enabled=enabled, slots=slots,
        in_flight=in_flight, waiting_quota=waiting,
        free=max(0, slots - in_flight) if enabled else 0,
        projects=[k for k in cfg.keys_of(project_id)
                  if k not in busy_projects and (not enabled or cfg.serves(capability, k))])
