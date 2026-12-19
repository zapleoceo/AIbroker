"""Per-project subscription-first routing for chat jobs (owner decision 2026-11-26, project vera).

SUBSCRIPTION_PRIMARY (JSON) names, per project, a subscription model (`"model"`) or an ordered
list (`"models"`, codex-sub and/or claude-sub) and the chat lanes they serve FIRST, e.g.
`{"2": {"model": "codex-sub/gpt-6.1-sol", "capabilities": ["chat:smart"]}}`. chat:batch (mass
text analytics, owner 2026-12-18) also has a lane-wide default list, CHAT_BATCH_SUBSCRIPTION_MODELS,
for every project allowed agent runs; which model takes the job is services/subscription_chain.py.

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

Rotation: a failed run marks its model in `subscription_tried_models`; the dispatcher then hands
the job to the next listed model that can serve, and only when none is left to the API walk.
chat:batch waits (deferred BATCH_DEFER_S, no retry spent) up to its slot wait while every usable
subscription's lane share is full, and its API walk is gemini free keys, then the paid key.

The account must also be able to serve right now (`subscription_chain.account_block`): the billing gate passes, the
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
Only the projects listed in its `"projects"` (e.g. `[2]`) enter the lane; every other project keeps
the Gemini walk exactly as before, and a setting without a valid project list turns the lane off.
An unpinned vision job of a listed project goes to the first listed model whose account can serve now (Codex: its one
login; Claude: the least-loaded login of the project's policy that is not excluded, logged out,
paused or billing-gated); the rotation above applies, and the API walk is Gemini free keys, then
the paid key. Each model must be verified for input vision. The project needs llm:vision instead
of llm:agent (the client asked for `vision`, `is_broker_vision_run`). The models are allowed by
VISION_SUBSCRIPTION itself for the listed projects only (`broker_vision_violation`), so the
project's AGENT_PROJECT_POLICY models, and with them its ordinary agent runs, stay unchanged; the
allowlist, the policy's accounts and the billing gates apply as for a chat lane
(subscription_chain, broker_lane). The lane's share (`max_concurrent`) is global.
"""
from __future__ import annotations

import functools
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text, update

from aibroker.agent.accounts import stamp_pool
from aibroker.agent.policy import account_violation
from aibroker.agent.rpc import wake_worker
from aibroker.agent.subscription_input import subscription_messages
from aibroker.agent.subscription_job import prompt_for_messages
from aibroker.config import get_settings
from aibroker.db.engine import get_session
from aibroker.db.models import AgentRunRow, DeepJobRow, ProjectRow
from aibroker.providers.job_contract import subscription_prompt_problem
from aibroker.providers.subscriptions import PROVIDERS, subscription_model
from aibroker.services import subscription_chain
from aibroker.services.project_gate import PROJECT_DISABLED
from aibroker.services.subscription_chain import BATCH_LANE, Candidate
from aibroker.telemetry import audit

log = logging.getLogger(__name__)

PRIMARY_WALL_S = 180
PRIMARY_IDLE_S = 120
PRIMARY_DEADLINE_S = 300
# chat:batch: one analytics prompt may think for minutes; nobody waits on it interactively.
BATCH_WALL_S = 600
BATCH_IDLE_S = 300
BATCH_DEADLINE_S = 900       # counted from the handoff (a deferred job may be older)
BATCH_QUEUE_TIMEOUT_S = 120
BATCH_DEFER_S = 15           # recheck a full subscription lane share this often
# Per-project share of the shared subscription lane and how long a handed-off job may wait for a
# worker slot before it falls back to the API walk (both overridable per project entry).
DEFAULT_MAX_CONCURRENT = 2
DEFAULT_QUEUE_TIMEOUT_S = 20
_LOCK_NAMESPACE = 0x5B5C   # two-int advisory lock: (namespace, project id)
_AGENT_CAPABILITIES = tuple(PROVIDERS.values())
_VISION_LOCK_KEY = 0       # the vision lane's share is global: one key (no project has id 0)

VISION_LANE = "vision"
# The vision lane's own default: a backfill nobody waits on, so it may wait longer for a slot.
DEFAULT_VISION_QUEUE_TIMEOUT_S = 60

