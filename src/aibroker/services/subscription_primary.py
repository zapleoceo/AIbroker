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
dashboard) AND scope llm:agent, policy allows the model, expressible request. Client tools and
explicit key tiers keep their API path except the named, project-granted Sniffer read tools.
The CLI cannot apply
`max_tokens` / `temperature`; the subscription leg ignores them. The run never gets a shell
(`no_shell`): triaged chat text is third-party input.
"""
from __future__ import annotations

import functools
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text, update

from aibroker.agent import opencode_qa
from aibroker.agent.accounts import stamp_pool
from aibroker.agent.client_tools import sniffer_catalog_tools
from aibroker.agent.rpc import wake_worker
from aibroker.agent.subscription_input import subscription_messages
from aibroker.agent.subscription_job import prompt_for_messages
from aibroker.config import get_settings
from aibroker.db.engine import get_session
from aibroker.db.models import AgentRunRow, DeepJobRow, ProjectRow
from aibroker.providers.job_contract import subscription_prompt_problem
from aibroker.providers.subscriptions import (
    NIGHTLY_MODELS,
    NIGHTLY_QUEUE,
    PROVIDERS,
    VIDEO_MODEL,
    VIDEO_QUEUE,
    subscription_model,
    subscription_tools_accepted,
)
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
OPENCODE_QUEUE_TIMEOUT_S = 60    # its few places are shared by all projects
_LOCK_NAMESPACE = 0x5B5C   # two-int advisory lock: (namespace, project id)
_AGENT_CAPABILITIES = tuple(PROVIDERS.values())

# Lanes a subscription may serve first (chat:deep stays on its long-context lane).
PRIMARY_CAPABILITIES = frozenset({"chat:fast", "chat:smart", "chat:sales", "chat:code",
                                  "chat:edit", "chat:batch", "structured", "prefilter",
                                  "translate"})


@functools.lru_cache(maxsize=4)
def _parse(raw: str) -> dict[str, Any]:
    """Parsed SUBSCRIPTION_PRIMARY, cached per raw value (a bad value logs once)."""
    try:
        table = json.loads(raw)
    except ValueError:
        log.error("SUBSCRIPTION_PRIMARY is not valid JSON: subscription-first routing off")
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


def _lane_entry(project_id: int, capability: str) -> dict[str, Any] | None:
    """The project's entry when it lists `capability`, else None."""
    entry = _entry(project_id)
    return entry if entry is not None and capability in entry["capabilities"] else None


def _int_setting(entry: dict[str, Any] | None, key: str, default: int) -> int:
    value = (entry or {}).get(key, default)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 \
        else default


def max_concurrent(project_id: int, capability: str | None = None) -> int:
    """How many of this project's subscription-first runs may be in one agent lane at once."""
    default = (get_settings().CHAT_BATCH_MAX_CONCURRENT if capability == BATCH_LANE
               else DEFAULT_MAX_CONCURRENT)
    entry = _lane_entry(project_id, capability) if capability else _entry(project_id)
    return _int_setting(entry, "max_concurrent", default)


def queue_timeout_s(project_id: int, capability: str | None = None) -> int:
    """How long a handed-off job may wait for a worker slot before the API fallback."""
    default = BATCH_QUEUE_TIMEOUT_S if capability == BATCH_LANE else DEFAULT_QUEUE_TIMEOUT_S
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


async def _in_flight(s: Any, project_id: int, capability: str) -> int:
    """This project's subscription-first runs queued or running in one agent lane."""
    rows = (await s.execute(
        select(DeepJobRow.request["client_job"]["subscription_first"])
        .where(DeepJobRow.project_id == project_id, DeepJobRow.capability == capability,
               DeepJobRow.status.in_(("pending", "running"))))).all()
    return sum(1 for (first,) in rows if first in (True, "true"))


def _sniffer_client_tools(project_id: int, capability: str, req: dict[str, Any],
                          models: tuple[str, ...] | None) -> bool:
    """An explicit grant for the read-only Sniffer tools on its named queue."""
    grant = get_settings().SNIFFER_SUBSCRIPTION_PROJECT_ID
    if (not grant or project_id != grant or capability != "chat:sales" or not models
            or req.get("queue") != "agent.sniffer" or req.get("key_tier") != "free"
            or req.get("tool_choice") not in (None, "auto")):
        return False
    return sniffer_catalog_tools(req.get("tools"))


