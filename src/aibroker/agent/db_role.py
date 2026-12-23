"""Which database user a container of the Claude executor has (infra/agent-db-role/role.sql).

Without AGENT_DATABASE_URL the workers use the owner of the database, a superuser: whoever reads that URL
in the container owns every table. The executor's containers therefore refuse any user but the worker role."""
from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from aibroker.db import get_session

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