# Lanes a subscription may serve first (chat:deep stays on its long-context lane).
PRIMARY_CAPABILITIES = frozenset({"chat:fast", "chat:smart", "chat:sales", "chat:code",
                                  "chat:edit", "chat:batch", "structured", "prefilter",
                                  "translate"})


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


def _entry(project_id: int) -> dict[str, Any] | None:
    entry = _table().get(str(project_id))
    if (not isinstance(entry, dict) or not subscription_chain.entry_models(entry)
            or not isinstance(entry.get("capabilities"), list)):
        return None
    return entry


def _vision_entry() -> dict[str, Any] | None:
    """Parsed VISION_SUBSCRIPTION when it names at least one model and a list of project ids,
    else None (lane off)."""
    entry = _parse(get_settings().VISION_SUBSCRIPTION or "{}")
    models, projects = entry.get("models"), entry.get("projects")
    if (not isinstance(models, list) or not models
            or not all(isinstance(m, str) for m in models) or len(models) != len(set(models))
            or not isinstance(projects, list)
            or not all(isinstance(p, int) and not isinstance(p, bool) for p in projects)):
        return None
    return entry


def _lane_entry(project_id: int, capability: str) -> dict[str, Any] | None:
    """The project's entry when it lists `capability` (the vision lane: VISION_SUBSCRIPTION),
    else None."""
    if capability == VISION_LANE:
        return _vision_entry()
    entry = _entry(project_id)
    return entry if entry is not None and capability in entry["capabilities"] else None


def _int_setting(entry: dict[str, Any] | None, key: str, default: int) -> int:
    value = (entry or {}).get(key, default)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 \
        else default


def max_concurrent(project_id: int, capability: str | None = None) -> int:
    """How many of this project's subscription-first runs may be in one agent lane at once (the
    vision lane: every project's vision runs, in both agent lanes together)."""
    default = (get_settings().CHAT_BATCH_MAX_CONCURRENT if capability == BATCH_LANE
               else DEFAULT_MAX_CONCURRENT)
    entry = _lane_entry(project_id, capability) if capability else _entry(project_id)
    return _int_setting(entry, "max_concurrent", default)


def queue_timeout_s(project_id: int, capability: str | None = None) -> int:
    """How long a handed-off job may wait for a worker slot before the API fallback."""
    default = {BATCH_LANE: BATCH_QUEUE_TIMEOUT_S, VISION_LANE: DEFAULT_VISION_QUEUE_TIMEOUT_S}.get(
        capability or "", DEFAULT_QUEUE_TIMEOUT_S)
    entry = _lane_entry(project_id, capability) if capability else _entry(project_id)
    return _int_setting(entry, "queue_timeout_s", default)


def slot_wait_s(project_id: int, capability: str) -> int:
    """chat:batch only: how long (since the job was created) a job may wait for a free lane
    share of a usable subscription before it goes to the API walk. 0 for every other lane."""
    if capability != BATCH_LANE:
        return 0
    return _int_setting(_lane_entry(project_id, capability), "slot_wait_s",
                        get_settings().CHAT_BATCH_SLOT_WAIT_S)


def primary_models(project_id: int, capability: str) -> tuple[str, ...]:
    """The subscription models that serve `capability` first for this project, in order."""
    if capability == VISION_LANE:
        entry = _vision_entry()
        if entry is None or project_id not in entry["projects"]:
            return ()                  # not a listed project: today's Gemini walk, unchanged
        return subscription_chain.entry_models(entry)
    if capability not in PRIMARY_CAPABILITIES:
        return ()
    entry = _lane_entry(project_id, capability)
    if entry is not None:
        return subscription_chain.entry_models(entry)
    return subscription_chain.lane_default_models(capability)


def primary_model(project_id: int, capability: str) -> str | None:
    """The first subscription model that serves `capability` first for this project, or None."""
    models = primary_models(project_id, capability)
    return models[0] if models else None


def is_broker_vision_run(client_job: dict[str, Any] | None) -> bool:
    """A vision job the BROKER routed to a subscription (client_job is written by the broker,
    never by the client): llm:vision instead of llm:agent, models from VISION_SUBSCRIPTION."""
    cj = client_job or {}
    return cj.get("subscription_first") in (True, "true") and \
        cj.get("fallback_capability") == VISION_LANE


