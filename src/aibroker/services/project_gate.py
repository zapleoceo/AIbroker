"""Queued jobs of a deactivated (or deleted) project never reach a provider.

Request auth checks `projects.is_active` only at submit, and a queued job outlives it. Every
worker path asks here: the dispatcher (services/job_queue.py) at claim, `run_attempt` before each
provider attempt of a queued job, and the agent executor before the CLI is started.
"""
from __future__ import annotations

import contextlib
from collections.abc import Iterator
from contextvars import ContextVar

from aibroker.db import get_session
from aibroker.db.models import ProjectRow

PROJECT_DISABLED = "project_disabled"

_queued_job: ContextVar[bool] = ContextVar("queued_job", default=False)


class ProjectDisabled(Exception):
    """The project of a queued job was deactivated mid-walk: no further attempt."""


async def project_enabled(project_id: int) -> bool:
    """The LIVE flag; a project that no longer exists is not enabled."""
    async with get_session() as s:
        project = await s.get(ProjectRow, project_id)
        return project is not None and bool(project.is_active)


@contextlib.contextmanager
def queued_job() -> Iterator[None]:
    """Marks the provider attempts made inside as those of a queued job."""
    token = _queued_job.set(True)
    try:
        yield
    finally:
        _queued_job.reset(token)


async def check_queued_attempt(project_id: int) -> None:
    """ProjectDisabled when a queued job's project may no longer spend. A no-op for a
    synchronous call: request auth already guards it."""
    if _queued_job.get() and not await project_enabled(project_id):
        raise ProjectDisabled(PROJECT_DISABLED)