def wants_subscription(project_id: int, capability: str, req: dict[str, Any],
                       models: tuple[str, ...] | None = None) -> bool:
    """True when this claimed chat job should go to a subscription before any API key: an
    untried model is listed for the lane (or, for a route queue, `models`: its leading
    subscription steps). An API model pin keeps the API path. An explicit key tier does too,
    except `subscription` and the Sniffer read-tool handoff with a free API fallback."""
    explicit_tier = req.get("key_tier") and not subscription_chain.subscription_only(req) and not (
        req.get("queue") == VIDEO_QUEUE and req.get("key_tier") == "free")
    if req.get("model") or (explicit_tier and not _sniffer_client_tools(
            project_id, capability, req, models)):
        return False
    tried = subscription_chain.tried_models(req)
    if tried is None:
        return False
    listed = primary_models(project_id, capability) if models is None else models
    return any(m not in tried for m in listed)


def _note(notes: list[str] | None, reason: str) -> None:
    if notes is not None:
        notes.append(reason[:300])


async def hand_off(row: DeepJobRow, project: ProjectRow, req: dict[str, Any],
                   notes: list[str] | None = None, *, models: tuple[str, ...] | None = None,
                   budgets: dict[str, int] | None = None,
                   proofs: subscription_chain.AccountProofs | None = None,
                   queue_deadline_s: float | None = None, full_step: bool = False,
                   route: dict[str, Any] | None = None) -> bool:
    """Turn the claimed chat job into a subscription run in place, on the first listed model
    that can serve now (subscription_chain.choose). True when the job left the API path: handed
    off, or (chat:batch) deferred a few seconds because every usable subscription's lane share
    is full. False leaves the job to the normal API walk; why is logged and added to `notes`."""
    video = (route or {}).get("queue") == VIDEO_QUEUE
    if video and (models != (VIDEO_MODEL,) or row.capability != "vision"
                  or req.get("queue") != VIDEO_QUEUE or req.get("tools")
                  or subscription_chain.video_problem(project)):
        return _skip(row, notes, "video subscription refused")
    native_tools = _sniffer_client_tools(project.id, row.capability, req, models)
    # A route queue passes its own subscription steps (in order) and each step's time budget.
    models = primary_models(project.id, row.capability) if models is None else models
    models = subscription_chain.allowed_models(req, models)
    if native_tools:
        models = tuple(m for m in models if subscription_tools_accepted(m, project.id))
    tried = subscription_chain.tried_models(req) or frozenset()
    if not models:
        return False
    if problem := subscription_chain.request_problem(req, allow_client_tools=native_tools):
        return _skip(row, notes, problem)
    try:
        messages, attachments = subscription_messages(list(req.get("messages") or []))
    except ValueError as exc:
        return _skip(row, notes, str(exc))
    if video and not attachments:
        return _skip(row, notes, "video frames required")
    if attachments and not video:       # OpenCode takes only text: the other models still see the image
        models = tuple(m for m in models if not opencode_qa.is_opencode(m))
        if not models:
            return _skip(row, notes, "image input, no vision")
    if attachments and not video and not all(
            "vision" in (subscription_model(m).capabilities if subscription_model(m) else ())
            for m in models):
        return _skip(row, notes, "image input, no vision")
    if native_tools and attachments:
        return _skip(row, notes, "Sniffer tools accept text input only")
    prompt = prompt_for_messages(messages, req.get("response_format"))
    if problem := subscription_prompt_problem(prompt):
        return _skip(row, notes, problem)

    async def has_room(capability: str) -> bool:
        async with get_session() as s:
            return await _in_flight(s, project.id, capability) < max_concurrent(
                project.id, row.capability)

    if (route or {}).get("queue") == NIGHTLY_QUEUE:
        if models != NIGHTLY_MODELS or req.get("queue") != NIGHTLY_QUEUE or attachments or NIGHTLY_MODELS[-1] in tried:
            return _skip(row, notes, "invalid nightly handoff")
        for model in NIGHTLY_MODELS:
            if model in tried or not subscription_chain.nightly_allowed(project, model):
                continue
            provider = model.partition("/")[0]
            candidate = Candidate(model, provider, subscription_chain.PROVIDERS[provider], "owner")
            if await subscription_chain.account_block(provider, "owner") or not await has_room(candidate.capability):
                continue
            return await _move(row, project, req, candidate, prompt, [], notes, (budgets or {})[model],
                               queue_deadline_s=queue_deadline_s, full_step=full_step, route=route)
        return _skip(row, notes, "no available nightly subscription")
    if video:
        if problem := await subscription_chain.account_block("codex-sub", "owner", video=True):
            return _skip(row, notes, problem)
        candidate = Candidate(VIDEO_MODEL, "codex-sub", "agent:codex", "owner")
        return await _move(row, project, req, candidate, prompt, attachments, notes,
                           (budgets or {})[VIDEO_MODEL], queue_deadline_s=queue_deadline_s, route=route)
    choice = await (subscription_chain.choose(project, models, tried, has_room, proofs=proofs)
                    if proofs else subscription_chain.choose(project, models, tried, has_room))
    if choice.candidate is None:
        if choice.lane_full and "_queue_next" not in req and await _defer(row, project.id):
            return True
        return _skip(row, notes, "; ".join(choice.skipped) or "no subscription listed")
    budget_s = (budgets or {}).get(choice.candidate.model_id)
    answer = (opencode_qa.verdict_format(project.id, req)
              if opencode_qa.is_opencode(choice.candidate.model_id) else None)
    if answer:
        prompt = prompt_for_messages(messages, answer)
    return await _move(row, project, req, choice.candidate, prompt, attachments, notes, budget_s,
                       queue_deadline_s=queue_deadline_s, full_step=full_step,
                       native_tools=native_tools, route=_choice_route(route, choice), response_format=answer)


