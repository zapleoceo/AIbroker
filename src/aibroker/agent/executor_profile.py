"""Profile "agent-executor": a persistent per-project workspace with the project's repo in it.

Server config is the only source of what the profile may touch: which broker projects may use it,
which repos (one per Office project key) it clones and with which NAMED credential, and the
fixed tool list. A caller names a project key and nothing else. See docs/agent-runs.md.
"""
from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aibroker.agent.tools import tool_problem
from aibroker.config import get_settings

log = logging.getLogger(__name__)

PROFILE_EPHEMERAL = "ephemeral"
PROFILE_EXECUTOR = "agent-executor"
# Codex serves any bound project: its sandbox denies the deploy keys, the git stores and the other
# workspaces to the run. Claude is enabled separately by AGENT_EXECUTOR_CLAUDE_PROJECT; * serves every
# bound repo. Claude Code has no such sandbox, so its container has no deploy keys or git stores and its
# runs get file tools only, no shell (agent/claude_executor.py, agent/tools.py).
EXECUTOR_CAPABILITIES = frozenset({"agent:codex"})
OPENCODE_EXECUTOR_MODEL = "opencode-go/kimi-k3.1-pro"
OPENCODE_EXECUTOR_ACCOUNT = "owner"
CLAUDE_EXECUTOR_ACCOUNT = "claude-2"      # the login of that container (owner decision 22.12)
PROJECT_KEY_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,62}$"
_KEY = re.compile(PROJECT_KEY_PATTERN)
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")
_BRANCH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,99}$")
# a deploy-key SSH remote of github.com only (owner decision 13.12: no PAT); file:// for tests
_URL = re.compile(r"^(git@github\.com:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\.git|file:///[^\s]+)$")


class ExecutorProfileRefused(Exception):
    """Submit refused for the agent-executor profile; `status` is the HTTP status to answer."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class ExecutorRepo:
    project_key: str
    url: str
    credential: str | None = None
    branch: str = "master"
    # the broker projects bound to THIS repo (Dot #9027): a project may submit only its own repos
    project_ids: frozenset[int] = frozenset()

    @property
    def slug(self) -> str:
        """owner/name of the remote (its last two path parts)."""
        return "/".join(re.split(r"[:/]", self.url.removesuffix(".git"))[-2:])


@dataclass(frozen=True)
class ContinuedBranch:
    """The branch of an earlier run that this run goes on with, and the commit it must be at."""
    branch: str
    sha: str


def continued_branch(request: Mapping[str, Any], repo: ExecutorRepo) -> ContinuedBranch | None:
    """`base_branch` and `base_sha` of a run request; None without them, ValueError when refused. Only
    valid non-default branches in the bound repository are accepted.
    Checked again wherever git gets them: the workers' database role can rewrite a request."""
    branch, sha = request.get("base_branch"), request.get("base_sha")
    if branch is None and sha is None:
        return None
    if not isinstance(branch, str) or not isinstance(sha, str):
        raise ValueError("base_branch and base_sha must be given together")
    parts = branch.split("/")
    if (branch in {repo.branch, "main", "master"} or not _BRANCH.fullmatch(branch)
            or branch.startswith("refs/") or ".." in branch or "//" in branch
            or any(part.startswith(".") or part.endswith((".", ".lock")) or not part for part in parts)
            or branch.startswith("office/") and not branch.startswith(f"office/{repo.project_key}/")):
        raise ValueError("base_branch must be a valid non-default PR branch of this project")
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
        raise ValueError("base_sha must be a full commit id")
    return ContinuedBranch(branch, sha)


