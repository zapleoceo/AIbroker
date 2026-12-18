"""Per-project subscription-first routing for chat jobs (owner decision 2026-11-26, project vera).

SUBSCRIPTION_PRIMARY (JSON) names, per project, a codex-sub model and the chat lanes it
serves FIRST, e.g. `{"2": {"model": "codex-sub/gpt-6.1-sol", "capabilities": ["chat:smart"]}}`.

Flow for a matching job (same job id throughout, the client's poll never changes):

1. The LLM dispatcher claims the chat job and, before any API key is touched, `hand_off`
   turns the row into an `agent:codex` run in place (same prompt and response_format). The
   original chat request is kept in `client_job.fallback_request`.
2. The subscription answers: the job finishes as a normal subscription job (flat-rate,
   nothing in usage_log, the project's $ cap untouched).
3. The subscription fails or times out (quota, 429, CLI / worker error, invalid JSON):
   `revert_to_api` (called from agent/runs.py) puts the original chat request back,
   marks it `subscription_tried`, and re-queues the job; the dispatcher then runs the
   project's NORMAL API walk for that lane, unchanged (free keys first, then the paid tail
   as configured). A cancelled run stays cancelled. The sweep does not send the job of an
   inactive or missing project back: it ends it with `project_disabled` (`expire_overdue`).

The account must also be able to serve right now (`_account_block`): the billing gate passes, the
login is not reported logged out and no quota / account-down pause is running. Otherwise, or when
that cannot be read, the job stays on the API walk at once.

Handoff only happens when the client could have chosen the subscription itself: codex route
enabled, model VERIFIED, project allowed for agent runs (AGENT_ALLOWED_PROJECT_IDS or the
dashboard) AND scope llm:agent, policy allows the model, no client tools, expressible request.
A request that sets `key_tier` explicitly keeps its API path. The CLI cannot apply
`max_tokens` / `temperature`; the subscription leg ignores them. The run never gets a shell
(`no_shell`): triaged chat text is third-party input.

The vision lane (owner decision 2026-12-18, replacing the self-hosted Qwen3-VL): VISION_SUBSCRIPTION
(JSON) lists subscription models in order, for EVERY project, e.g.
`{"models": ["codex-sub/gpt-6-luna", "claude-sub/claude-haiku-5-5"], "max_concurrent": 2}`.
An unpinned vision job goes to the first listed model whose account can serve now (Codex: its one
login; Claude: the least-loaded login that is not logged out or paused); when none can, or the
run fails, the job takes the Gemini walk (free keys, then the paid key). A run that hits its quota
pauses that account, so the next jobs go to the next listed model. Each model
must be verified for input vision; no llm:agent scope or agent policy is needed, because the
broker itself chose the route (the project asked for `vision`, not for an agent run). Every skip
and failure is kept in `subscription_trail` (in the request, and in the done job's result_meta
`subscription_fallback`), so the job says which route served it and why the others did not.
"""
from __future__ import annotations

import functools
import json
import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text, update

from aibroker.agent.account_choices import ACCOUNT_CHOICES
from aibroker.agent.accounts import excluded_accounts, quota_resets, unfinished_runs
from aibroker.agent.billing import paid_continuation_refusal
from aibroker.agent.constants import AGENT_SCOPE, project_allowed
from aibroker.agent.login_status import LOGGED_OUT, verdict
from aibroker.agent.policy import policy_violation
from aibroker.agent.rpc import wake_worker
from aibroker.agent.subscription_input import subscription_messages
from aibroker.agent.subscription_job import prompt_for_messages, response_format_problem
from aibroker.config import get_settings
from aibroker.db.engine import get_session
from aibroker.db.models import AgentLoginStatusRow, AgentRunRow, DeepJobRow, ProjectRow
from aibroker.providers.job_contract import SUBSCRIPTION_ROLES, subscription_prompt_problem
from aibroker.providers.subscriptions import (
    PROVIDERS,
    subscription_model,
    subscription_model_verified,
)
from aibroker.services.project_gate import PROJECT_DISABLED
from aibroker.telemetry import audit

log = logging.getLogger(__name__)

