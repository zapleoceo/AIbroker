"""Read-only load of the agent-executor profile: its own slot budget, separate from the
ephemeral runs, so Office can decline an offer instead of queueing behind the broker."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from sqlalchemy import func, or_, select

from aibroker.agent.executor_profile import PROFILE_EXECUTOR, ExecutorProfileConfig
from aibroker.db import get_session
from aibroker.db.models import AgentRunRow, DeepJobRow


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
                   DeepJobRow.request["project_key"].as_string())
            .join(DeepJobRow, DeepJobRow.id == AgentRunRow.run_id)
            .where(AgentRunRow.outcome.is_(None),
                   DeepJobRow.request["profile"].as_string() == PROFILE_EXECUTOR))


async def project_key_in_flight(project_key: str, *, project_id: int | None = None,
                                idempotency_key: str | None = None) -> bool:
    """True while any unfinished agent-executor run (any capability) holds this project. The
    caller's own run under the same idempotency key does not count: its retry must dedupe."""
    query = (select(func.count()).select_from(AgentRunRow)
             .join(DeepJobRow, DeepJobRow.id == AgentRunRow.run_id)
             .where(AgentRunRow.outcome.is_(None),
                    DeepJobRow.request["profile"].as_string() == PROFILE_EXECUTOR,
                    DeepJobRow.request["project_key"].as_string() == project_key))
    if idempotency_key is not None:
        query = query.where(or_(AgentRunRow.project_id != project_id,
                                AgentRunRow.idempotency_key.is_(None),
                                AgentRunRow.idempotency_key != idempotency_key))
    async with get_session() as s:
        return bool((await s.execute(query)).scalar_one())


async def executor_capacity(cfg: ExecutorProfileConfig, capability: str) -> ExecutorCapacity:
    """`free` = profile slots minus unfinished executor runs of this capability (a run parked
    in waiting_quota still holds its slot and is counted in `waiting_quota` too). `projects`
    lists the configured keys no unfinished executor run of ANY capability holds."""
    async with get_session() as s:
        every = (await s.execute(_unfinished_executor_runs())).all()
    rows = [r for r in every if r[0] == capability]
    in_flight = len(rows)
    waiting = sum(1 for r in rows if (r[1] or 0) > 0)
    busy_projects = {r[2] for r in every}
    return ExecutorCapacity(
        profile=PROFILE_EXECUTOR, capability=capability, enabled=cfg.enabled, slots=cfg.slots,
        in_flight=in_flight, waiting_quota=waiting,
        free=max(0, cfg.slots - in_flight) if cfg.enabled else 0,
        projects=sorted(k for k in cfg.repos if k not in busy_projects))
