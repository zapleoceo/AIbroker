"""Which subscription serves a subscription-first chat job now (services/subscription_primary.py).

A lane lists subscription models in preference order: a SUBSCRIPTION_PRIMARY entry of the project
(`"model"` or `"models"`), else, for chat:batch only, the lane default CHAT_BATCH_SUBSCRIPTION_MODELS
(owner 2026-12-18: mass text analytics run on a flat-rate Codex or Claude subscription, then gemini
free keys, then the gemini paid key). `choose` walks that list and returns the first model whose
route is on and verified, whose project policy allows it, whose account can serve now (billing
gate, login, no quota / account-down pause) and whose lane share has room; every skipped model
leaves a short reason. A model the job already tried (`tried_models`) is never picked again, so a
failed Codex run goes to Claude before the API walk. Generic: any lane (vision included) can list
models here.
"""
from __future__ import annotations

import functools
import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from aibroker.agent.accounts import pick_account, quota_resets
from aibroker.agent.billing import paid_continuation_refusal
from aibroker.agent.constants import AGENT_SCOPE, project_allowed
from aibroker.agent.login_status import LOGGED_OUT, verdict
from aibroker.agent.policy import policy_for, policy_violation
from aibroker.agent.subscription_job import response_format_problem
from aibroker.config import get_settings
from aibroker.db.engine import get_session
from aibroker.db.models import AgentLoginStatusRow, ProjectRow
from aibroker.providers.job_contract import SUBSCRIPTION_ROLES
from aibroker.providers.subscription_families import subscription_family
from aibroker.providers.subscriptions import (
    PROVIDERS,
    subscription_model,
    subscription_model_verified,
    verified_subscription_ids,
)
from aibroker.routing.queues import QueueStep

log = logging.getLogger(__name__)

CODEX_ACCOUNT = "owner"          # Codex has a single login
BATCH_LANE = "chat:batch"


@dataclass(frozen=True)
class Candidate:
    """One subscription model that may take the job now, on this account."""
    model_id: str                # e.g. "codex-sub/gpt-6.1-sol"
    provider: str                # codex-sub / claude-sub
    capability: str              # agent:codex / agent:claude
    account_id: str

    @property
    def cli_model(self) -> str:
        return self.model_id.split("/", 1)[1]


@dataclass
class Choice:
    """What `choose` found: the candidate (or None), why each other model was skipped, and
    whether a model was usable but only its lane share was full (the caller may wait)."""
    candidate: Candidate | None = None
    skipped: list[str] = field(default_factory=list)
    lane_full: bool = False


@functools.lru_cache(maxsize=4)
def _parse_list(raw: str) -> tuple[str, ...]:
    try:
        value = json.loads(raw)
    except ValueError:
        log.error("CHAT_BATCH_SUBSCRIPTION_MODELS is not valid JSON: the batch lane goes "
                  "straight to the API walk")
        return ()
    return tuple(v for v in value if isinstance(v, str)) if isinstance(value, list) else ()


def lane_default_models(capability: str) -> tuple[str, ...]:
    """The lane's own subscription list (chat:batch only), used when no project entry lists it."""
    if capability != BATCH_LANE:
        return ()
    return _parse_list(get_settings().CHAT_BATCH_SUBSCRIPTION_MODELS or "[]")


def entry_models(entry: dict[str, Any]) -> tuple[str, ...]:
    """The models of a SUBSCRIPTION_PRIMARY entry: `"models"` (ordered) or the single `"model"`."""
    models = entry.get("models")
    if isinstance(models, list):
        return tuple(m for m in models if isinstance(m, str))
    model = entry.get("model")
    return (model,) if isinstance(model, str) else ()


def tried_models(req: dict[str, Any]) -> frozenset[str] | None:
    """Subscription models this job already tried; None = the legacy single mark (every model
    counts as tried: before the rotation one failure always meant the API walk)."""
    tried = req.get("subscription_tried_models")
    if isinstance(tried, list):
        return frozenset(m for m in tried if isinstance(m, str))
    return None if req.get("subscription_tried") else frozenset()


def request_problem(req: dict[str, Any]) -> str | None:
    """Why the chat request cannot go to a subscription CLI at all (None: it can)."""
    if req.get("tools"):
        return "client tools stay on the API path"
    if any(not isinstance(m, dict) or m.get("role") not in SUBSCRIPTION_ROLES
           or m.get("tool_calls") or m.get("tool_call_id") for m in req.get("messages") or []):
        return "tool history stays on the API path"
    return response_format_problem(req.get("response_format"))


def _route_problem(project: ProjectRow, model_id: str) -> str | None:
    spec = subscription_model(model_id)
    if spec is None or spec.provider not in PROVIDERS:
        return "not a subscription model"
    if spec.provider == "codex-sub" and not get_settings().AGENT_SUBSCRIPTION_CODEX_ENABLED:
        return "codex subscription route is not enabled"
    if not subscription_model_verified(model_id):
        return "not verified"
    if AGENT_SCOPE not in (project.allowed_scopes or []) or not project_allowed(project.id):
        return "project may not use agent runs"
    return None