PRIMARY_WALL_S = 180
PRIMARY_IDLE_S = 120
PRIMARY_DEADLINE_S = 300
# A job older than PRIMARY_DEADLINE_S - MIN_DEADLINE_LEFT_S skips the subscription leg: the
# deadline counts from job creation, so the run would time out before it could answer.
MIN_DEADLINE_LEFT_S = 60
# Per-project share of the shared codex lane and how long a handed-off job may wait for a
# worker slot before it falls back to the API walk (both overridable per project entry).
DEFAULT_MAX_CONCURRENT = 2
DEFAULT_QUEUE_TIMEOUT_S = 20
_LOCK_NAMESPACE = 0x5B5C   # two-int advisory lock: (namespace, project id)
_VISION_LOCK_KEY = 0       # the vision lane's share is global: one key (no project has id 0)
_ACCOUNT = "owner"         # Codex has a single login

VISION_LANE = "vision"
# The vision lane's own defaults: a backfill nobody waits on, so it may wait longer for a slot.
DEFAULT_VISION_QUEUE_TIMEOUT_S = 60
_TRAIL_ERROR_CHARS = 300

# Lanes a subscription may serve first (chat:deep stays on its long-context lane).
PRIMARY_CAPABILITIES = frozenset({"chat:fast", "chat:smart", "chat:sales", "chat:code",
                                  "chat:edit", "structured", "prefilter", "translate"})


@functools.lru_cache(maxsize=4)
def _parse(raw: str) -> dict[str, Any]:
    """Parsed SUBSCRIPTION_PRIMARY / VISION_SUBSCRIPTION, cached per raw value (a bad value
    logs once)."""
    try:
        table = json.loads(raw)
    except ValueError:
        log.error("SUBSCRIPTION_PRIMARY or VISION_SUBSCRIPTION is not valid JSON: that "
                  "subscription-first routing is off")
        return {}
    return table if isinstance(table, dict) else {}


def _table() -> dict[str, Any]:
    return _parse(get_settings().SUBSCRIPTION_PRIMARY or "{}")


def _vision_entry() -> dict[str, Any] | None:
    """Parsed VISION_SUBSCRIPTION when it names at least one model, else None (lane off)."""
    entry = _parse(get_settings().VISION_SUBSCRIPTION or "{}")
    models = entry.get("models")
    if (not isinstance(models, list) or not models
            or not all(isinstance(m, str) for m in models) or len(models) != len(set(models))):
        return None
    return entry


def _lane_entry(project_id: int, capability: str | None) -> dict[str, Any] | None:
    return _vision_entry() if capability == VISION_LANE else _entry(project_id)


def _entry(project_id: int) -> dict[str, Any] | None:
    entry = _table().get(str(project_id))
    if (not isinstance(entry, dict) or not isinstance(entry.get("model"), str)
            or not isinstance(entry.get("capabilities"), list)):
        return None
    return entry


def _int_setting(entry: dict[str, Any], key: str, default: int) -> int:
    value = entry.get(key, default)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 \
        else default


def max_concurrent(project_id: int, capability: str | None = None) -> int:
    """How many of this project's (the vision lane: of all projects') subscription-first runs may
    be in the subscription lanes at once."""
    entry = _lane_entry(project_id, capability)
    return _int_setting(entry, "max_concurrent", DEFAULT_MAX_CONCURRENT) if entry \
        else DEFAULT_MAX_CONCURRENT


def queue_timeout_s(project_id: int, capability: str | None = None) -> int:
    """How long a handed-off job may wait for a worker slot before the API fallback."""
    default = (DEFAULT_VISION_QUEUE_TIMEOUT_S if capability == VISION_LANE
               else DEFAULT_QUEUE_TIMEOUT_S)
    entry = _lane_entry(project_id, capability)
    return _int_setting(entry, "queue_timeout_s", default) if entry else default


def primary_model(project_id: int, capability: str) -> str | None:
    """The subscription model that serves `capability` first for this project, or None."""
    entry = _entry(project_id)
    if entry is None:
        return None
    lanes = entry["capabilities"]
    return entry["model"] if capability in PRIMARY_CAPABILITIES and capability in lanes else None


