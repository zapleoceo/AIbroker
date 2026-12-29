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
from collections.abc import Mapping, Set
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from aibroker.agent.account_choices import OPENCODE
from aibroker.agent.accounts import pick_account, quota_resets
from aibroker.agent.billing import paid_continuation_refusal
from aibroker.agent.constants import AGENT_SCOPE, project_allowed
from aibroker.agent.executor_profile import reserved_accounts
from aibroker.agent.login_status import LOGGED_OUT, current_model_proof, verdict
from aibroker.agent.policy import ProjectPolicy, policy_for, policy_violation, worker_model_allowed
from aibroker.agent.subscription_job import response_format_problem
from aibroker.config import get_settings
from aibroker.db.engine import get_session
from aibroker.db.models import AgentLoginStatusRow, ProjectRow
from aibroker.providers.job_contract import SUBSCRIPTION_ROLES
from aibroker.providers.subscription_families import subscription_family
from aibroker.providers.subscriptions import (
    NIGHTLY_MODELS,
    NIGHTLY_PROJECT,
    NIGHTLY_QUEUE,
    PROVIDERS,
    QUEUE_SCOPES,
    VIDEO_MODEL,
    VIDEO_PROJECT,
    VIDEO_QUEUE,
    subscription_model,
    subscription_model_verified,
    verified_subscription_ids,
)
from aibroker.routing.key_tier import SUBSCRIPTION_ONLY
from aibroker.routing.queues import QueueStep, RouteSkipReason

log = logging.getLogger(__name__)

CODEX_ACCOUNT = "owner"          # Codex has a single login
SINGLE_LOGIN = {"codex-sub": CODEX_ACCOUNT, OPENCODE.provider: OPENCODE.account_id}
BATCH_LANE = "chat:batch"
AccountProofs = Mapping[str, Set[str]]


@dataclass(frozen=True)
class Candidate:
    """One subscription model that may take the job now, on this account."""
    model_id: str                # e.g. "codex-sub/gpt-6.1-sol"
    provider: str                # codex-sub / claude-sub / opencode-sub
    capability: str              # agent:codex / agent:claude / agent:opencode
    account_id: str
    worker_verified: bool = False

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
    skipped_steps: list[tuple[str, RouteSkipReason]] = field(default_factory=list)

    def skip(self, model: str, reason: RouteSkipReason, detail: str) -> None:
        self.skipped.append(f"{model}: {detail}")
        self.skipped_steps.append((model, reason))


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


def subscription_only(req: dict[str, Any]) -> bool:
    """The client forbade every API key for this job (`key_tier: "subscription"`)."""
    return req.get("key_tier") == SUBSCRIPTION_ONLY


def allowed_models(req: dict[str, Any], models: tuple[str, ...]) -> tuple[str, ...]:
    """`models` cut to the exact ids the client listed in `subscription_models` (no list: all)."""
    listed = req.get("subscription_models")
    return models if listed is None else tuple(m for m in models if m in listed)


def request_problem(req: dict[str, Any], *, allow_client_tools: bool = False) -> str | None:
    """Why the chat request cannot go to a subscription CLI at all (None: it can)."""
    if req.get("tools") and not allow_client_tools:
        return "client tools stay on the API path"
    if any(not isinstance(m, dict) or m.get("role") not in SUBSCRIPTION_ROLES
           or m.get("tool_calls") or m.get("tool_call_id") for m in req.get("messages") or []):
        return "tool history stays on the API path"
    return response_format_problem(req.get("response_format"))


def _route_problem(project: ProjectRow, model_id: str, *, worker_verified: bool = False) -> str | None:
    if problem := _route_closed(project, model_id, worker_verified=worker_verified):
        return problem
    return None if AGENT_SCOPE in (project.allowed_scopes or []) else "project may not use agent runs"


def _route_closed(project: ProjectRow, model_id: str, *, worker_verified: bool = False) -> str | None:
    """Every rule of `_route_problem` but the project's scopes."""
    provider = model_id.partition("/")[0]
    if provider not in PROVIDERS or (not worker_verified and subscription_model(model_id) is None):
        return "not a subscription model"
    if provider == "claude-sub":
        admitted = get_settings().CLAUDE_HANDOFF_PROJECT_ID
        if admitted is not None and project.id not in {int(part) for part in str(admitted).split(",")}:
            return "Claude subscription handoff is not enabled for this project"
    if provider == "codex-sub" and not get_settings().AGENT_SUBSCRIPTION_CODEX_ENABLED:
        return "codex subscription route is not enabled"
    if provider == OPENCODE.provider and not get_settings().opencode_runs:
        return "OpenCode runs are not enabled"
    if not worker_verified and not subscription_model_verified(model_id):
        return "not verified"
    if not project_allowed(project.id):
        return "project may not use agent runs"
    return None


