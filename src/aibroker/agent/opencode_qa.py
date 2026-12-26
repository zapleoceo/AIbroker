"""OpenCode Go in the chain that reviews the Office's pull requests (docs/opencode-login.md, "PR review").

`agent.office.qa` serves two callers of the same project, told apart by `workflow`: the PR review
("office-qa") and the dispatcher's second look ("server-dispatcher"). The owner puts the OpenCode step
into the stored chain like any other step; only the PR review runs it, every other request runs the chain
without it. Whatever keeps OpenCode from answering leaves the job to the other steps.
"""
from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import or_, select

from aibroker.agent import login_sessions as ls
from aibroker.agent.account_choices import OPENCODE
from aibroker.agent.accounts import quota_resets
from aibroker.agent.constants import AGENT_SCOPE, OPENCODE_CAPABILITY, project_allowed
from aibroker.agent.login_status import LOGGED_OUT, verdict
from aibroker.agent.opencode_runner import MODEL
from aibroker.agent.opencode_runner import PROVIDER as CLI_PROVIDER
from aibroker.agent.policy import policy_for, policy_violation
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import (
    AgentLoginStatusRow,
    AgentRunRow,
    DeepJobRow,
    ProjectRow,
)
from aibroker.routing.queues import QueueStep, QueueVersion

log = logging.getLogger(__name__)
QUEUE = "agent.office.qa"
WORKFLOW = "office-qa"
PROJECT = 2                          # Vera, like the project of the other queue-only grants
_PREFIX = f"{OPENCODE.provider}/"
# What the caller reads from the answer. A reply without it fails the run, so the next model is asked.
VERDICT_FORMAT: dict[str, Any] = {"type": "json_schema", "json_schema": {"name": "verdict", "schema": {
    "type": "object", "required": ["approved", "reason"],
    "properties": {"approved": {"type": "boolean"}, "reason": {"type": "string", "pattern": r"\S"}}}}}


def is_opencode(model_id: str) -> bool:
    return model_id.startswith(_PREFIX)


def configured_model() -> str | None:
    """AGENT_OPENCODE_QA_MODEL as a routing id, or None: OpenCode or its runs are off, no usable model."""
    s = get_settings()
    name = s.AGENT_OPENCODE_QA_MODEL.strip()
    if not (s.AGENT_OPENCODE_ENABLED and s.AGENT_OPENCODE_RUNS_ENABLED and name):
        return None
    cli_model = name if "/" in name else f"{CLI_PROVIDER}/{name}"
    if not MODEL.fullmatch(cli_model):
        log.error("AGENT_OPENCODE_QA_MODEL is not an %s model: PR reviews skip OpenCode", CLI_PROVIDER)
        return None
    return _PREFIX + cli_model.split("/", 1)[1]


def _is_review(project_id: int, req: dict[str, Any]) -> bool:
    """A plain-text PR review that asks for a JSON verdict and leaves the models to the queue."""
    return (project_id == PROJECT and req.get("queue") == QUEUE and req.get("workflow") == WORKFLOW
            and req.get("key_tier") in (None, "auto")
            and not (req.get("model") or req.get("tools") or req.get("subscription_models"))
            and (req.get("response_format") or {}).get("type") == "json_object"
            and all(isinstance(m.get("content"), str) for m in req.get("messages") or []))


def for_request(queue: QueueVersion, project_id: int, req: dict[str, Any]) -> QueueVersion:
    """`queue` as this request runs it: the OpenCode steps stay only for a PR review."""
    left = tuple(s for s in queue.steps if s.provider != OPENCODE.provider)
    if len(left) == len(queue.steps) or (queue.name == QUEUE and _is_review(project_id, req)):
        return queue
    removed_ms = queue.steps_ms - sum(s.timeout_ms for s in left)
    return replace(queue, steps=left, deadline_ms=max(1, queue.deadline_ms - removed_ms))