def candidate_models(project_id: int, capability: str) -> list[str]:
    """Subscription models that serve `capability` first, in order (empty: none)."""
    if capability == VISION_LANE:
        entry = _vision_entry()
        return list(entry["models"]) if entry else []
    model = primary_model(project_id, capability)
    return [model] if model else []


def is_broker_vision_run(client_job: dict[str, Any] | None) -> bool:
    """A vision job the BROKER routed to a subscription: no llm:agent / agent policy applies."""
    cj = client_job or {}
    return cj.get("subscription_first") in (True, "true") and \
        cj.get("fallback_capability") == VISION_LANE


def _lane_of(client_job: Any) -> str | None:
    return client_job.get("fallback_capability") if isinstance(client_job, dict) else None


async def _in_flight(s: Any, project_id: int, capability: str) -> int:
    """Subscription-first runs queued or running in the subscription lanes: this project's chat
    runs, or every project's vision runs (the vision lane has one global share)."""
    vision = capability == VISION_LANE
    stmt = (select(DeepJobRow.request["client_job"])
            .where(DeepJobRow.capability.in_(tuple(PROVIDERS.values())),
                   DeepJobRow.status.in_(("pending", "running"))))
    if not vision:
        stmt = stmt.where(DeepJobRow.project_id == project_id)
    rows = (await s.execute(stmt)).all()
    return sum(1 for (cj,) in rows
               if isinstance(cj, dict) and cj.get("subscription_first") in (True, "true")
               and (_lane_of(cj) == VISION_LANE) is vision)


def wants_subscription(project_id: int, capability: str, req: dict[str, Any]) -> bool:
    """True when this claimed job should go to a subscription before any API key. One
    subscription run per job: once one failed, the job stays on the API walk (the run id is the
    job id, so a second run cannot be started for it). A job that pins an API `model` or sets
    `key_tier` keeps its own API path."""
    return (not req.get("subscription_tried") and not req.get("key_tier")
            and not req.get("model") and bool(candidate_models(project_id, capability)))


def _refusal(project: ProjectRow, req: dict[str, Any], model_id: str,
             capability: str) -> str | None:
    """Why the handoff to `model_id` may not happen (None: it may)."""
    spec = subscription_model(model_id)
    vision = capability == VISION_LANE
    if spec is None or (spec.provider != "codex-sub" and not vision):
        return f"{model_id} is not a {'subscription' if vision else 'codex-sub'} model"
    if spec.provider == "codex-sub" and not get_settings().AGENT_SUBSCRIPTION_CODEX_ENABLED:
        return "codex subscription route is not enabled"
    if not subscription_model_verified(model_id):
        return f"{model_id} is not verified"
    if vision:
        if VISION_LANE not in spec.capabilities:
            return f"{model_id} is not verified for input vision"
    elif AGENT_SCOPE not in (project.allowed_scopes or []) or not project_allowed(project.id):
        return "project may not use agent runs"
    elif policy_violation(project.id, model_id.split("/", 1)[1], "owner",
                          PROVIDERS[spec.provider]):
        return "agent policy forbids the model"
    if req.get("tools"):
        return "client tools stay on the API path"
    if any(not isinstance(m, dict) or m.get("role") not in SUBSCRIPTION_ROLES
           or m.get("tool_calls") or m.get("tool_call_id") for m in req.get("messages") or []):
        return "tool history stays on the API path"
    return response_format_problem(req.get("response_format"))


def _accounts(provider: str) -> tuple[str, ...]:
    """The logins that may take a handed-off run, in preference order."""
    if provider == "codex-sub":
        return (_ACCOUNT,)
    excluded = excluded_accounts()
    return tuple(c.account_id for c in ACCOUNT_CHOICES
                 if c.provider == provider and c.account_id not in excluded)


def _verified_off(provider: str, account: str) -> bool:
    """The paid-continuation confirmation the worker of this login checks (docker-compose: the
    `claude-2` worker reads AGENT_CLAUDE2_PAID_CONTINUATION_VERIFIED_OFF)."""
    s = get_settings()
    if provider == "codex-sub":
        return s.AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF
    return (s.AGENT_CLAUDE2_PAID_CONTINUATION_VERIFIED_OFF if account == "claude-2"
            else s.AGENT_PAID_CONTINUATION_VERIFIED_OFF)


