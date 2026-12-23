"""Does the project of a claimed run still hold the scopes of its queue? Asked right before the CLI starts.

The workers' database role sees projects.allowed_scopes as NULL (infra/agent-db-role/role.sql). It asks the
database function `agent_run_may_start` (migration 044) instead: yes or no, for one running run.
The function holds the same scope sets as QUEUE_SCOPES. It also refuses when the queue stored with the run is not
`queue`, the one of the request this worker is about to start."""
from __future__ import annotations

import asyncio
import logging

from sqlalchemy import text

from aibroker.db import get_session
from aibroker.db.models import ProjectRow
from aibroker.providers.subscriptions import QUEUE_SCOPES

log = logging.getLogger(__name__)

CHECK_TIMEOUT_S = 5.0


async def run_has_queue_scopes(run_id: int, project: ProjectRow, queue: str) -> bool | None:
    """None: no answer (function missing or refused, error, timeout, NULL). The caller must refuse."""
    if project.allowed_scopes is not None:       # a database user that sees the list
        return QUEUE_SCOPES[queue] <= set(project.allowed_scopes)
    try:
        async with asyncio.timeout(CHECK_TIMEOUT_S), get_session() as s:
            answer = (await s.execute(
                text("SELECT public.agent_run_may_start(CAST(:run_id AS bigint), CAST(:queue AS text))"),
                {"run_id": run_id, "queue": queue})).scalar_one()
    except Exception:  # noqa: BLE001 - no answer is a refusal, never a pass
        log.exception("scope check of run %s (%s) gave no answer", run_id, queue)
        return None
    return answer if isinstance(answer, bool) else None
