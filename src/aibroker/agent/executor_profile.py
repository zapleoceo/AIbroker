"""Profile "agent-executor": a persistent per-project workspace with the project's repo in it.

Server config is the only source of what the profile may touch: which broker projects may use it,
which repos (one per Office project key) it clones and with which NAMED credential, and the
fixed tool list. A caller names a project key and nothing else. See docs/agent-runs.md.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from aibroker.agent.tools import tool_problem
from aibroker.config import get_settings

log = logging.getLogger(__name__)

PROFILE_EPHEMERAL = "ephemeral"
PROFILE_EXECUTOR = "agent-executor"
# Only Codex: its sandbox denies the deploy keys, the git stores and the other workspaces to the run.
# Claude Code has no such boundary, and its workers have no executor volume or key. A constant, not a
# setting: turning it on needs the isolation of docs/agent-runs.md ("Claude support"), not a flag.
EXECUTOR_CAPABILITIES = frozenset({"agent:codex"})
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
class ExecutorProfileConfig:
    workspace_root: str
    repos: dict[str, ExecutorRepo]
    credentials_dir: str
    allowed_tools: tuple[str, ...]
    slots: int
    git_timeout_s: float
    min_free_mb: int = 0
    max_workspace_mb: int = 2048

    @property
    def project_ids(self) -> frozenset[int]:
        """Every broker project bound to at least one repo."""
        return frozenset().union(*(r.project_ids for r in self.repos.values()))

    @property
    def enabled(self) -> bool:
        """Off while no repo is bound to any project (all project_ids empty) or no slots."""
        return bool(self.project_ids) and self.slots > 0

    def enabled_for(self, capability: str) -> bool:
        return self.enabled and capability in EXECUTOR_CAPABILITIES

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


def executor_profile_config() -> ExecutorProfileConfig:
    s = get_settings()
    return ExecutorProfileConfig(
        workspace_root=s.AGENT_EXECUTOR_WORKSPACE_ROOT,
        repos=parse_repos(s.AGENT_EXECUTOR_REPOS,
                          allow_file_remotes=s.AGENT_EXECUTOR_ALLOW_FILE_REMOTES),
        credentials_dir=s.AGENT_EXECUTOR_CREDENTIALS_DIR,
        allowed_tools=parse_tools(s.AGENT_EXECUTOR_ALLOWED_TOOLS), slots=s.AGENT_EXECUTOR_SLOTS,
        git_timeout_s=s.AGENT_EXECUTOR_GIT_TIMEOUT_S, min_free_mb=s.AGENT_EXECUTOR_MIN_FREE_MB,
        max_workspace_mb=s.AGENT_EXECUTOR_MAX_WORKSPACE_MB)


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
    if allowed_tools:
        raise ExecutorProfileRefused(422, "agent-executor runs use the profile's tool list; "
                                          "allowed_tools must be empty")
    return profile_tools(capability, cfg)


def profile_tools(capability: str, cfg: ExecutorProfileConfig | None = None) -> list[str]:
    """The server-side tool list of an agent-executor run, whatever the stored request
    says: the executor applies it again at start, so a request written around the
    submit check cannot widen it. Codex gets none (sandboxed by its own profile)."""
    if capability == "agent:codex":
        return []
    return list((cfg or executor_profile_config()).allowed_tools)


def project_workspace_path(root: str, project_key: str) -> Path:
    """root/<project_key>: one directory per project, never shared between projects."""
    if not _KEY.match(project_key):
        raise ValueError(f"bad project key {project_key!r}")
    return Path(root) / project_key
