"""Agent-run service: create (validate, dedupe), read, events, cancel.

A run is a deep_jobs row (capability `agent:*`) plus an agent_runs side row;
the dispatcher for LLM jobs never claims it (job_queue excludes `agent:%`).
"""
from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from aibroker.agent.attachments import strip_attachment_data
from aibroker.agent.events import (
    MAX_TEXT_CHARS,
    OUTCOME_BY_TYPE,
    TERMINAL_TYPES,
    AnyEvent,
    RunCancelled,
    RunFailed,
    RunWaitingQuota,
    Usage,
    WorkspaceReady,
)
from aibroker.agent.executor_paths import normalize_paths, paths_overlap
from aibroker.agent.executor_profile import (
    ExecutorProfileConfig,
    executor_profile_config,
    parallel_runs,
)
from aibroker.agent.job_files import store_files
from aibroker.agent.lock import Lease, check_fence, reap_attempt_session
from aibroker.agent.redact import REDACTED, redact, redact_final_text, redact_obj
from aibroker.agent.subscription_job import output_problem
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AgentRunEventRow, AgentRunRow, DeepJobRow, ProjectRow
from aibroker.services.deep_jobs import (
    _DEDUP_WINDOW_S,
    PRIORITY_BATCH,
    _notify_dispatcher,
    payload_hash,
    replayed_job_id,
)
from aibroker.services.project_gate import PROJECT_DISABLED
from aibroker.services.request_cap import admit_keyed_request, return_request
from aibroker.services.subscription_primary import (
    revert_to_api,
    subscription_route,
    without_fallback_request,
)

IN_FLIGHT = ("pending", "running")


class RunConflict(Exception):
    """The request clashes with existing state (HTTP 409)."""


class ExecutorProjectBusy(RunConflict):
    """An unfinished agent-executor run already holds the project key (HTTP 409)."""

    def __init__(self, project_key: str) -> None:
        super().__init__(f"project_workspace_busy: an unfinished agent-executor run holds "
                         f"project {project_key!r}")


class ExecutorSlotsFull(RunConflict):
    """Confirmed refusal before any run was created (HTTP 409)."""

    def __init__(self) -> None:
        super().__init__("project_workspace_busy: executor_slots_full: no free agent-executor slot")


class RunRejected(Exception):
    """The request is not allowed as stated (HTTP 400)."""


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def _find_by_idempotency(project_id: int, key: str) -> tuple[AgentRunRow, DeepJobRow] | None:
    async with get_session() as s:
        row = (await s.execute(
            select(AgentRunRow, DeepJobRow)
            .join(DeepJobRow, DeepJobRow.id == AgentRunRow.run_id)
            .where(AgentRunRow.project_id == project_id, AgentRunRow.idempotency_key == key)
        )).first()
    return (row[0], row[1]) if row else None


async def idempotency_key_used(project_id: int, key: str | None) -> bool:
    """A submit with this key creates nothing: `create_run` returns the key's run or a conflict."""
    return key is not None and await _find_by_idempotency(project_id, key) is not None


def _inflight_where(project_id: int, capability: str) -> tuple[Any, ...]:
    cutoff = _now() - timedelta(seconds=_DEDUP_WINDOW_S)
    return (DeepJobRow.project_id == project_id, DeepJobRow.capability == capability,
            DeepJobRow.status.in_(IN_FLIGHT), DeepJobRow.created_at > cutoff)


async def _find_inflight(s: AsyncSession, project_id: int, capability: str, phash: str) -> int | None:
    return (await s.execute(
        select(DeepJobRow.id)
        .where(*_inflight_where(project_id, capability), DeepJobRow.payload_hash == phash)
        .order_by(DeepJobRow.created_at.desc()).limit(1)
    )).scalars().first()


async def _find_inflight_by_account_hash(s: AsyncSession, project_id: int, capability: str,
                                         request: dict[str, Any]) -> int | None:
    """A keyless /v1/jobs run stored while its dedup hash still held the broker-picked account.
    That hash is rebuilt with each in-flight run's OWN account, so neither today's pick nor a
    changed account list can miss it."""
    rows = (await s.execute(
        select(DeepJobRow.id, DeepJobRow.payload_hash, AgentRunRow.account_id)
        .join(AgentRunRow, AgentRunRow.run_id == DeepJobRow.id)
        .where(*_inflight_where(project_id, capability))
        .order_by(DeepJobRow.created_at.desc())
    )).all()
    hashes: dict[str, str] = {}
    for run_id, stored, account in rows:
        if account not in hashes:
            hashes[account] = payload_hash(project_id, capability, {**request, "account_id": account})
        if stored == hashes[account]:
            return run_id
    return None


