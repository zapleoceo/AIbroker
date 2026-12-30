"""Agent capabilities and the owner-only scope (docs/agent-runs.md)."""
from __future__ import annotations

from pathlib import Path

AGENT_CAPABILITIES = ("agent:codex", "agent:claude")
# Not in AGENT_CAPABILITIES, which are the lanes of the worker containers: the api runs this one itself
# (agent/opencode_cli.py, docs/opencode-login.md).
OPENCODE_CAPABILITY = "agent:opencode"
SUBSCRIPTION_CAPABILITIES = (*AGENT_CAPABILITIES, OPENCODE_CAPABILITY)
AGENT_SCOPE = "llm:agent"
DEFAULT_DEADLINE_S = 7 * 24 * 3600     # overall limit of a run from its creation, quota waits included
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
    """The dashboard has not enabled the project (HTTP 403 agent_project_not_allowed)."""


def allowed_project_ids() -> frozenset[int]:
    """Project ids enabled on the dashboard."""
    from aibroker.agent.project_access import enabled_project_ids
    return enabled_project_ids()


def project_allowed(project_id: int) -> bool:
    """The dashboard is the project admission authority."""
    from aibroker.agent.project_access import snapshot_loaded
    return snapshot_loaded() and project_id in allowed_project_ids()
