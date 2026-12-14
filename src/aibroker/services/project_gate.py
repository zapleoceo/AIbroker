"""Queued jobs of a deactivated (or deleted) project never reach a provider.

Request auth checks `projects.is_active` only at submit, and a queued job outlives it. Every
worker path asks here: the dispatcher (services/job_queue.py) at claim, `run_attempt` before each
provider attempt of a queued job, and the agent executor before the CLI is started.

The agent workers' restricted DB role reads `projects` through a view where `is_active` is NULL
(infra/agent-db-role/role.sql). NULL means "cannot tell", so such a worker refuses nothing; the
dispatcher ends those projects' pending agent runs (agent/runs.fail_disabled_project_runs).
"""
from __future__ import annotations

import contextlib
from collections.abc import Iterator
from contextvars import ContextVar
from dataclasses import dataclass

from aibroker.db import get_session
from aibroker.db.models import ProjectRow

PROJECT_DISABLED = "project_disabled"
# Disabled after a call went out: the job must not read as "never sent, not charged".
SENT_CALL_NOT_RETRIED = "sent_call_not_retried"


@dataclass
class QueuedJob:
    """What the provider attempts of one claimed job did."""
    call_sent: bool = False


_queued_job: ContextVar[QueuedJob | None] = ContextVar("queued_job", default=None)


class ProjectDisabled(Exception):
    """The project of a queued job was deactivated mid-walk: no further attempt."""


def is_disabled(project: ProjectRow | None) -> bool:
    """Gone, or known to be switched off. A masked (NULL) flag is not a refusal."""
    return project is None or project.is_active is False


async def project_enabled(project_id: int) -> bool:
    """The LIVE row; False for a project that is gone or known to be switched off."""
    async with get_session() as s:
        return not is_disabled(await s.get(ProjectRow, project_id))


@contextlib.contextmanager
def queued_job() -> Iterator[QueuedJob]:
    """Marks the provider attempts made inside as those of a queued job."""
    job = QueuedJob()
    token = _queued_job.set(job)
    try:
        yield job
    finally:
        _queued_job.reset(token)


def note_call_sent() -> None:
    """A provider call of the current queued job is about to leave."""
    if job := _queued_job.get():
        job.call_sent = True


async def check_queued_attempt(project_id: int) -> None:
    """ProjectDisabled when a queued job's project may no longer spend. A no-op for a
    synchronous call: request auth already guards it."""
    if _queued_job.get() is not None and not await project_enabled(project_id):
        raise ProjectDisabled(PROJECT_DISABLED)