async def _lock_dedup(s: AsyncSession, project_id: int,
                      slot_projects: frozenset[int] = frozenset()) -> None:
    """Make the project's keyless "look, then insert" atomic: FOR NO KEY UPDATE on the project
    row until this transaction ends (safe under transaction pooling; a no-op on SQLite). An executor
    submit takes the rows of every executor project, in id order: they count the slots one by one."""
    await s.execute(select(ProjectRow.id).where(ProjectRow.id.in_({project_id, *slot_projects}))
                    .order_by(ProjectRow.id).with_for_update(key_share=True))


async def _find_duplicate(s: AsyncSession, project_id: int, capability: str, phash: str,
                          request: dict[str, Any], broker_picked: bool) -> int | None:
    """The in-flight run an identical submit joins; `broker_picked` = a /v1/jobs account."""
    existing = await _find_inflight(s, project_id, capability, phash)
    if existing is None and broker_picked:
        existing = await _find_inflight_by_account_hash(s, project_id, capability, request)
    return existing


async def _check_resume(s: AsyncSession, project_id: int, capability: str, account_id: str, session_id: str) -> None:
    """Resume only an EXACT session a previous run of this project produced for
    the SAME account; never one that is still in use. No "last"/"continue"."""
    owners = (await s.execute(
        select(AgentRunRow.account_id, DeepJobRow.status)
        .join(DeepJobRow, DeepJobRow.id == AgentRunRow.run_id)
        .where(AgentRunRow.project_id == project_id,
               AgentRunRow.capability == capability,
               AgentRunRow.session_id == session_id)
    )).all()
    if not owners:
        raise RunRejected("session_id was not produced by a previous run of this project")
    if any(o[0] != account_id for o in owners):
        raise RunRejected("session_id belongs to a different account_id")
    if any(o[1] in IN_FLIGHT for o in owners):
        raise RunConflict("session_id is in use by a run that has not finished")


async def _reserve_executor(s: AsyncSession, project_key: str, capability: str, paths: list[str],
                            cfg: ExecutorProfileConfig, slots: int | None) -> None:
    """The caller serializes the admission and insert in the same transaction."""
    project_keys = {project_key}
    if repo := cfg.repos.get(project_key):
        project_keys.update(key for key, candidate in cfg.repos.items()
                            if candidate.url.casefold() == repo.url.casefold())
    runs = (await s.execute(
        select(AgentRunRow.capability, AgentRunRow.executor_project_key, AgentRunRow.executor_paths)
        .where(AgentRunRow.outcome.is_(None), AgentRunRow.executor_project_key.is_not(None),
               or_(AgentRunRow.executor_project_key.in_(project_keys), AgentRunRow.capability == capability))
    )).all()
    if any(key in project_keys and (not parallel_runs(capability) or not parallel_runs(other)
                                   or paths_overlap(paths, held_paths))
           for other, key, held_paths in runs):
        raise ExecutorProjectBusy(project_key)
    if slots is not None and sum(other == capability for other, _, _ in runs) >= slots:
        raise ExecutorSlotsFull