async def _pick_account(provider: str, capability: str) -> tuple[str | None, str | None]:
    """(account that can serve a run now, None) or (None, why none can). Read-only; a check that
    cannot be answered counts as a block, so job submission never depends on it."""
    accounts = _accounts(provider)
    if not accounts:
        return None, f"no {provider} account may take new runs"
    # A handed-off run is autonomous and accepts no paid-continuation risk (see `request` below).
    accounts = tuple(a for a in accounts if not paid_continuation_refusal(
        "autonomous", False, _verified_off(provider, a)))
    if not accounts:
        return None, f"billing gate: {provider} paid continuation not verified off"
    now = datetime.now(UTC).replace(tzinfo=None)
    try:
        async with get_session() as s:
            logins = {a: await s.get(AgentLoginStatusRow, (provider, a)) for a in accounts}
        # Only a current logout report. A BROKEN login is covered by the account-down pause
        # below, which ends so that one run can probe it again.
        live = [a for a in accounts if verdict(logins[a], None, None, now)[0] != LOGGED_OUT]
        if not live:
            return None, "subscription account is logged out"
        paused = await quota_resets(live, capability, now)
        free = [a for a in live if a not in paused]
        if not free:
            return None, f"subscription account paused until {min(paused.values()).isoformat()}Z"
        load = await unfinished_runs(free, capability) if len(free) > 1 else {}
    except Exception as exc:  # noqa: BLE001 - the API walk still serves the job
        return None, f"account state unavailable: {type(exc).__name__}"
    return min(free, key=lambda a: (load.get(a, 0), accounts.index(a))), None


def _skip(job_id: int, model_id: str | None, problem: str,
          skipped: list[dict[str, Any]] | None) -> None:
    log.warning("job %d: subscription-first %sskipped (%s)", job_id,
                f"{model_id} " if model_id else "", problem)
    if skipped is not None:
        skipped.append({"model": model_id, "outcome": "skipped",
                        "error": problem[:_TRAIL_ERROR_CHARS]})


def fallback_trail(req: dict[str, Any],
                   skipped: list[dict[str, Any]] | None = None) -> list[dict[str, Any]] | None:
    """Why the subscription routes did not serve this job: earlier failed runs plus this
    dispatch's skips (None when there is nothing to say)."""
    trail = [*(req.get("subscription_trail") or []), *(skipped or [])]
    return trail or None


async def hand_off(row: DeepJobRow, project: ProjectRow, req: dict[str, Any],
                   skipped: list[dict[str, Any]] | None = None) -> bool:
    """Turn the claimed job into a subscription run in place, on the first candidate model that
    can take it. True when handed off; False leaves the job to the normal API walk (a warning,
    and an entry in `skipped` when given, says why)."""
    candidates = candidate_models(project.id, row.capability)
    if not candidates:
        return False
    if row.created_at is not None:
        age = (datetime.now(UTC).replace(tzinfo=None) - row.created_at).total_seconds()
        if PRIMARY_DEADLINE_S - age < MIN_DEADLINE_LEFT_S:
            _skip(row.id, None, f"job is {int(age)} s old: too little of the "
                  f"{PRIMARY_DEADLINE_S} s subscription deadline left", skipped)
            return False
    try:
        messages, attachments = subscription_messages(list(req.get("messages") or []))
    except ValueError as exc:
        _skip(row.id, None, str(exc), skipped)
        return False
    prompt = prompt_for_messages(messages, req.get("response_format"))
    if problem := subscription_prompt_problem(prompt):
        _skip(row.id, None, problem, skipped)
        return False
    for model_id in candidates:
        if problem := _refusal(project, req, model_id, row.capability):
            _skip(row.id, model_id, problem, skipped)
            continue
        spec = subscription_model(model_id)
        if attachments and VISION_LANE not in spec.capabilities:
            _skip(row.id, model_id, "image input, no vision", skipped)
            continue
        capability = PROVIDERS[spec.provider]
        account, problem = await _pick_account(spec.provider, capability)
        if account is None:
            _skip(row.id, model_id, problem or "no account", skipped)
            continue
        return await _move(row, project, req, model_id, capability, account, prompt,
                           attachments, skipped)
    return False