def broker_vision_violation(project_id: int, cli_model: str | None, account_id: str,
                            capability: str | None) -> str | None:
    """`policy_violation` for a broker vision run: the model must be one VISION_SUBSCRIPTION
    lists for this project (on that agent capability), the account must be allowed by the
    project's policy. None when the run fits."""
    listed = any(m.partition("/")[2] == cli_model
                 and PROVIDERS.get(m.partition("/")[0]) == capability
                 for m in primary_models(project_id, VISION_LANE))
    if not listed:
        return "model_not_allowed"
    return account_violation(project_id, account_id, capability)


async def _in_flight(s: Any, project_id: int, capability: str, lane: str | None = None) -> int:
    """This project's subscription-first runs queued or running in one agent lane; for the
    vision `lane`, every project's vision runs in both agent lanes (one global share)."""
    if lane == VISION_LANE:
        rows = (await s.execute(
            select(DeepJobRow.request["client_job"]["fallback_capability"])
            .where(DeepJobRow.capability.in_(_AGENT_CAPABILITIES),
                   DeepJobRow.status.in_(("pending", "running"))))).all()
        return sum(1 for (fallback,) in rows if fallback == VISION_LANE)
    rows = (await s.execute(
        select(DeepJobRow.request["client_job"]["subscription_first"],
               DeepJobRow.request["client_job"]["fallback_capability"])
        .where(DeepJobRow.project_id == project_id, DeepJobRow.capability == capability,
               DeepJobRow.status.in_(("pending", "running"))))).all()
    return sum(1 for (first, fallback) in rows
               if first in (True, "true") and fallback != VISION_LANE)


def wants_subscription(project_id: int, capability: str, req: dict[str, Any]) -> bool:
    """True when this claimed chat job should go to a subscription before any API key: an
    untried model is listed for the lane. A job that pins an API `model` or sets `key_tier`
    keeps its own API path."""
    if req.get("key_tier") or req.get("model"):
        return False
    tried = subscription_chain.tried_models(req)
    if tried is None:
        return False
    return any(m not in tried for m in primary_models(project_id, capability))


def _note(notes: list[str] | None, reason: str) -> None:
    if notes is not None:
        notes.append(reason[:300])


async def hand_off(row: DeepJobRow, project: ProjectRow, req: dict[str, Any],
                   notes: list[str] | None = None) -> bool:
    """Turn the claimed chat job into a subscription run in place, on the first listed model
    that can serve now (subscription_chain.choose). True when the job left the API path: handed
    off, or (chat:batch) deferred a few seconds because every usable subscription's lane share
    is full. False leaves the job to the normal API walk; why is logged and added to `notes`."""
    models = primary_models(project.id, row.capability)
    tried = subscription_chain.tried_models(req) or frozenset()
    if not models:
        return False
    if problem := subscription_chain.request_problem(req):
        return _skip(row, notes, problem)
    try:
        messages, attachments = subscription_messages(list(req.get("messages") or []))
    except ValueError as exc:
        return _skip(row, notes, str(exc))
    if attachments and not all(
            "vision" in (subscription_model(m).capabilities if subscription_model(m) else ())
            for m in models):
        return _skip(row, notes, "image input, no vision")
    prompt = prompt_for_messages(messages, req.get("response_format"))
    if problem := subscription_prompt_problem(prompt):
        return _skip(row, notes, problem)

    async def has_room(capability: str) -> bool:
        async with get_session() as s:
            return await _in_flight(s, project.id, capability, row.capability) < max_concurrent(
                project.id, row.capability)

    choice = await subscription_chain.choose(project, models, tried, has_room,
                                             broker_lane=row.capability == VISION_LANE)
    if choice.candidate is None:
        if choice.lane_full and await _defer(row, project.id):
            return True
        return _skip(row, notes, "; ".join(choice.skipped) or "no subscription listed")
    return await _move(row, project, req, choice.candidate, prompt, attachments, notes)


def _skip(row: DeepJobRow, notes: list[str] | None, reason: str) -> bool:
    log.warning("job %d: subscription-first skipped (%s)", row.id, reason[:300])
    _note(notes, reason)
    return False