def _choice_route(route: dict[str, Any] | None, choice: subscription_chain.Choice) -> dict[str, Any] | None:
    if not route or not choice.skipped_steps:
        return route
    timeouts = {step["model"]: step["timeout_ms"]
                for step in (route.get("plan") or {}).get("steps", [])}
    skipped = [{"provider": model.partition("/")[0], "model": model,
                "timeout_ms": timeouts.get(model), "reason": reason.value}
               for model, reason in choice.skipped_steps]
    return {**route, "skipped_steps": [*route.get("skipped_steps", []), *skipped]}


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


def _limits(row: DeepJobRow, budget_s: int | None = None) -> tuple[int, int, int]:
    """(wall, idle, deadline_s counted from job creation) of the handed-off run. deadline_s is
    the job's age plus this leg's budget, so a rotation to the next subscription after a failed
    one still gets its full time."""
    wall, idle, budget = ((BATCH_WALL_S, BATCH_IDLE_S, BATCH_DEADLINE_S)
                          if row.capability == BATCH_LANE
                          else (PRIMARY_WALL_S, PRIMARY_IDLE_S, PRIMARY_DEADLINE_S))
    if budget_s:                       # a route queue step: its own time budget bounds the leg
        wall = idle = budget = budget_s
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
                prompt: str, attachments: list[Any], notes: list[str] | None,
                budget_s: int | None = None, *, queue_deadline_s: float | None = None,
                full_step: bool = False, native_tools: bool = False, route: dict[str, Any] | None = None,
                response_format: dict[str, Any] | None = None) -> bool:
    wall, idle, deadline = _limits(row, budget_s)
    wait_s = queue_timeout_s(project.id, row.capability)
    if opencode_qa.is_opencode(cand.model_id):
        wait_s = max(wait_s, OPENCODE_QUEUE_TIMEOUT_S)
    if budget_s:
        wait_s = min(wait_s, budget_s)      # waiting for a worker slot is part of the step's time
    if queue_deadline_s is not None:
        age = (datetime.now(UTC).replace(tzinfo=None) - row.created_at).total_seconds()
        remaining_s = int(queue_deadline_s - max(age, 0))
        if remaining_s <= 0:
            return _skip(row, notes, "queue deadline elapsed or less than one second remains")
        wait_s = min(wait_s, remaining_s)
        if not full_step:       # an agent chain's step, once started, keeps its own timeout
            wall, idle = min(wall, remaining_s), min(idle, remaining_s)
        deadline = min(deadline, int(queue_deadline_s))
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
                       "model": cand.model_id,
                       "response_format": response_format or req.get("response_format"),
                       "workflow": req.get("workflow"),
                       "tools": req["tools"] if native_tools else [],
                       "tool_choice": "required" if native_tools else None,
                       # the Codex App Server namespace; Claude gets the tools over its MCP channel
                       **({"sniffer_direct_tools": True}
                          if native_tools and cand.provider == "codex-sub" else {}),
                       "terminal_tools": [], "no_shell": True, "subscription_first": True,
                       "queue_timeout_s": wait_s,
                       "fallback_capability": row.capability, "fallback_request": req},
    }
    if cand.worker_verified:
        request["client_job"]["worker_verified_model"] = True
    if route:
        request["client_job"]["route"] = route
        if route.get("queue") == VIDEO_QUEUE:
            request["client_job"]["confirm_video_model"] = True
        request["client_job"]["route_started_at"] = datetime.now(UTC).replace(tzinfo=None).isoformat()
    cap = max_concurrent(project.id, row.capability)
    async with get_session() as s:
        if s.bind.dialect.name == "postgresql":   # pragma: no cover — Postgres-only lock
            # One handoff per project at a time, so concurrent dispatcher tasks cannot
            # overshoot the cap (released at commit).
            await s.execute(text("SELECT pg_advisory_xact_lock(:ns, :k)"),
                            {"ns": _LOCK_NAMESPACE, "k": project.id})
        full = await _in_flight(s, project.id, cand.capability) >= cap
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