def step_problems(i: int, step: QueueStep, queue: QueueVersion) -> list[str]:
    """The rules of a stored OpenCode step. The switches and the model setting are not among them: with
    OpenCode off the chain stays valid and its other steps answer."""
    out: list[str] = []
    if queue.name != QUEUE:
        out.append(f"step {i}: OpenCode only reviews pull requests, in the chain {QUEUE}")
    if not (step.model or "").startswith(_PREFIX) or not MODEL.fullmatch(
            f"{CLI_PROVIDER}/{(step.model or '').removeprefix(_PREFIX)}"):
        out.append(f"step {i}: an OpenCode step needs a model: '{_PREFIX}<id>'")
    if step.follow_latest:
        out.append(f"step {i}: follow_latest is not available for OpenCode")
    if all(s.provider == OPENCODE.provider for s in queue.steps):
        out.append(f"step {i}: OpenCode needs a step of another model beside it")
    return out


def chain_models(queue_name: str) -> list[dict[str, Any]]:
    """What the chain editor offers for this chain on top of the model catalog. Not in the catalog itself:
    no other chain, project or request may use it."""
    if queue_name != QUEUE or (model := configured_model()) is None:
        return []
    return [{"id": model, "name": f"OpenCode Go · {model.removeprefix(_PREFIX)}", "owned_by": OPENCODE.provider,
             "billing_type": "subscription", "capabilities": ["chat:smart"], "available": True,
             "timeout_ms": max(1, get_settings().AGENT_OPENCODE_QA_TIMEOUT_S) * 1000}]


def _closed(project_id: int, model_id: str) -> str | None:
    """The grant of this one route: the owner's settings name the model, no project policy has to."""
    if configured_model() != model_id:
        return "OpenCode reviews are off or use another model"
    if project_id != PROJECT or not project_allowed(project_id) or policy_for(project_id) is None:
        return "project may not use agent runs"
    return None


async def problem(project: ProjectRow, model_id: str) -> str | None:
    """Why OpenCode cannot take a review now (None: it can). Read-only and quick: a state that cannot be
    read is a reason too. The limits are checked by the run itself."""
    if closed := _closed(project.id, model_id):
        return closed
    if AGENT_SCOPE not in (project.allowed_scopes or []):
        return "project may not use agent runs"
    account = (OPENCODE.provider, OPENCODE.account_id)
    now = datetime.now(UTC).replace(tzinfo=None)
    try:
        async with get_session() as s:
            login = await s.get(AgentLoginStatusRow, account)
            taken = await s.scalar(select(DeepJobRow.id).where(
                DeepJobRow.capability == OPENCODE_CAPABILITY,
                or_(DeepJobRow.status == "running", (DeepJobRow.status == "pending") & or_(
                    DeepJobRow.run_after.is_(None), DeepJobRow.run_after <= now))).limit(1))
        sign_in = await ls.latest_session(*account)
        paused = await quota_resets([OPENCODE.account_id], OPENCODE_CAPABILITY, now)
    except Exception as exc:  # noqa: BLE001 - the next model still reviews
        return f"OpenCode state unavailable: {type(exc).__name__}"
    if verdict(login, None, None, now)[0] == LOGGED_OUT:
        return "subscription account is logged out"
    if paused:
        return f"subscription account paused until {paused[OPENCODE.account_id].isoformat()}Z"
    if taken is not None or (sign_in is not None and sign_in.state in ls.ACTIVE):
        return "OpenCode is busy"
    return None


def run_problem(run: AgentRunRow, req: dict[str, Any]) -> tuple[str, str] | None:
    """The same grant once more, right before the run starts."""
    client = req.get("client_job") or {}
    original = client.get("fallback_request") or {}
    if (not _is_review(run.project_id, original) or client.get("model") != f"{_PREFIX}{run.model}"
            or run.account_id != OPENCODE.account_id):
        return "opencode_not_allowed", "not a PR review"
    closed = _closed(run.project_id, client["model"])
    return ("opencode_not_allowed", closed) if closed else None


def read_violation(project_id: int, capability: str, request: dict[str, Any]) -> str | None:
    """`policy_violation` for reading a run that exists. A review was started by the grant of this route, not
    by the project's models, so what `_move` stored in the job opens it. The switches and the model setting
    do not matter: a review that has started is read to its end. The project still needs a policy."""
    client = request.get("client_job") or {}
    if (project_id == PROJECT and capability == OPENCODE_CAPABILITY and client.get("workflow") == WORKFLOW
            and (client.get("route") or {}).get("queue") == QUEUE
            and request.get("account_id") == OPENCODE.account_id):
        return None if policy_for(project_id) is not None else "agent_policy_missing"
    return policy_violation(project_id, request.get("model"), request.get("account_id", ""), capability)