@dataclass(frozen=True)
class ExecutorProfileConfig:
    workspace_root: str
    repos: dict[str, ExecutorRepo]
    credentials_dir: str
    allowed_tools: tuple[str, ...]
    git_timeout_s: float
    min_free_mb: int = 0
    max_workspace_mb: int = 20480
    claude_project: str = ""
    opencode_enabled: bool = False

    @property
    def project_ids(self) -> frozenset[int]:
        """Every broker project bound to at least one repo."""
        return frozenset().union(*(r.project_ids for r in self.repos.values()))

    @property
    def enabled(self) -> bool:
        """Off while no repo is bound to any project (all project_ids empty)."""
        return bool(self.project_ids)

    def allows(self, capability: str) -> bool:
        return (capability == "agent:opencode" and self.opencode_enabled) or capability in EXECUTOR_CAPABILITIES or (
            capability == "agent:claude" and (self.claude_project == "*" or self.claude_project in self.repos))

    def enabled_for(self, capability: str) -> bool:
        return self.enabled and self.allows(capability)

    def serves(self, capability: str, project_key: str) -> bool:
        """Claude serves all configured repos with *, or its legacy named project."""
        if capability == "agent:opencode":
            return project_key != self.claude_project
        if capability == "agent:claude":
            return self.claude_project == "*" or (bool(self.claude_project) and project_key == self.claude_project)
        return True

    def repo_for(self, project_id: int, project_key: str | None) -> ExecutorRepo | None:
        """The repo only if THIS project is bound to it; read again at submit and at worker
        start, so removing the binding from the config revokes runs not yet started."""
        repo = self.repos.get(project_key or "")
        return repo if repo is not None and project_id in repo.project_ids else None

    def keys_of(self, project_id: int) -> list[str]:
        return sorted(k for k, r in self.repos.items() if project_id in r.project_ids)


def parse_repos(raw: str, *, allow_file_remotes: bool = False) -> dict[str, ExecutorRepo]:
    """AGENT_EXECUTOR_REPOS -> repos by key. Malformed or unsafe -> {} (the profile is off)."""
    try:
        data = json.loads(raw or "{}")
        if not isinstance(data, dict):
            raise ValueError("not an object")
        out: dict[str, ExecutorRepo] = {}
        for key, spec in data.items():
            ids = spec["project_ids"]
            # [] is an explicit "nobody": the repo stays configured, every run of it is refused
            if not isinstance(ids, list) or not all(
                    isinstance(i, int) and not isinstance(i, bool) and i > 0 for i in ids):
                raise ValueError(f"repo {key!r}: project_ids must list broker project ids")
            repo = ExecutorRepo(project_key=key, url=spec["url"], credential=spec.get("credential"),
                                branch=spec.get("branch", "master"), project_ids=frozenset(ids))
            if repo.url.startswith("file://") and not allow_file_remotes:
                raise ValueError(f"repo {key!r}: file:// remotes are for tests only")
            if not (_KEY.match(key) and _URL.match(repo.url) and _BRANCH.match(repo.branch)):
                raise ValueError(f"repo {key!r}: bad key, url or branch")
            if repo.url.startswith("git@") and repo.credential is None:
                raise ValueError(f"repo {key!r}: an ssh remote needs its deploy key name")
            if repo.credential is not None and (not _NAME.match(repo.credential)
                                                or repo.credential == "known_hosts"):
                raise ValueError(f"repo {key!r}: bad credential name")
            out[key] = repo
        return out
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        log.error("AGENT_EXECUTOR_REPOS is malformed (%s): agent-executor profile is off", exc)
        return {}


def parse_tools(raw: str) -> tuple[str, ...]:
    """The fixed tool list; one refused entry disables all of it (never a partial list)."""
    tools = tuple(t.strip() for t in raw.split(",") if t.strip())
    bad = [t for t in tools if tool_problem(t)]
    if bad:
        log.error("AGENT_EXECUTOR_ALLOWED_TOOLS has refused entries %s: no tools", bad)
        return ()
    return tools


def claude_executor_project() -> str:
    """Claude executor selector: * for every bound repo, a project key, or empty for off."""
    return get_settings().AGENT_EXECUTOR_CLAUDE_PROJECT.strip()


def reserved_accounts() -> frozenset[str]:
    """Claude logins ordinary runs may not use: the executor's, also while its container is not ready."""
    return frozenset({CLAUDE_EXECUTOR_ACCOUNT}) if claude_executor_project() else frozenset()


def reserved_run_problem(account_id: str, project_key: str | None) -> str | None:
    """Why an agent:claude run may not run on this login. The login and the project belong together."""
    project = claude_executor_project()
    executor_run = project_key is not None if project == "*" else project_key == project
    if not project or (account_id == CLAUDE_EXECUTOR_ACCOUNT) == executor_run:
        return None
    return (f"account {CLAUDE_EXECUTOR_ACCOUNT} is reserved for agent-executor runs of {project} "
            "(AGENT_EXECUTOR_CLAUDE_PROJECT)")


def claude_account_problem(capability: str, account_id: str, profile: str) -> tuple[int, str] | None:
    """(HTTP status, text) when a submitted run names the wrong Claude login for its profile."""
    reserved = reserved_accounts()
    if capability != "agent:claude" or not reserved:
        return None
    if profile == PROFILE_EXECUTOR:
        return None if account_id in reserved else (
            422, f"agent:claude executor runs use account {CLAUDE_EXECUTOR_ACCOUNT}")
    return (503, f"account {account_id} is reserved for the agent-executor "
                 "(AGENT_EXECUTOR_CLAUDE_PROJECT)") if account_id in reserved else None


