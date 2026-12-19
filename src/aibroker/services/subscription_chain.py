"""Which subscription serves a subscription-first chat job now (services/subscription_primary.py).

A lane lists subscription models in preference order: a SUBSCRIPTION_PRIMARY entry of the project
(`"model"` or `"models"`), else, for chat:batch only, the lane default CHAT_BATCH_SUBSCRIPTION_MODELS
(owner 2026-12-18: mass text analytics run on a flat-rate Codex or Claude subscription, then gemini
free keys, then the gemini paid key). `choose` walks that list and returns the first model whose
route is on and verified, whose project policy allows it, whose account can serve now (billing
gate, login, no quota / account-down pause) and whose lane share has room; every skipped model
leaves a short reason. A model the job already tried (`tried_models`) is never picked again, so a
failed Codex run goes to Claude before the API walk. Generic: any lane can list models here.

`broker_lane=True` (the vision lane, VISION_SUBSCRIPTION; access contract in docs/routing.md):
the client asked for `vision`, not for an agent run, so the llm:agent scope check is skipped, and
the models come from VISION_SUBSCRIPTION (listed projects only) instead of the policy's model
list. Everything else applies as for a chat lane: AGENT_ALLOWED_PROJECT_IDS / dashboard
allowlist, the project's policy accounts, the billing gate and account state.
On top, the model must be verified for input vision, and a Claude login is chosen only among the
policy's logins whose own worker billing flag is set (`_worker_billing_gate`) and that are not
reported logged out.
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
from aibroker.agent.policy import account_violation, policy_for, policy_violation
from aibroker.agent.subscription_job import response_format_problem
from aibroker.config import get_settings
from aibroker.db.engine import get_session
from aibroker.db.models import AgentLoginStatusRow, ProjectRow
from aibroker.providers.job_contract import SUBSCRIPTION_ROLES
from aibroker.providers.subscriptions import (
    PROVIDERS,
    subscription_model,
    subscription_model_verified,
)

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


def _route_problem(project: ProjectRow, model_id: str, broker_lane: bool = False) -> str | None:
    spec = subscription_model(model_id)
    if spec is None or spec.provider not in PROVIDERS:
        return "not a subscription model"
    if spec.provider == "codex-sub" and not get_settings().AGENT_SUBSCRIPTION_CODEX_ENABLED:
        return "codex subscription route is not enabled"
    if not subscription_model_verified(model_id):
        return "not verified"
    if broker_lane and "vision" not in spec.capabilities:
        return "not verified for input vision"
    # broker_lane skips the llm:agent scope check only; the allowlist always applies
    if ((not broker_lane and AGENT_SCOPE not in (project.allowed_scopes or []))
            or not project_allowed(project.id)):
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


def _worker_billing_gate(provider: str, account: str) -> str | None:
    """The broker lane's extra billing check: the `claude-2` worker refuses an autonomous run
    unless its own AGENT_CLAUDE2_PAID_CONTINUATION_VERIFIED_OFF is set (docker-compose), so such
    a login is never picked without it. Applied on top of `_billing_gate`, never instead of it."""
    if provider == "claude-sub" and account == "claude-2" and paid_continuation_refusal(
            "autonomous", False, get_settings().AGENT_CLAUDE2_PAID_CONTINUATION_VERIFIED_OFF):
        return "billing gate: AGENT_CLAUDE2_PAID_CONTINUATION_VERIFIED_OFF is not set"
    return None


async def _account(project_id: int, provider: str, broker_lane: bool = False) -> str | None:
    """The account a new run of this provider would use (Claude rotates logins by load and pause).
    Only the project's policy accounts; the broker lane also drops logins that fail the worker
    billing gate or are reported logged out, so the pick lands on one that can serve."""
    capability = PROVIDERS[provider]
    if provider == "codex-sub":
        return CODEX_ACCOUNT
    policy = policy_for(project_id)
    candidates = tuple(policy.ordered_accounts(capability)) if policy is not None else ()
    if broker_lane:
        candidates = tuple([a for a in candidates if not _worker_billing_gate(provider, a)
                            and not await _logged_out(provider, a)])
    return await pick_account(candidates, capability) if candidates else None


async def _logged_out(provider: str, account: str) -> bool:
    """A current logout report for this login (unreadable: False, `account_block` decides)."""
    try:
        async with get_session() as s:
            login = await s.get(AgentLoginStatusRow, (provider, account))
    except Exception:  # noqa: BLE001 - account_block answers for the chosen account
        return False
    return verdict(login, None, None, datetime.now(UTC).replace(tzinfo=None))[0] == LOGGED_OUT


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
                 has_room: Any, *, broker_lane: bool = False) -> Choice:
    """The first model of `models` that can take the job now. `has_room(capability)` is an async
    predicate for the lane share on that agent capability. `broker_lane`: see the module doc."""
    choice = Choice()
    for model_id in models:
        if model_id in tried:
            choice.skipped.append(f"{model_id}: already tried")
            continue
        if problem := _route_problem(project, model_id, broker_lane):
            choice.skipped.append(f"{model_id}: {problem}")
            continue
        spec = subscription_model(model_id)
        account = await _account(project.id, spec.provider, broker_lane)
        if account is None:
            choice.skipped.append(f"{model_id}: no account in the project policy")
            continue
        candidate = Candidate(model_id, spec.provider, PROVIDERS[spec.provider], account)
        if (account_violation(project.id, account, candidate.capability) if broker_lane
                else policy_violation(project.id, candidate.cli_model, account,
                                      candidate.capability)):
            choice.skipped.append(f"{model_id}: agent policy forbids the model")
            continue
        if problem := ((broker_lane and _worker_billing_gate(spec.provider, account))
                       or await account_block(spec.provider, account)):
            choice.skipped.append(f"{model_id}: {problem}")
            continue
        if not await has_room(candidate.capability):
            choice.skipped.append(f"{model_id}: lane share full")
            choice.lane_full = True
            continue
        choice.candidate = candidate
        return choice
    return choice
