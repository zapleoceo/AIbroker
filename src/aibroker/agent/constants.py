"""Agent capabilities and the owner-only scope (docs/agent-runs.md)."""
from __future__ import annotations

from pathlib import Path

AGENT_CAPABILITIES = ("agent:codex", "agent:claude")
# Not in AGENT_CAPABILITIES, which are the lanes of the worker containers: the api runs this one itself
# (agent/opencode_cli.py, docs/opencode-login.md).
OPENCODE_CAPABILITY = "agent:opencode"
SUBSCRIPTION_CAPABILITIES = (*AGENT_CAPABILITIES, OPENCODE_CAPABILITY)
AGENT_SCOPE = "llm:agent"
# Private sockets between the API and the workers (agent/rpc.py); the Codex sandbox denies its own.
RPC_SOCKETS = {
    "agent:claude": Path("/run/aibroker-agent-rpc/claude/worker.sock"),
    "agent:codex": Path("/run/aibroker-agent-rpc/codex/worker.sock"),
}
# Sockets of agent-git (agent/git_service.py). The workers' one takes every call, the API's only
# health and the workspace check.
GIT_WORKER_SOCKET = Path("/run/aibroker-agent-git/worker/git.sock")
GIT_API_SOCKET = Path("/run/aibroker-agent-git/api/git.sock")
GIT_STORES_ROOT = Path("/var/lib/aibroker/git-stores")      # mounted in agent-git only


class AgentProjectNotAllowed(Exception):
    """The project is neither in AGENT_ALLOWED_PROJECT_IDS nor allowed on the dashboard
    (HTTP 403 agent_project_not_allowed)."""


def allowed_project_ids() -> frozenset[int]:
    """AGENT_ALLOWED_PROJECT_IDS as ints. Empty or unset -> nobody (fail closed); a token that
    is not an integer is ignored (never widens the list)."""
    from aibroker.config import get_settings
    out: set[int] = set()
    for part in get_settings().AGENT_ALLOWED_PROJECT_IDS.split(","):
        part = part.strip()
        if part.isdigit():
            out.add(int(part))
    return frozenset(out)


def project_allowed(project_id: int) -> bool:
    """In AGENT_ALLOWED_PROJECT_IDS, or "agent runs allowed" ticked on the dashboard
    (agent/project_access.py; a lazy import keeps this module free of the database layer)."""
    from aibroker.agent.project_access import access_for, snapshot_loaded
    if not snapshot_loaded():
        return False
    access = access_for(project_id)
    if access is not None and access.account_only:
        return access.enabled
    return project_id in allowed_project_ids() or (access is not None and access.enabled)