async def _move(row: DeepJobRow, project: ProjectRow, req: dict[str, Any], model_id: str,
                capability: str, account: str, prompt: str, attachments: list[dict[str, str]],
                skipped: list[dict[str, Any]] | None) -> bool:
    """The handoff itself: rewrite the claimed row into a pending subscription run."""
    cli_model = model_id.split("/", 1)[1]
    trail = fallback_trail(req, skipped)
    request = {
        # Short limits: a slow or queued subscription must fall back to the API walk quickly
        # (deadline counts from job creation, so a worker backlog also ends in the fallback).
        "prompt": prompt, "task_id": "jobs", "account_id": account, "session_id": None,
        "wall_timeout_s": PRIMARY_WALL_S, "idle_timeout_s": PRIMARY_IDLE_S, "allowed_tools": [],
        "model": cli_model, "deadline_s": PRIMARY_DEADLINE_S, "attachments": attachments,
        "run_mode": "autonomous",
        "accept_paid_continuation_risk": False,
        "client_job": {"capability": row.capability, "provider": model_id.split("/", 1)[0],
                       "model": model_id, "response_format": req.get("response_format"),
                       "workflow": req.get("workflow"), "tools": [], "tool_choice": None,
                       "terminal_tools": [], "no_shell": True, "subscription_first": True,
                       "fallback_capability": row.capability,
                       "fallback_request": {**req, "subscription_trail": trail} if trail else req,
                       **({"subscription_trail": trail} if trail else {})},
    }
    cap = max_concurrent(project.id, row.capability)
    lock_key = _VISION_LOCK_KEY if row.capability == VISION_LANE else project.id
    async with get_session() as s:
        if s.bind.dialect.name == "postgresql":   # pragma: no cover — Postgres-only lock
            # One handoff per lane share at a time, so concurrent dispatcher tasks cannot
            # overshoot the cap (released at commit).
            await s.execute(text("SELECT pg_advisory_xact_lock(:ns, :k)"),
                            {"ns": _LOCK_NAMESPACE, "k": lock_key})
        if await _in_flight(s, project.id, row.capability) >= cap:
            log.info("job %d: %s lane share full (%d) - straight to the API walk",
                     row.id, model_id, cap)
            if skipped is not None:
                skipped.append({"model": model_id, "outcome": "skipped",
                                "error": f"lane share full ({cap})"})
            return False
        moved = await s.execute(
            update(DeepJobRow)
            .where(DeepJobRow.id == row.id, DeepJobRow.status == "running",
                   DeepJobRow.started_at == row.started_at,
                   DeepJobRow.cancel_requested.is_(False))   # a cancel stays a cancel
            .values(capability=capability, request=request, status="pending",
                    started_at=None, retry_count=0, error_message=None,
                    run_after=datetime.now(UTC).replace(tzinfo=None))
            .execution_options(synchronize_session=False))
        if not moved.rowcount:
            return False          # re-claimed, finished or cancelled: the API path handles it
        s.add(AgentRunRow(run_id=row.id, project_id=project.id, capability=capability,
                          task_id="jobs", account_id=account, model=cli_model))
    log.info("job %d (%s) sent to %s (%s) first", row.id, row.capability, model_id, account)
    await audit(actor=f"project:{project.name}", action="subscription_first",
                target=f"job:{row.id}",
                metadata={"lane": row.capability, "model": model_id, "account": account})
    await wake_worker(capability, row.id)
    return True


