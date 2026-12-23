"""Which database user a container of the Claude executor has (infra/agent-db-role/role.sql).

Without AGENT_DATABASE_URL the workers use the owner of the database, a superuser: whoever reads that URL
in the container owns every table. The executor's containers therefore refuse any user but the worker role."""
from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from aibroker.db import get_session
from aibroker.db.models import ProjectRow

AGENT_DB_ROLE = "aibroker_agent"


async def database_role_problem() -> str | None:
    """None when this process is connected as the restricted worker role."""
    try:
        async with get_session() as s:
            user = (await s.execute(text("SELECT current_user"))).scalar_one()
    except (SQLAlchemyError, OSError) as exc:
        return f"the database user cannot be checked ({type(exc).__name__})"
    if user != AGENT_DB_ROLE:
        return f"the database user is not {AGENT_DB_ROLE} (AGENT_DATABASE_URL)"
    return None


def has_scopes(project: ProjectRow, needed: set[str], *, masked: bool = False) -> bool:
    """`masked` is a worker's own finding (`scopes_masked`). Without it a None refuses, like a missing scope."""
    if masked and project.allowed_scopes is None:
        return True
    return needed <= set(project.allowed_scopes or [])


async def scopes_masked(project: ProjectRow) -> bool:
    """The view of the worker role hides `projects.allowed_scopes`: the worker cannot tell, and relies on the
    API, which checked the scopes before it queued the run. None alone proves nothing (the column is NOT NULL,
    but a JSON null also reads as None), so the connected role must be the restricted one."""
    return project.allowed_scopes is None and await database_role_problem() is None