async def create_run(
    *, project: ProjectRow, capability: str, prompt: str, task_id: str, account_id: str,
    session_id: str | None, idempotency_key: str | None, wall_timeout_s: int,
    idle_timeout_s: int, allowed_tools: list[str], model: str | None = None,
    deadline_s: int = 21600, attachments: list[dict[str, Any]] | None = None,
    run_mode: str = "autonomous", accept_paid_continuation_risk: bool = False,
    client_job: dict[str, Any] | None = None,
    job_idempotency_key: str | None = None, job_payload_hash: str | None = None,
    trace_id: str | None = None, labels: dict[str, str] | None = None,
    priority: int = PRIORITY_BATCH, charge_request: bool = False,
    executor_project_key: str | None = None, publish_message: str | None = None,
    base_branch: str | None = None, base_sha: str | None = None,
    executor_paths: list[str] | None = None,
    executor: ExecutorProfileConfig | None = None,
) -> tuple[int, bool]:
    """Enqueue a run -> (run_id, created). created=False: an existing run was returned
    (same idempotency_key, or identical payload still in flight).

    `priority` (0 interactive, 1 batch) is the claim order only: it is not in the request or its hash.
    `job_*`/`trace_id`/`labels` are the /v1/jobs contract (deep_jobs columns): a job-level
    Idempotency-Key is checked against `job_payload_hash` (the CLIENT payload hash, free of the
    broker-picked account) and turns the in-flight payload dedup off for this request."""
    request: dict[str, Any] = {
        "prompt": prompt, "task_id": task_id, "account_id": account_id,
        "session_id": session_id, "wall_timeout_s": wall_timeout_s,
        "idle_timeout_s": idle_timeout_s, "allowed_tools": allowed_tools, "model": model,
        "deadline_s": deadline_s, "attachments": attachments or [],
        "run_mode": run_mode, "accept_paid_continuation_risk": accept_paid_continuation_risk,
        "client_job": client_job,
    }
    try:
        paths = normalize_paths(executor_paths or [])
    except ValueError as exc:
        raise RunRejected(str(exc)) from exc
    if paths and executor_project_key is None:
        raise RunRejected("executor_paths requires profile agent-executor")
    if executor_project_key is not None:   # absent on the ephemeral path: its payload hash is unchanged
        request |= {"profile": "agent-executor", "project_key": executor_project_key}
        if paths:
            request["executor_paths"] = paths
        if publish_message:
            request["publish_message"] = publish_message
        if base_branch is not None:
            request |= {"base_branch": base_branch, "base_sha": base_sha}
    phash = job_payload_hash or payload_hash(project.id, capability, request)
    if idempotency_key:
        hit = await _find_by_idempotency(project.id, idempotency_key)
        if hit is not None:
            if hit[1].payload_hash != phash:
                raise RunConflict("idempotency_key already used with a different payload")
            return hit[0].run_id, False
    keyed_executor = executor_project_key is not None and bool(idempotency_key)
    if job_idempotency_key:
        existing = await replayed_job_id(project.id, job_idempotency_key, phash)
        if existing is not None:
            return existing, False
    elif not keyed_executor:
        async with get_session() as s:
            existing = await _find_duplicate(s, project.id, capability, phash, request,
                                             bool(job_payload_hash))
        if existing is not None:
            return existing, False
    admission = (executor or executor_profile_config()) if executor_project_key is not None else None
    try:
        async with get_session() as s:
            if not job_idempotency_key or admission is not None:
                await _lock_dedup(s, project.id, admission.project_ids if admission else frozenset())
            if keyed_executor:
                hit = (await s.execute(select(AgentRunRow.run_id, DeepJobRow.payload_hash)
                    .join(DeepJobRow, DeepJobRow.id == AgentRunRow.run_id)
                    .where(AgentRunRow.project_id == project.id, AgentRunRow.idempotency_key == idempotency_key)
                )).first()
                if hit:
                    if hit.payload_hash != phash:
                        raise RunConflict("idempotency_key already used with a different payload")
                    return hit.run_id, False
            if not job_idempotency_key:   # two submits can both have missed above: look again
                existing = await _find_duplicate(s, project.id, capability, phash, request,
                                                 bool(job_payload_hash))
                if existing is not None:
                    return existing, False
            if session_id:
                await _check_resume(s, project.id, capability, account_id, session_id)
            if executor_project_key is not None:
                assert admission is not None
                await _reserve_executor(s, executor_project_key, capability, paths, admission,
                                        executor.slots if executor is not None else None)
            # in the insert's own transaction: a refused request must leave no run behind
            if charge_request and project.total_request_cap is not None:
                await admit_keyed_request(s, project.id)
            job = DeepJobRow(project_id=project.id, capability=capability, status="pending",
                             request=request, payload_hash=phash, trace_id=trace_id,
                             labels=labels, idempotency_key=job_idempotency_key,
                             priority=priority)
            s.add(job)
            await s.flush()
            s.add(AgentRunRow(
                run_id=job.id, project_id=project.id, capability=capability,
                task_id=task_id, account_id=account_id, resume_session_id=session_id,
                idempotency_key=idempotency_key, model=model,
                executor_project_key=executor_project_key, executor_paths=paths,
            ))
            run_id = job.id
    except IntegrityError:   # lost the idempotency_key race: the winner's run is the answer
        if job_idempotency_key:
            winner = await replayed_job_id(project.id, job_idempotency_key, phash)
            if winner is None:
                raise
            return winner, False
        hit = await _find_by_idempotency(project.id, idempotency_key) if idempotency_key else None
        if hit is not None:
            if hit[1].payload_hash != phash:
                raise RunConflict("idempotency_key already used with a different payload") from None
            return hit[0].run_id, False
        if executor_project_key is not None:   # ux_agent_runs_claude_executor_project (migration 046)
            raise ExecutorProjectBusy(executor_project_key) from None
        raise
    return run_id, True