async def expire_overdue(now: datetime | None = None) -> int:
    """Time out subscription-first runs still PENDING (no codex worker slot yet) past their
    project's queue timeout since the handoff, or past the overall deadline since the job was
    created. The executor checks deadlines only at claim, so a full or dead codex lane would
    otherwise keep them; this runs in the LLM dispatcher every few seconds, works with no agent
    worker alive, and each timeout reverts the job to the API walk through the normal terminal
    path. It does not depend on SUBSCRIPTION_PRIMARY: a job handed off before the setting was
    emptied (or its project removed) still comes back, after the default queue timeout.
    A run of an inactive or missing project does not go back: it ends with `project_disabled`,
    with no key pick. Returns how many were timed out or ended."""
    from aibroker.agent.events import RunFailed, RunTimedOut
    from aibroker.agent.runs import RunConflict, append_event

    now = now or datetime.now(UTC).replace(tzinfo=None)
    async with get_session() as s:
        rows = (await s.execute(
            select(DeepJobRow.id, DeepJobRow.project_id, DeepJobRow.created_at,
                   DeepJobRow.run_after, DeepJobRow.request["client_job"],
                   ProjectRow.is_active)
            .outerjoin(ProjectRow, ProjectRow.id == DeepJobRow.project_id)
            .where(DeepJobRow.capability.in_(tuple(PROVIDERS.values())),
                   DeepJobRow.status == "pending"))).all()
    expired = disabled = 0
    for job_id, project_id, created_at, handed_at, client_job, active in rows:
        if not isinstance(client_job, dict) or client_job.get("subscription_first") not in (
                True, "true"):
            continue
        waited_out = handed_at is not None and (now - handed_at).total_seconds() > \
            queue_timeout_s(project_id, _lane_of(client_job))
        overdue = (now - created_at).total_seconds() > PRIMARY_DEADLINE_S
        if not (waited_out or overdue):
            continue
        event = RunTimedOut(limit="deadline") if active else RunFailed(
            error_class=PROJECT_DISABLED, message="the project is disabled")
        try:
            await append_event(job_id, event, only_if_pending=True)
        except RunConflict:
            continue                     # claimed or closed meanwhile
        if active:
            expired += 1
            continue
        disabled += 1
        async with get_session() as s:   # the bare code, not the run's "class: message" form
            await s.execute(update(DeepJobRow)
                            .where(DeepJobRow.id == job_id, DeepJobRow.status == "error")
                            .values(error_message=PROJECT_DISABLED))
    if expired:
        log.warning("subscription-first: %d pending run(s) got no worker slot in time - back to "
                    "the API walk", expired)
    if disabled:
        log.warning("subscription-first: %d pending run(s) of a disabled project ended", disabled)
    return expired + disabled


def without_fallback_request(job: DeepJobRow, client_job: dict[str, Any]) -> None:
    """Drop the kept original request once a subscription-first run ends for good (it would
    otherwise double the row for the whole retention)."""
    if "fallback_request" in client_job and isinstance(job.request, dict):
        job.request = {**job.request,
                       "client_job": {k: v for k, v in client_job.items()
                                      if k != "fallback_request"}}


def revert_to_api(job: DeepJobRow, client_job: dict[str, Any], outcome: str,
                  error: str | None, now: datetime) -> bool:
    """Called inside agent/runs.py's terminal-event transaction for a failed / timed-out
    subscription-first run: restore the original chat job and re-queue it for the API walk.
    False when this job is not a subscription-first job, was cancelled or belongs to a disabled
    project (the run then ends as usual)."""
    original = client_job.get("fallback_request")
    lane = client_job.get("fallback_capability")
    if (not client_job.get("subscription_first") or not isinstance(original, dict) or not lane
            or job.cancel_requested      # a cancel stays a cancel
            or (error or "").startswith(PROJECT_DISABLED + ":")):
        return False                  # the run ends as usual
    tried = {"model": client_job.get("model"), "outcome": outcome,
             "error": (error or "")[:_TRAIL_ERROR_CHARS]}
    job.capability = lane
    # subscription_tried: the failure that ends the subscription leg (see wants_subscription);
    # subscription_trail: every skip and failure, for the record.
    job.request = {**original, "subscription_tried": tried,
                   "subscription_trail": [*(original.get("subscription_trail") or []), tried]}
    job.status = "pending"
    job.started_at = None
    job.completed_at = None
    job.retry_count = 0
    job.error_message = None
    job.run_after = now
    log.warning("job %d: subscription %s %s (%s) - back to the %s API walk", job.id,
                client_job.get("model"), outcome, (error or "")[:120], lane)
    return True
