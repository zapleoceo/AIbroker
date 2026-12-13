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


@dataclass(frozen=True)
class ExecutorProfileConfig:
    project_ids: frozenset[int]
    workspace_root: str
    repos: dict[str, ExecutorRepo]
    credentials_dir: str
    allowed_tools: tuple[str, ...]
    slots: int
    git_timeout_s: float

    @property
    def enabled(self) -> bool:
        return bool(self.project_ids) and bool(self.repos) and self.slots > 0


def parse_repos(raw: str) -> dict[str, ExecutorRepo]:
    """AGENT_EXECUTOR_REPOS -> repos by key. Malformed or unsafe -> {} (the profile is off)."""
    try:
        data = json.loads(raw or "{}")
        if not isinstance(data, dict):
            raise ValueError("not an object")
        out: dict[str, ExecutorRepo] = {}
        for key, spec in data.items():
            repo = ExecutorRepo(project_key=key, url=spec["url"], credential=spec.get("credential"),
                                branch=spec.get("branch", "master"))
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
    ids = frozenset(int(p) for p in s.AGENT_EXECUTOR_PROJECT_IDS.split(",") if p.strip().isdigit())
    return ExecutorProfileConfig(
        project_ids=ids, workspace_root=s.AGENT_EXECUTOR_WORKSPACE_ROOT,
        repos=parse_repos(s.AGENT_EXECUTOR_REPOS), credentials_dir=s.AGENT_EXECUTOR_CREDENTIALS_DIR,
        allowed_tools=parse_tools(s.AGENT_EXECUTOR_ALLOWED_TOOLS), slots=s.AGENT_EXECUTOR_SLOTS,
        git_timeout_s=s.AGENT_EXECUTOR_GIT_TIMEOUT_S)


def check_executor_submit(cfg: ExecutorProfileConfig, project_id: int, capability: str,
                          project_key: str | None, allowed_tools: list[str]) -> list[str]:
    """The tool list the run gets, or ExecutorProfileRefused. Codex is sandboxed to the
    workspace by its own profile, so it gets no tool list (as on the ephemeral path)."""
    if not cfg.enabled:
        raise ExecutorProfileRefused(503, "agent-executor profile is not enabled")
    if project_id not in cfg.project_ids:
        raise ExecutorProfileRefused(403, "project is not allowed to use the agent-executor profile")
    if not project_key or project_key not in cfg.repos:
        raise ExecutorProfileRefused(422, "project_key is not a configured executor project")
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