def _billing_gate(provider: str) -> str | None:
    """A handed-off run is autonomous and accepts no paid-continuation risk: each provider needs
    the owner's own confirmation that paid continuation is off."""
    s = get_settings()
    verified_off = (s.AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF if provider == "codex-sub"
                    else s.AGENT_PAID_CONTINUATION_VERIFIED_OFF)
    if paid_continuation_refusal("autonomous", False, verified_off):
        flag = ("AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF" if provider == "codex-sub"
                else "AGENT_PAID_CONTINUATION_VERIFIED_OFF")
        return f"billing gate: {flag} is not set"
    return None


def route_configured(project: ProjectRow, model_id: str) -> bool:
    """Can this project's configuration use the subscription, ignoring current quota and load?"""
    if _route_problem(project, model_id):
        return False
    spec = subscription_model(model_id)
    if spec is None or _billing_gate(spec.provider):
        return False
    capability = PROVIDERS[spec.provider]
    policy = policy_for(project.id)
    accounts = ((CODEX_ACCOUNT,) if spec.provider == "codex-sub" else
                policy.ordered_accounts(capability) if policy else ())
    cli_model = model_id.partition("/")[2]
    return any(not policy_violation(project.id, cli_model, account, capability)
               for account in accounts)


def _follow_latest(project: ProjectRow, pin: str, tried: frozenset[str]) -> str:
    family = subscription_family(pin)
    if family is None:
        return pin
    token, baseline = family
    # The queue has one budget per step, not one per version. Once a model from
    # this family started, leave the attempt marked tried and advance the queue.
    prior = next((model for model in sorted(tried)
                  if (entry := subscription_family(model)) and entry[0] == token), None)
    if prior is not None:
        return prior
    newer = [(entry[1], model) for model in verified_subscription_ids()
             if (entry := subscription_family(model)) and entry[0] == token and entry[1] > baseline]
    return next((model for _, model in sorted(newer, reverse=True)
                 if route_configured(project, model)), pin)


def queue_subscription_routes(
    project: ProjectRow, steps: list[QueueStep], tried: frozenset[str],
) -> tuple[tuple[str, ...], dict[str, int]]:
    """Resolve opted-in steps to exact verified pins, retaining a budget per step."""
    models: list[str] = []
    budgets: dict[str, int] = {}
    for step in steps:
        if step.model is None:
            continue
        pin = _follow_latest(project, step.model, tried) if step.follow_latest else step.model
        models.append(pin)
        budgets[pin] = max(1, -(-step.timeout_ms // 1000))
    return tuple(models), budgets


async def _account(project_id: int, provider: str) -> str | None:
    """The account a new run of this provider would use (Claude rotates logins by load and pause)."""
    capability = PROVIDERS[provider]
    if provider == "codex-sub":
        return CODEX_ACCOUNT
    policy = policy_for(project_id)
    candidates = policy.ordered_accounts(capability) if policy is not None else ()
    return await pick_account(tuple(candidates), capability) if candidates else None


async def account_block(provider: str, account: str) -> str | None:
    """Why the account cannot serve a run now (None: it can). Read-only; a check that cannot be
    answered counts as a block, so a job never depends on it."""
    if problem := _billing_gate(provider):
        return problem
    capability = PROVIDERS[provider]
    now = datetime.now(UTC).replace(tzinfo=None)
    try:
        async with get_session() as s:
            login = await s.get(AgentLoginStatusRow, (provider, account))
        # Only a current logout report. A BROKEN login is covered by the account-down pause
        # below, which ends so that one run can probe it again.
        if verdict(login, None, None, now)[0] == LOGGED_OUT:
            return "subscription account is logged out"
        until = (await quota_resets([account], capability, now)).get(account)
    except Exception as exc:  # noqa: BLE001 - the API walk still serves the job
        return f"account state unavailable: {type(exc).__name__}"
    return f"subscription account paused until {until.isoformat()}Z" if until else None


async def choose(project: ProjectRow, models: tuple[str, ...], tried: frozenset[str],
                 has_room: Any) -> Choice:
    """The first model of `models` that can take the job now. `has_room(capability)` is an async
    predicate for the project's lane share on that agent capability."""
    choice = Choice()
    for model_id in models:
        if model_id in tried:
            choice.skipped.append(f"{model_id}: already tried")
            continue
        if problem := _route_problem(project, model_id):
            choice.skipped.append(f"{model_id}: {problem}")
            continue
        spec = subscription_model(model_id)
        account = await _account(project.id, spec.provider)
        if account is None:
            choice.skipped.append(f"{model_id}: no account in the project policy")
            continue
        candidate = Candidate(model_id, spec.provider, PROVIDERS[spec.provider], account)
        if policy_violation(project.id, candidate.cli_model, account, candidate.capability):
            choice.skipped.append(f"{model_id}: agent policy forbids the model")
            continue
        if problem := await account_block(spec.provider, account):
            choice.skipped.append(f"{model_id}: {problem}")
            continue
        if not await has_room(candidate.capability):
            choice.skipped.append(f"{model_id}: lane share full")
            choice.lane_full = True
            continue
        choice.candidate = candidate
        return choice
    return choice
