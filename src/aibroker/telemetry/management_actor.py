"""Who is behind a management request: the owner console, or an agent of Vera's MCP hub."""
from __future__ import annotations

import re
from contextvars import ContextVar

HUB = "hub"
_AGENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}")
_hub_actor: ContextVar[str | None] = ContextVar("management_hub_actor", default=None)


def set_console() -> None:
    _hub_actor.set(None)


def set_hub(agent: str | None) -> None:
    """`agent` is the name the hub verified by the agent's own token (X-Vera-Hub-Agent)."""
    _hub_actor.set(f"{HUB}:{agent}" if agent and _AGENT.fullmatch(agent) else HUB)


def is_hub() -> bool:
    return _hub_actor.get() is not None


def management_actor(console: str = "console:owner") -> str:
    """The audit actor: `hub:<agent>` for the hub key, else the console's own name."""
    return _hub_actor.get() or console