async def get_run(run_id: int, project_id: int) -> tuple[AgentRunRow, DeepJobRow] | None:
    """The run, scoped to the caller's project (None when absent or not theirs)."""
    async with get_session() as s:
        row = (await s.execute(
            select(AgentRunRow, DeepJobRow)
            .join(DeepJobRow, DeepJobRow.id == AgentRunRow.run_id)
            .where(AgentRunRow.run_id == run_id, AgentRunRow.project_id == project_id)
        )).first()
    return (row[0], row[1]) if row else None


async def list_events(run_id: int, after_seq: int = 0, limit: int = 500) -> list[AgentRunEventRow]:
    async with get_session() as s:
        return list((await s.execute(
            select(AgentRunEventRow)
            .where(AgentRunEventRow.run_id == run_id, AgentRunEventRow.seq > after_seq)
            .order_by(AgentRunEventRow.seq).limit(limit)
        )).scalars())


def _clip(value: Any) -> Any:
    if isinstance(value, str):
        return value[:MAX_TEXT_CHARS]
    if isinstance(value, dict):
        return {k: _clip(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clip(v) for v in value]
    return value


_MAX_MODEL_OBSERVATIONS = 10
_EVIDENCE_RANK = {"response": 3, "thread_config": 2, "session_init": 1}


def safe_observation_label(value: Any) -> str | None:
    """Only unmasked identifiers may become evidence. Never report a redaction as a model."""
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,199}", value):
        return None
    return value if redact(value) == value else None


def _fold_observation(existing: Any, model: str, kind: str,
                      source: str | None) -> tuple[list[dict[str, str]], bool]:
    """Fold one observation in: (items, truncated). `truncated` is True when an observation was
    dropped or an entry was evicted to make room (the list is then incomplete)."""
    items = [o for o in (existing or []) if isinstance(o, dict)]
    entry = {"model": model, "kind": kind}
    if source is not None:
        entry["source"] = source
    if any(o.get("kind") == kind and o.get("model") == model for o in items):
        return items, False               # one entry per (kind, model)
    if len(items) < _MAX_MODEL_OBSERVATIONS:
        items.append(entry)
        return items, False
    # Full: a stronger kind replaces the weakest entry, so the best evidence is never dropped.
    weakest = min(range(len(items)), key=lambda i: _EVIDENCE_RANK.get(items[i].get("kind"), 0))
    if _EVIDENCE_RANK.get(kind, 0) > _EVIDENCE_RANK.get(items[weakest].get("kind"), 0):
        items[weakest] = entry
    return items, True


def add_model_observation(existing: Any, model: str, kind: str, source: str) -> list[dict[str, str]]:
    """Append {model, kind, source} to the observation list: deduped per (kind, model) and capped
    at 10 (see `_fold_observation` / `observations_truncated` for what the cap drops)."""
    return _fold_observation(existing, model, kind, source)[0]


def served_model_meta(observations: Any, truncated: bool = False) -> dict[str, Any]:
    """result_meta fields for the served model: the strongest evidence wins (response >
    thread_config > session_init, first seen within a kind); nothing observed -> null model with
    kind "unknown". The requested model is never used as a fallback. All observations are kept.
    Top-level `model_served` is strict: set only for response-level evidence; the best weaker
    value lives in `model_observed_best` (shown only inside the poll `evidence`). When the list
    was truncated and more than one distinct `response` model is stored, a dropped observation
    could change the answer, so the top-level value fails closed to null."""
    items = [o for o in (observations or []) if isinstance(o, dict) and o.get("kind") in _EVIDENCE_RANK]
    best = max(items, key=lambda o: _EVIDENCE_RANK[o["kind"]], default=None)
    if best is None:
        return {"model_served": None, "model_observed_best": None, "model_served_kind": "unknown",
                "model_served_source": "none", "model_observations": [],
                "observations_truncated": bool(truncated),
                "observations_complete": not truncated}
    responses = {o["model"] for o in items if o["kind"] == "response"}
    strict = best["kind"] == "response" and not (truncated and len(responses) > 1)
    return {"model_served": best["model"] if strict else None,
            "observations_truncated": bool(truncated), "observations_complete": not truncated,
            "model_observed_best": best["model"], "model_served_kind": best["kind"],
            "model_served_source": best.get("source") or "none", "model_observations": items}