async def _defer(row: DeepJobRow, project_id: int) -> bool:
    """chat:batch: every usable subscription is busy with this project's share - put the job
    back for BATCH_DEFER_S (no retry spent) while it is younger than its slot wait."""
    wait = slot_wait_s(project_id, row.capability)
    now = datetime.now(UTC).replace(tzinfo=None)
    since = _lane_since(row)
    if not wait or since is None or (now - since).total_seconds() >= wait:
        return False
    async with get_session() as s:
        moved = await s.execute(
            update(DeepJobRow)
            .where(DeepJobRow.id == row.id, DeepJobRow.status == "running",
                   DeepJobRow.started_at == row.started_at,
                   DeepJobRow.cancel_requested.is_(False))
            .values(status="pending", started_at=None,
                    run_after=now + timedelta(seconds=BATCH_DEFER_S),
                    result_meta={**(row.result_meta or {}),
                                 "pending_reason": "subscription_lane_full"})
            .execution_options(synchronize_session=False))
    return bool(moved.rowcount)


def _lane_since(row: DeepJobRow) -> datetime | None:
    """When the job entered its chat lane: its creation, or the operator reroute
    (scripts/reroute_to_batch.py stamps result_meta.lane_since) of an older agent job."""
    stamp = (row.result_meta or {}).get("lane_since")
    if isinstance(stamp, str):
        try:
            return datetime.fromisoformat(stamp)
        except ValueError:
            pass
    return row.created_at


def _limits(row: DeepJobRow) -> tuple[int, int, int]:
    """(wall, idle, deadline_s counted from job creation) of the handed-off run. deadline_s is
    the job's age plus this leg's budget, so a rotation to the next subscription after a failed
    one still gets its full time."""
    wall, idle, budget = ((BATCH_WALL_S, BATCH_IDLE_S, BATCH_DEADLINE_S)
                          if row.capability == BATCH_LANE
                          else (PRIMARY_WALL_S, PRIMARY_IDLE_S, PRIMARY_DEADLINE_S))
    age = 0 if row.created_at is None else int(
        (datetime.now(UTC).replace(tzinfo=None) - row.created_at).total_seconds())
    return wall, idle, max(age, 0) + budget


async def _fresh_run(s: Any, run_id: int, project_id: int, cand: Candidate) -> None:
    """The agent_runs row of this handoff. A job that already ran on another subscription (the
    rotation after a failure, or a rerouted agent job) keeps its row and event log: the row is
    reset for the new leg and its event numbering continues (events are keyed by run + seq)."""
    run = await s.get(AgentRunRow, run_id)
    if run is None:
        s.add(AgentRunRow(run_id=run_id, project_id=project_id, capability=cand.capability,
                          task_id="jobs", account_id=cand.account_id, model=cand.cli_model))
        return
    await stamp_pool(s, run)
    run.capability, run.account_id, run.model, run.task_id = (
        cand.capability, cand.account_id, cand.cli_model, "jobs")
    run.outcome = run.session_id = run.resume_session_id = run.workspace = None
    run.cancel_requested = False
    run.quota_waits = 0
    # the usage of the previous leg is not this leg's (its events keep it)
    run.billing_mode = run.usage_source = run.cost_usd = None
    run.usage_input_tokens = run.usage_output_tokens = None
    run.usage_cache_read_tokens = run.usage_turns = None