def _billing_gate(provider: str, account: str = "owner") -> str | None:
    """A handed-off run is autonomous and accepts no paid-continuation risk: each provider needs
    the owner's own confirmation that paid continuation is off. OpenCode has nothing to confirm: its
    run is refused by itself unless the subscription pays."""
    if provider == OPENCODE.provider:
        return None
    s = get_settings()
    if provider == "codex-sub":
        flag = "AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF"
    elif account == "claude-2":
        flag = "AGENT_CLAUDE2_PAID_CONTINUATION_VERIFIED_OFF"
    else:
        flag = "AGENT_PAID_CONTINUATION_VERIFIED_OFF"
    if paid_continuation_refusal("autonomous", False, getattr(s, flag)):
        return f"billing gate: {flag} is not set"
    return None


def route_configured(project: ProjectRow, model_id: str, accounts_proven: Set[str] = frozenset()) -> bool:
    """Can this project's configuration use the subscription, ignoring current quota and load?"""
    worker_verified = bool(accounts_proven)
    if _route_problem(project, model_id, worker_verified=worker_verified):
        return False
    provider = model_id.partition("/")[0]
    capability = PROVIDERS[provider]
    policy = policy_for(project.id)
    accounts = ((SINGLE_LOGIN[provider],) if provider in SINGLE_LOGIN else
                tuple(a for a in policy.ordered_accounts(capability) if a not in reserved_accounts())
                if policy else ())
    return any(not _billing_gate(provider, account)
               and _policy_allows(project.id, model_id, account, worker_verified)
               for account in accounts if not worker_verified or account in accounts_proven)


def _policy_allows(project_id: int, model_id: str, account: str, worker_verified: bool) -> bool:
    if worker_verified:
        return worker_model_allowed(project_id, model_id, account)
    provider, _, cli_model = model_id.partition("/")
    return not policy_violation(project_id, cli_model, account, PROVIDERS[provider])


async def queue_model_proofs(project: ProjectRow, steps: list[QueueStep]) -> AccountProofs:
    """Read current proofs for the actual account, only for opted-in, permitted families."""
    policy = policy_for(project.id)
    if not isinstance(policy, ProjectPolicy):
        return {}
    families = {family[0] for step in steps if step.follow_latest and step.model
                and policy.allows_family(step.model)
                and (family := subscription_family(step.model))}
    if not families:
        return {}
    providers = {family.split(":", 1)[1].split("/", 1)[0] for family in families}
    now = datetime.now(UTC).replace(tzinfo=None)
    try:
        async with get_session() as db:
            rows = (await db.scalars(select(AgentLoginStatusRow).where(
                AgentLoginStatusRow.provider.in_(providers),
                AgentLoginStatusRow.account_id.in_(policy.accounts)))).all()
    except Exception:  # noqa: BLE001 - a discovery outage leaves ordinary pins available
        log.warning("subscription model proofs unavailable for project %d", project.id)
        return {}
    result: dict[str, set[str]] = {}
    fixed = {step.model for step in steps if not step.follow_latest}
    for row in rows:
        if (not _billing_gate(row.provider, row.account_id)
                and (model := current_model_proof(row, now)) and (family := subscription_family(model))
                and family[0] in families and model not in fixed and not subscription_model_verified(model)):
            result.setdefault(model, set()).add(row.account_id)
    return result


def _follow_latest(project: ProjectRow, pin: str, tried: frozenset[str], proofs: AccountProofs) -> str:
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
    newer = [(entry[1], model) for model in verified_subscription_ids() | proofs.keys()
             if (entry := subscription_family(model)) and entry[0] == token and entry[1] > baseline]
    return next((model for _, model in sorted(newer, reverse=True)
                 if route_configured(project, model, proofs.get(model, frozenset()))), pin)