def _start_cache_marks(meta: dict[str, Any], counted: bool) -> dict[str, Any]:
    """The marks describe exactly the counts of the run row. An attempt that starts from an empty row
    starts them anew; counts kept from before the marks existed make them unknown for good."""
    if counted and "cache_observed" in meta:
        return meta
    meta = {k: v for k, v in meta.items() if k != "cache_observed"}
    return {**meta, "cache_observed": {"cache_in_input": None, "cache_write_tokens": None}} if counted else meta


def _fold_cache(seen: dict[str, Any] | None, event: Usage) -> dict[str, Any]:
    """Attempts may move between Claude and Codex, which count the cache differently. Once they
    disagree, or one of them does not say, the sum has no single meaning and stays unknown."""
    now = {"cache_in_input": event.cache_in_input, "cache_write_tokens": event.cache_write_tokens}
    if seen is None:
        return now
    if None in (seen["cache_in_input"], now["cache_in_input"]) or seen["cache_in_input"] != now["cache_in_input"]:
        return {"cache_in_input": None, "cache_write_tokens": None}
    was, written = seen["cache_write_tokens"], now["cache_write_tokens"]
    return {**now, "cache_write_tokens": None if was is None or written is None else was + written}


async def append_event(run_id: int, event: AnyEvent, lease: Lease | None = None,
                       *, only_if_pending: bool = False,
                       only_if_unowned: tuple[str, str] | None = None) -> int:
    """Store the next event of a run (single writer per run) -> its seq. Terminal
    events also close the run: outcome set, queue row moved to done/error. With a `lease`
    the write is FENCED: StaleLease if the session was taken over by a newer holder.
    `only_if_pending` makes the write atomic with "nobody claimed it": the queue row is locked
    (FOR UPDATE SKIP LOCKED, like the claim) and must still be `pending`, else RunConflict.
    The reaper supplies (account_id, attempt key) in `only_if_unowned`. A changed
    attempt or a live owner skips the event and returns 0."""
    now = _now()
    transaction = (reap_attempt_session(run_id, *only_if_unowned)
                   if only_if_unowned is not None else get_session())
    async with transaction as s:
        if s is None:
            return 0
        await check_fence(s, lease)
        if only_if_pending:
            locked = (await s.execute(
                select(DeepJobRow).where(DeepJobRow.id == run_id)
                .with_for_update(skip_locked=True))).scalar_one_or_none()
            if locked is None or locked.status != "pending":
                raise RunConflict(f"agent run {run_id} was claimed or is locked")
        run = await s.get(AgentRunRow, run_id)
        if run is None:
            raise LookupError(f"agent run {run_id} not found")
        if run.outcome is not None:
            raise RunConflict(f"agent run {run_id} already finished ({run.outcome})")
        # The queue row is only read for events that touch it: usage and model.observed fold
        # into result_meta, terminal events close it. The ~99% hot-path events (message.delta,
        # tool calls/results) load nothing, and `request` (client_job, attachments - can be ~80 KB) is
        # loaded only where it is read: model.observed and terminal events.
        # Locked: a client's tool call (client_tools.py) writes the same result_meta at any moment.
        needs_request = event.type == "model.observed" or event.type in TERMINAL_TYPES
        job = (await s.get(DeepJobRow, run_id, with_for_update=True,
                           options=[] if needs_request else [defer(DeepJobRow.request)])
               if needs_request or event.type in ("usage", "run.started") else None)
        client_job = ((job.request or {}).get("client_job")
                      if job is not None and needs_request else None)
        response_format = client_job.get("response_format") if client_job else None
        final_text = (redact_final_text(event.final_text, response_format)
                      if event.type == "run.completed" else "")
        if event.type == "run.completed" and client_job:
            # Gate the text BEFORE redaction (the model's answer) and the body we will actually
            # return AFTER it: masking must never turn a valid answer into an invalid one.
            problem = (output_problem(event.final_text, response_format)
                       or output_problem(final_text, response_format))
            if problem:
                event = RunFailed(error_class="invalid_json", message=problem)
        run.last_seq += 1
        run.last_event_at = now
        payload = event.model_dump(mode="json")
        if event.type == "model.observed" and not client_job:
            for field in ("model", "source"):
                if safe_observation_label(payload[field]) is None:
                    payload[field] = REDACTED
        if event.type == "run.failed":
            # the pool the failure belongs to, frozen now: the run row may move pools later
            # (subscription rotation), so a quota or account-down pause and a Codex 401
            # (auth_health) stay with this pool
            payload["pool_account_id"] = payload.get("pool_account_id") or run.account_id
            payload["pool_capability"] = payload.get("pool_capability") or run.capability
        if event.type == "run.completed":
            # Keep the event stream metadata-only. Full PNG bytes are returned
            # through the job result, whose retention follows the job purge.
            for file in payload.get("files", []):
                file.pop("content_b64", None)
        s.add(AgentRunEventRow(
            run_id=run_id, seq=run.last_seq, ts=now, type=event.type,
            payload=_clip(redact_obj(payload)),
        ))
        if event.type == "usage" and job is not None:
            meta = dict(job.result_meta or {})
            observed = dict(meta.get("usage_observed") or {})
            for key in ("total_tokens", "reasoning_tokens"):
                value = getattr(event, key)
                if value is not None:
                    observed[key] = (observed.get(key) or 0) + value
            if observed:
                meta["usage_observed"] = observed
            if event.cache_in_input is not None or "cache_observed" in meta:
                meta["cache_observed"] = _fold_cache(meta.get("cache_observed"), event)
            if meta:
                job.result_meta = meta
        if event.type == "model.observed" and job is not None and (client_job or event.kind == "response"):
            # Direct runs only need response evidence. Client jobs also expose weaker observations.
            meta = dict(job.result_meta or {})
            if not client_job and REDACTED in (payload["model"], payload["source"]):
                cut = True  # a different answer may be hidden, even if another model looks valid
            else:
                meta["model_observations"], cut = _fold_observation(
                    meta.get("model_observations"), event.model, event.kind, event.source if client_job else None)
            if cut:
                meta["observations_truncated"] = True
            job.result_meta = meta
        if event.type == "run.started" and job is not None and (
                run.usage_source is not None or "cache_observed" in (job.result_meta or {})):
            job.result_meta = _start_cache_marks(dict(job.result_meta or {}), run.usage_source is not None)
        # the FIRST execution start: a gate requeue or a quota wait must not reset queued_ms
        if (event.type == "run.started" and job is not None
                and not (job.result_meta or {}).get("first_started_at")):
            job.result_meta = {**(job.result_meta or {}), "first_started_at": now.isoformat()}
        if event.type == "session.assigned" and run.session_id is None:
            run.session_id = event.session_id
        if event.type in TERMINAL_TYPES:
            run.outcome = OUTCOME_BY_TYPE[event.type]
            # Subscription-first job (services/subscription_primary.py): a failed / timed-out
            # run hands the SAME job back to the API walk instead of ending it.
            if (job is not None and client_job and event.type in ("run.failed", "run.timed_out")
                    and not run.cancel_requested
                    # a disabled project's job ends here: the API walk may not run it either
                    and getattr(event, "error_class", "") != PROJECT_DISABLED
                    and revert_to_api(job, client_job, OUTCOME_BY_TYPE[event.type],
                                      redact(getattr(event, "error_class", "")
                                             + ": " + getattr(event, "message", ""))
                                      if event.type == "run.failed" else event.type, now,
                                      run.account_id)):
                await _notify_dispatcher(s)
                return run.last_seq
            if job is not None:
                first_started_at = (job.result_meta or {}).get("first_started_at")
                history = (job.result_meta or {}).get("client_tool_history") or []
                usage_observed = (job.result_meta or {}).get("usage_observed") or {}
                cache_observed = (job.result_meta or {}).get("cache_observed") or {}
                observations = (job.result_meta or {}).get("model_observations") or []
                truncated = bool((job.result_meta or {}).get("observations_truncated"))
                # every terminal outcome of a subscription job keeps its evidence envelope data
                evidence_meta: dict[str, Any] = {}
                if client_job:
                    evidence_meta = {
                        **served_model_meta(observations, truncated),
                        "account_id": run.account_id, "provider": client_job["provider"],
                        "model": client_job["model"], "billing_type": run.billing_mode,
                        "run_outcome": OUTCOME_BY_TYPE[event.type],
                        "app_server_path": bool(client_job.get("tools") or client_job.get("confirm_video_model"))
                        and run.capability == "agent:codex",
                    }
                    if client_job.get("route"):
                        evidence_meta["route"] = subscription_route(client_job, run.outcome, now)
                job.status = ("done" if event.type == "run.completed"
                              else "cancelled" if event.type == "run.cancelled" else "error")
                job.completed_at = now
                if event.type == "run.completed":
                    job.result_text = final_text
                    # bytes go to deep_job_files in this same transaction (atomic with the result)
                    stored = await store_files(
                        s, run_id, [f.model_dump() for f in event.files],
                        enabled=get_settings().AGENT_FILES_IN_TABLE)
                    job.result_meta = {"files": stored,
                                       "client_tool_history": history,
                                       "usage_observed": usage_observed}
                    if client_job:
                        job.result_meta.update(evidence_meta)
                        job.result_meta.update({
                            "tokens_in": run.usage_input_tokens,
                            "tokens_out": run.usage_output_tokens,
                            "cache_read_tokens": run.usage_cache_read_tokens,
                            **cache_observed,
                            "total_tokens": usage_observed.get("total_tokens"),
                            "reasoning_tokens": usage_observed.get("reasoning_tokens"),
                            "cost_usd": None,
                            "finish_reason": "stop",
                        })
                elif event.type == "run.failed":
                    job.result_meta = {"client_tool_history": history,
                                       "usage_observed": usage_observed}
                    job.result_meta.update(evidence_meta)
                    job.result_meta["error_class"] = event.error_class      # -> error_code
                    job.error_message = redact(f"{event.error_class}: {event.message}")
                else:
                    job.result_meta = {"client_tool_history": history,
                                       "usage_observed": usage_observed}
                    job.result_meta.update(evidence_meta)
                    job.error_message = event.type
                if not client_job and observations and not truncated:
                    # A direct run has a single served-model field, never choose among mixed answers.
                    responses = {safe_observation_label(o.get("model")) for o in observations
                                 if o.get("kind") == "response"}
                    if len(responses) == 1 and None not in responses:
                        job.result_meta.update(model_served=responses.pop(), model_served_kind="response")
                if first_started_at:
                    job.result_meta["first_started_at"] = first_started_at
            if job is not None and client_job and client_job.get("fallback_request"):
                without_fallback_request(job, client_job)
            if isinstance(job.request, dict) and job.request.get("attachments"):
                job.request = {**job.request,
                               "attachments": strip_attachment_data(job.request["attachments"])}
        return run.last_seq