def subscription_route(client_job: dict[str, Any], outcome: str, now: datetime) -> dict[str, Any]:
    """Append the actual subscription leg, including its worker wait. Legacy jobs lack a start."""
    route = client_job["route"]
    selected = {"provider": client_job["provider"], "model": client_job["model"]}
    started = client_job.get("route_started_at")
    ms = max(0, int((now - datetime.fromisoformat(started)).total_seconds() * 1000)) if started else None
    status = {"completed": "ok", "timed_out": "timeout"}.get(outcome, outcome)
    step = {**selected, "ms": ms, "outcome": status}
    return {**route, "steps": [*route["steps"], step], "chosen": selected if status == "ok" else None}


def video_fallback(outcome: str, error: str | None) -> bool:
    """Only classified operational failures. Never infer consent from free-form text."""
    detail = (error or "").lower()
    if any(word in detail for word in ("401", "403", "auth", "forbidden", "permission", "not allowed",
                                       "not_allowed", "access denied", "billing", "budget")):
        return False
    return (outcome == "timed_out" or (outcome == "failed" and detail.partition(":")[0] in {
        "quota_exhausted", "model_unavailable", "account_unavailable", "adapter_unavailable",
        "service_unavailable"}))


def revert_to_api(job: DeepJobRow, client_job: dict[str, Any], outcome: str,
                  error: str | None, now: datetime, account: str | None = None) -> bool:
    """Called inside agent/runs.py's terminal-event transaction for a failed / timed-out
    subscription-first run: restore the original chat job and re-queue it for the API walk.
    A published tool call commits the job to its live subscription turn. A failed turn ends
    there because the client may already have acted on that call."""
    original = client_job.get("fallback_request")
    lane = client_job.get("fallback_capability")
    if (not client_job.get("subscription_first") or not isinstance(original, dict) or not lane
            or job.cancel_requested      # a cancel stays a cancel
            or (client_job.get("tools") and (job.result_meta or {}).get("client_tool_published"))
            or (error or "").startswith(PROJECT_DISABLED + ":")):
        return False                  # the run ends as usual
    if original.get("queue") == VIDEO_QUEUE and (
            client_job.get("model") != VIDEO_MODEL or lane != "vision"
            or not video_fallback(outcome, error)):
        return False
    if job.result_meta:     # the next leg must not answer under the failed attempt's model
        job.result_meta = {k: v for k, v in job.result_meta.items()
                           if k not in ("model_observations", "observations_truncated")}
    if client_job.get("route"):
        job.result_meta = {**(job.result_meta or {}), "route": subscription_route(client_job, outcome, now)}
    job.capability = lane
    tried = original.get("subscription_tried_models")
    tried = [m for m in tried if isinstance(m, str)] if isinstance(tried, list) else []
    job.request = {**original, "subscription_tried": {"model": client_job.get("model"),
                                                     "outcome": outcome,
                                                     "error": (error or "")[:300]},
                   "subscription_tried_models": [*tried, client_job.get("model")]}
    if (error or "").startswith("quota_exhausted:"):     # read by services/queue_quota.py
        job.request["subscription_quota_refusals"] = [*(original.get("subscription_quota_refusals") or []),
                                                      [client_job.get("model"), account]]
    job.status = "pending"
    job.started_at = None
    job.completed_at = None
    job.retry_count = 0
    job.error_message = None
    job.run_after = now
    log.warning("job %d: subscription %s %s (%s) - back to the %s API walk", job.id,
                client_job.get("model"), outcome, (error or "")[:120], lane)
    return True