async def _move(row: DeepJobRow, project: ProjectRow, req: dict[str, Any], cand: Candidate,
                prompt: str, attachments: list[Any], notes: list[str] | None) -> bool:
    wall, idle, deadline = _limits(row)
    request = {
        # Short limits: a slow or queued subscription must fall back to the API walk quickly
        # (deadline_s counts from job creation and holds this leg's budget from the handoff;
        # a worker backlog ends in the fallback through queue_timeout_s).
        "prompt": prompt, "task_id": "jobs", "account_id": cand.account_id, "session_id": None,
        "wall_timeout_s": wall, "idle_timeout_s": idle, "allowed_tools": [],
        "model": cand.cli_model, "deadline_s": deadline, "attachments": attachments,
        "run_mode": "autonomous",
        "accept_paid_continuation_risk": False,
        "client_job": {"capability": row.capability, "provider": cand.provider,
                       "model": cand.model_id, "response_format": req.get("response_format"),
                       "workflow": req.get("workflow"), "tools": [], "tool_choice": None,
                       "terminal_tools": [], "no_shell": True, "subscription_first": True,
                       "queue_timeout_s": queue_timeout_s(project.id, row.capability),
                       "fallback_capability": row.capability, "fallback_request": req},
    }
    cap = max_concurrent(project.id, row.capability)
    lock_key = _VISION_LOCK_KEY if row.capability == VISION_LANE else project.id
    async with get_session() as s:
        if s.bind.dialect.name == "postgresql":   # pragma: no cover — Postgres-only lock
            # One handoff per lane share at a time, so concurrent dispatcher tasks cannot
            # overshoot the cap (released at commit).
            await s.execute(text("SELECT pg_advisory_xact_lock(:ns, :k)"),
                            {"ns": _LOCK_NAMESPACE, "k": lock_key})
        full = await _in_flight(s, project.id, cand.capability, row.capability) >= cap
        if not full:
            moved = await s.execute(
                update(DeepJobRow)
                .where(DeepJobRow.id == row.id, DeepJobRow.status == "running",
                       DeepJobRow.started_at == row.started_at,
                       DeepJobRow.cancel_requested.is_(False))   # a cancel stays a cancel
                .values(capability=cand.capability, request=request, status="pending",
                        started_at=None, retry_count=0, error_message=None,
                        run_after=datetime.now(UTC).replace(tzinfo=None))
                .execution_options(synchronize_session=False))
            if not moved.rowcount:
                return False      # re-claimed, finished or cancelled: the API path handles it
            await _fresh_run(s, row.id, project.id, cand)
    if full:
        # `choose` saw room, but concurrent handoffs filled the share meanwhile (checked again
        # under the lock): chat:batch waits for a slot like a share that was full from the start
        if await _defer(row, project.id):
            return True
        log.info("job %d: %s lane share full (%d) - straight to the API walk",
                 row.id, cand.model_id, cap)
        _note(notes, f"{cand.model_id}: lane share full")
        return False
    log.info("job %d (%s) sent to %s first", row.id, row.capability, cand.model_id)
    await audit(actor=f"project:{project.name}", action="subscription_first",
                target=f"job:{row.id}", metadata={"lane": row.capability, "model": cand.model_id,
                                                  "account": cand.account_id})
    await wake_worker(cand.capability, row.id)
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
                   DeepJobRow.run_after, DeepJobRow.request["client_job"]["subscription_first"],
                   DeepJobRow.request["client_job"]["queue_timeout_s"],
                   DeepJobRow.request["deadline_s"], ProjectRow.is_active)
            .outerjoin(ProjectRow, ProjectRow.id == DeepJobRow.project_id)
            .where(DeepJobRow.capability.in_(_AGENT_CAPABILITIES),
                   DeepJobRow.status == "pending"))).all()
    expired = disabled = 0
    for job_id, project_id, created_at, handed_at, first, wait_s, deadline_s, active in rows:
        if first not in (True, "true"):
            continue
        # a handoff stores its own limits (chat:batch's are longer); older ones use the defaults
        wait = wait_s if isinstance(wait_s, int) and wait_s > 0 else queue_timeout_s(project_id)
        limit = (deadline_s if isinstance(deadline_s, int | float) and deadline_s > 0
                 else PRIMARY_DEADLINE_S)
        waited_out = handed_at is not None and (now - handed_at).total_seconds() > wait
        overdue = (now - created_at).total_seconds() > limit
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
        log.warning("subscription-first: %d pending run(s) got no codex slot in time - back to "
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
    job.capability = lane
    tried = original.get("subscription_tried_models")
    tried = [m for m in tried if isinstance(m, str)] if isinstance(tried, list) else []
    job.request = {**original, "subscription_tried": {"model": client_job.get("model"),
                                                     "outcome": outcome,
                                                     "error": (error or "")[:300]},
                   "subscription_tried_models": [*tried, client_job.get("model")]}
    job.status = "pending"
    job.started_at = None
    job.completed_at = None
    job.retry_count = 0
    job.error_message = None
    job.run_after = now
    log.warning("job %d: subscription %s %s (%s) - back to the %s API walk", job.id,
                client_job.get("model"), outcome, (error or "")[:120], lane)
    return True