def uses_agent_git(capability: str) -> bool:
    """Git runs in agent-git and not in this worker: always for Claude, for Codex once it is switched."""
    return capability in {"agent:claude", "agent:opencode"} or get_settings().AGENT_EXECUTOR_GIT == "agent-git"


def parallel_runs(capability: str) -> bool:
    """Slot-aware paths: Claude in all-repo mode, or Codex with local git."""
    return (capability == "agent:claude" and claude_executor_project() == "*") or (
        capability in EXECUTOR_CAPABILITIES and not uses_agent_git(capability))


def executor_profile_config() -> ExecutorProfileConfig:
    s = get_settings()
    return ExecutorProfileConfig(
        workspace_root=s.AGENT_EXECUTOR_WORKSPACE_ROOT,
        repos=parse_repos(s.AGENT_EXECUTOR_REPOS,
                          allow_file_remotes=s.AGENT_EXECUTOR_ALLOW_FILE_REMOTES),
        credentials_dir=s.AGENT_EXECUTOR_CREDENTIALS_DIR,
        allowed_tools=parse_tools(s.AGENT_EXECUTOR_ALLOWED_TOOLS),
        git_timeout_s=s.AGENT_EXECUTOR_GIT_TIMEOUT_S, min_free_mb=s.AGENT_EXECUTOR_MIN_FREE_MB,
        max_workspace_mb=s.AGENT_EXECUTOR_MAX_WORKSPACE_MB, claude_project=claude_executor_project(),
        opencode_enabled=s.AGENT_EXECUTOR_OPENCODE_ENABLED and s.opencode_runs)


def check_executor_submit(cfg: ExecutorProfileConfig, project_id: int, capability: str,
                          project_key: str | None, allowed_tools: list[str]) -> list[str]:
    """The tool list the run gets, or ExecutorProfileRefused. Codex is sandboxed to the
    workspace by its own profile, so it gets no tool list (as on the ephemeral path)."""
    if not cfg.enabled:
        raise ExecutorProfileRefused(503, "agent-executor profile is not enabled")
    if not cfg.enabled_for(capability):
        raise ExecutorProfileRefused(503, f"agent-executor is not enabled for {capability}")
    if project_id not in cfg.project_ids:
        raise ExecutorProfileRefused(403, "project is not allowed to use the agent-executor profile")
    if not project_key or project_key not in cfg.repos:
        raise ExecutorProfileRefused(422, "project_key is not a configured executor project")
    if cfg.repo_for(project_id, project_key) is None:
        raise ExecutorProfileRefused(403, "this project is not bound to that project_key")
    if not cfg.serves(capability, project_key):
        raise ExecutorProfileRefused(422, f"project_key {project_key} is not served by {capability}")
    if allowed_tools:
        raise ExecutorProfileRefused(422, "agent-executor runs use the profile's tool list; "
                                          "allowed_tools must be empty")
    return profile_tools(capability, cfg)


def profile_tools(capability: str, cfg: ExecutorProfileConfig | None = None) -> list[str]:
    """The server-side tool list of an agent-executor run, whatever the stored request
    says: the executor applies it again at start, so a request written around the
    submit check cannot widen it. Codex gets none (sandboxed by its own profile)."""
    if capability in {"agent:codex", "agent:opencode"}:
        return []
    return list((cfg or executor_profile_config()).allowed_tools)


def project_workspace_path(root: str, project_key: str, slot: int = 1) -> Path:
    """root/<project_key>, and root/<project_key>.<slot> for the runs beside the first one. Never shared
    between projects: a key has no dot."""
    if not _KEY.match(project_key):
        raise ValueError(f"bad project key {project_key!r}")
    return Path(root) / (project_key if slot == 1 else f"{project_key}.{slot}")


def opencode_workspace_mounted(root: Path) -> bool:
    """Require the private writable named volume, not an image directory.
    mountinfo also recognises same-device bind mounts, unlike os.path.ismount.
    """
    try:
        mounted = any(line.split()[4] == str(root) for line in Path("/proc/self/mountinfo").read_text().splitlines())
    except (OSError, IndexError):
        return False
    return mounted and os.access(root, os.W_OK | os.X_OK)