async def end_disabled_run(run_id: int, project_id: int, *, never_started: bool,
                           lease: Lease | None = None, only_if_pending: bool = False) -> bool:
    """End a run of a deactivated project before its CLI starts -> whether this call ended it.
    A run that was never started gets its request-cap unit back."""
    try:
        await append_event(run_id, RunFailed(error_class=PROJECT_DISABLED,
                                             message="the project is disabled"),
                           lease, only_if_pending=only_if_pending)
    except RunConflict:      # claimed or closed meanwhile: the first terminal event wins
        return False
    if never_started:
        await return_request(project_id)
    return True


async def fail_disabled_project_runs() -> int:
    """End the PENDING agent runs of deactivated projects. Run by the LLM dispatcher, whose DB
    role can read `projects.is_active`; the agent workers' restricted role cannot."""
    async with get_session() as s:
        rows = (await s.execute(
            select(DeepJobRow.id, DeepJobRow.project_id, DeepJobRow.retry_count,
                   AgentRunRow.last_seq, AgentRunRow.quota_waits)
            .join(AgentRunRow, AgentRunRow.run_id == DeepJobRow.id)
            .join(ProjectRow, ProjectRow.id == DeepJobRow.project_id)
            .where(DeepJobRow.status == "pending", DeepJobRow.capability.like("agent:%"),
                   AgentRunRow.outcome.is_(None), ProjectRow.is_active.is_(False)))).all()
    ended = 0
    for run_id, project_id, retries, last_seq, quota_waits in rows:
        ended += await end_disabled_run(run_id, project_id, only_if_pending=True,
                                        never_started=not (retries or last_seq or quota_waits))
    return ended