def queue_subscription_routes(
    project: ProjectRow, steps: list[QueueStep], tried: frozenset[str],
    proofs: AccountProofs | None = None,
) -> tuple[tuple[str, ...], dict[str, int]]:
    """Resolve opted-in steps to exact verified pins, retaining a budget per step."""
    models: list[str] = []
    budgets: dict[str, int] = {}
    for step in steps:
        if step.model is None:
            continue
        pin = _follow_latest(project, step.model, tried, proofs or {}) if step.follow_latest else step.model
        models.append(pin)
        budgets[pin] = max(1, -(-step.timeout_ms // 1000))
    return tuple(models), budgets


def project_accounts(project_id: int, provider: str,
                     accounts_proven: Set[str] = frozenset()) -> tuple[str, ...]:
    """Every account a new run of this provider may use for the project, in the policy order."""
    capability = PROVIDERS[provider]
    if (single := SINGLE_LOGIN.get(provider)) is not None:
        return (single,) if not accounts_proven or single in accounts_proven else ()
    policy = policy_for(project_id)
    candidates = policy.ordered_accounts(capability) if policy is not None else ()
    if accounts_proven:
        candidates = tuple(account for account in candidates if account in accounts_proven)
    eligible = tuple(account for account in candidates if not _billing_gate(provider, account))
    return tuple(eligible or candidates)


async def _account(project_id: int, provider: str, accounts_proven: Set[str] = frozenset()) -> str | None:
    """The account a new run of this provider would use (Claude rotates logins by load and pause)."""
    candidates = project_accounts(project_id, provider, accounts_proven)
    if provider in SINGLE_LOGIN or not candidates:
        return next(iter(candidates), None)
    return await pick_account(candidates, PROVIDERS[provider])


def nightly_allowed(project: ProjectRow, model: str) -> bool:
    """Admission: the project's scopes and every rule of `nightly_route_open`."""
    return (QUEUE_SCOPES[NIGHTLY_QUEUE] <= set(project.allowed_scopes or [])
            and nightly_route_open(project, model))


def nightly_route_open(project: ProjectRow, model: str) -> bool:
    """Check project, subscription proof, account and owner billing confirmation for this leg.
    NOT the scopes: a worker cannot read them and asks agent/run_scopes.py."""
    if (project.id != NIGHTLY_PROJECT or model not in NIGHTLY_MODELS
            or _route_closed(project, model)):
        return False
    provider, _, cli_model = model.partition("/")
    return not _billing_gate(provider) and not policy_violation(
        project.id, cli_model, "owner", PROVIDERS[provider], queue=NIGHTLY_QUEUE)


def video_problem(project: ProjectRow) -> str | None:
    """The scoped vision grant never makes the pin a general account candidate."""
    if (project.id != VIDEO_PROJECT or not project_allowed(project.id)
            or not QUEUE_SCOPES[VIDEO_QUEUE] <= set(project.allowed_scopes or [])):
        return "video_project_not_allowed"
    if not get_settings().AGENT_SUBSCRIPTION_CODEX_ENABLED or _billing_gate("codex-sub"):
        return "video_subscription_disabled"
    return policy_violation(project.id, VIDEO_MODEL.split("/", 1)[1], CODEX_ACCOUNT,
                            "agent:codex", queue=VIDEO_QUEUE)


async def account_block(provider: str, account: str, *, video: bool = False) -> str | None:
    """Why the account cannot serve a run now (None: it can). Read-only; a check that cannot be
    answered counts as a block, so a job never depends on it."""
    if problem := _billing_gate(provider, account):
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
        if video:
            down: set[str] = set()
            paused = await quota_resets([account], capability, now, down=down)
            if account in down:
                return "subscription account disabled"
            return "quota_exhausted" if account in paused else None
        until = (await quota_resets([account], capability, now)).get(account)
    except Exception as exc:  # noqa: BLE001 - the API walk still serves the job
        return f"account state unavailable: {type(exc).__name__}"
    return f"subscription account paused until {until.isoformat()}Z" if until else None


def _account_skip(problem: str) -> RouteSkipReason:
    if problem.startswith("billing gate:"):
        return RouteSkipReason.BILLING_BLOCKED
    if problem == "subscription account is logged out":
        return RouteSkipReason.LOGGED_OUT
    if problem.startswith("subscription account paused until "):
        return RouteSkipReason.ACCOUNT_PAUSED
    return RouteSkipReason.ACCOUNT_UNAVAILABLE


async def choose(project: ProjectRow, models: tuple[str, ...], tried: frozenset[str],
                 has_room: Any, *, proofs: AccountProofs | None = None) -> Choice:
    """The first model of `models` that can take the job now. `has_room(capability)` is an async
    predicate for the project's lane share on that agent capability."""
    choice = Choice()
    for model_id in models:
        if model_id in tried:
            choice.skip(model_id, RouteSkipReason.ALREADY_TRIED, "already tried")
            continue
        accounts_proven = (proofs or {}).get(model_id, frozenset())
        worker_verified = bool(accounts_proven)
        if problem := _route_problem(project, model_id, worker_verified=worker_verified):
            reason = RouteSkipReason.MODEL_UNVERIFIED if problem == "not verified" else RouteSkipReason.ROUTE_BLOCKED
            choice.skip(model_id, reason, problem)
            continue
        provider = model_id.partition("/")[0]
        account = await (_account(project.id, provider, accounts_proven) if worker_verified
                         else _account(project.id, provider))
        if account is None:
            choice.skip(model_id, RouteSkipReason.NO_ACCOUNT, "no account in the project policy")
            continue
        candidate = Candidate(model_id, provider, PROVIDERS[provider], account, worker_verified)
        if not _policy_allows(project.id, model_id, account, worker_verified):
            choice.skip(model_id, RouteSkipReason.POLICY_BLOCKED, "agent policy forbids the model")
            continue
        if problem := await account_block(provider, account):
            choice.skip(model_id, _account_skip(problem), problem)
            continue
        if not await has_room(candidate.capability):
            choice.skip(model_id, RouteSkipReason.LANE_FULL, "lane share full")
            choice.lane_full = True
            continue
        choice.candidate = candidate
        return choice
    return choice