async def cancel_run(run_id: int, project_id: int) -> tuple[AgentRunRow, DeepJobRow] | None:
    """Request cancellation. A queued run is cancelled on the spot; a running one is
    flagged for the worker to stop; a finished one is returned unchanged."""
    hit = await get_run(run_id, project_id)
    if hit is None:
        return None
    run, job = hit
    if run.outcome is None:
        if job.status == "pending":
            await append_event(run_id, RunCancelled())
        else:
            async with get_session() as s:
                row = await s.get(AgentRunRow, run_id)
                if row is not None:
                    row.cancel_requested = True
    return await get_run(run_id, project_id)


async def record_usage(run_id: int, totals: dict[str, int | None], billing_mode: str | None,
                       lease: Lease | None = None) -> None:
    """Keep the CLI-reported usage on the run. Subscription usage lives here, apart from
    API billing (never usage_log); cost_usd stays NULL - no confirmed cost. Fenced like
    append_event."""
    async with get_session() as s:
        await check_fence(s, lease)
        run = await s.get(AgentRunRow, run_id)
        if run is None:
            return
        run.billing_mode = billing_mode
        if any(v is not None for v in totals.values()):
            run.usage_source = "cli_reported"
        for col, key in (("usage_input_tokens", "input_tokens"), ("usage_output_tokens", "output_tokens"),
                         ("usage_cache_read_tokens", "cache_read_tokens"), ("usage_turns", "turns")):
            if totals.get(key) is not None:   # additive: a run may span several attempts
                setattr(run, col, (getattr(run, col) or 0) + totals[key])


async def requeue_run(run_id: int, delay_s: float) -> int:
    """Put a claimed-but-blocked run (session busy) back to pending -> times requeued."""
    async with get_session() as s:
        job = await s.get(DeepJobRow, run_id)
        if job is None:
            return 0
        job.status = "pending"
        job.started_at = None
        job.retry_count += 1
        job.run_after = _now() + timedelta(seconds=delay_s)
        # unlocked read-modify-write, safe by convention: a requeued run has no client tool in
        # flight (it is requeued before it starts), like the model.observed fold above
        job.result_meta = {**(job.result_meta or {}), "pending_reason": "capacity_busy"}
        return job.retry_count


async def park_for_quota(run_id: int, not_before: datetime, reset_reported: bool = False,
                         lease: Lease | None = None, reason: str = "",
                         reset_estimate: str | None = None, account_refused: bool = False) -> int:
    """The CLI hit its usage limit: record `run.waiting_quota`, put the run back to pending
    until `not_before`, and resume THIS run's own session on the retry. Same account, same
    billing route -> number of quota waits so far. Fenced like append_event."""
    now = _now()
    async with get_session() as s:
        await check_fence(s, lease)
        run = await s.get(AgentRunRow, run_id)
        job = await s.get(DeepJobRow, run_id)
        if run is None or job is None or run.outcome is not None:
            raise RunConflict(f"agent run {run_id} is not waiting-capable")
        run.quota_waits += 1
        run.last_seq += 1
        run.last_event_at = now
        s.add(AgentRunEventRow(
            run_id=run_id, seq=run.last_seq, ts=now, type="run.waiting_quota",
            payload=_waiting_payload(not_before, run.quota_waits, reset_reported, reason,
                                     reset_estimate, run.account_id, run.capability,
                                     account_refused)))
        if run.session_id:
            run.resume_session_id = run.session_id
        job.status = "pending"
        job.started_at = None
        job.run_after = not_before
        # unlocked read-modify-write, safe by convention: the worker parking the run is the only
        # writer now - submit_result only fires while that worker waits for a tool, not here
        job.result_meta = {**(job.result_meta or {}), "pending_reason": "waiting_quota"}
        return run.quota_waits


def _waiting_payload(not_before: datetime, attempt: int, reset_reported: bool,
                     reason: str = "", reset_estimate: str | None = None,
                     account_id: str | None = None,
                     capability: str | None = None,
                     account_refused: bool = False) -> dict[str, Any]:
    return RunWaitingQuota(not_before=not_before.replace(tzinfo=UTC).isoformat(),
                           attempt=attempt, reset_reported=reset_reported,
                           reason=reason[:300], reset_estimate=reset_estimate,
                           pool_account_id=account_id,
                           pool_capability=capability,
                           account_refused=account_refused).model_dump(mode="json")


async def stored_workspace_ready(run_id: int) -> WorkspaceReady | None:
    """What an earlier attempt of this run synced; None when it never got that far. Only a run that
    was parked for quota starts a second time after it."""
    async with get_session() as s:
        payload = (await s.execute(
            select(AgentRunEventRow.payload).where(
                AgentRunEventRow.run_id == run_id, AgentRunEventRow.type == "workspace.ready")
            .order_by(AgentRunEventRow.seq.desc()).limit(1))).scalar_one_or_none()
    return None if payload is None else WorkspaceReady.model_validate(payload)


async def get_attestation(run_id: int) -> dict[str, Any] | None:
    """The latest `billing.attested` payload of a run (what the broker checked), or None when
    the run never got past the billing guard."""
    async with get_session() as s:
        row = (await s.execute(
            select(AgentRunEventRow).where(AgentRunEventRow.run_id == run_id,
                                           AgentRunEventRow.type == "billing.attested")
            .order_by(AgentRunEventRow.seq.desc()).limit(1))).scalar_one_or_none()
    return dict(row.payload) if row else None
