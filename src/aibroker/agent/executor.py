"""Drive one claimed agent run to exactly one terminal event.

Order: session lock (resume only) -> workspace -> run.started -> (agent-executor: repo sync,
workspace.ready) -> adapter stream with
wall/idle timeouts and a polled cancel flag -> terminal event -> workspace removed
(agent-executor: kept).
A failed run is NEVER retried or moved to another account/billing route; a quota
error from the adapter stays `quota_exhausted`.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import logging
import os
import time
from collections.abc import Coroutine, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from aibroker import stepan_public
from aibroker.agent import events as ev
from aibroker.agent import executor_test_env
from aibroker.agent.accounts import ADOPTED_CLI, QUOTA_RESET_MARGIN_S, reported_pause
from aibroker.agent.adapter import AgentCLI, AgentRunSpec
from aibroker.agent.attachments import kept_attachments, write_attachments
from aibroker.agent.billing import check_billing_mode
from aibroker.agent.client_tools import clear_pending_call
from aibroker.agent.codex_cli import CODEX_REFRESH_DUE_AFTER_S, CodexCLI, refresh_due
from aibroker.agent.codex_refresh_proof import PROOF as REFRESH_PROOF
from aibroker.agent.codex_refresh_proof import RefreshProof
from aibroker.agent.constants import DEFAULT_DEADLINE_S, OPENCODE_CAPABILITY, project_allowed
from aibroker.agent.executor_disk import watch_workspace, workspace_problem
from aibroker.agent.executor_merge import GUIDANCE
from aibroker.agent.executor_profile import (
    executor_profile_config,
    profile_tools,
    reserved_run_problem,
    uses_agent_git,
)
from aibroker.agent.executor_publish import PublishedBranch
from aibroker.agent.executor_repo import mark_unsaved, note_workspace_run, set_unsaved_aside
from aibroker.agent.images import collect_out_images
from aibroker.agent.lock import Lease, StaleLease, check_fence, run_ownership, session_lock
from aibroker.agent.login_status import current_model_proof
from aibroker.agent.office_update import OfficeMessages
from aibroker.agent.policy import policy_violation, worker_model_allowed
from aibroker.agent.project_access import refresh_access
from aibroker.agent.quota_wait import (
    Backoff,
    PoolLimit,
    Refusal,
    account_check,
    estimate_text,
    note_answer,
    pool_limit,
    postpone_waiting,
    proves_quota,
    refuses_account,
    wake_if_lifted,
)
from aibroker.agent.registry import make_adapter
from aibroker.agent.run_scopes import run_has_queue_scopes
from aibroker.agent.run_workspace import (
    RunWorkspace,
    close_run_workspace,
    free_slot,
    note_finished_run,
    open_run_workspace,
    prepare_run_workspace,
    publish_run_workspace,
    runs_of,
    workspace_merge_guidance,
)
from aibroker.agent.runs import (
    RunConflict,
    append_event,
    end_disabled_run,
    park_for_quota,
    record_usage,
    requeue_run,
    stored_workspace_ready,
)
from aibroker.agent.workspace import collect_files
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AgentLoginStatusRow, AgentRunRow, DeepJobRow, ProjectRow
from aibroker.providers.subscriptions import (
    NIGHTLY_QUEUE,
    PROVIDERS,
    QUEUE_SCOPES,
    VIDEO_MODEL,
    VIDEO_QUEUE,
    subscription_tools_accepted,
)
from aibroker.services.job_meta import log_tag
from aibroker.services.project_gate import is_disabled, project_enabled

log = logging.getLogger(__name__)

_STOP_REQUESTS: dict[int, asyncio.Event] = {}


def stop_executor_run(run_id: int) -> bool:
    """Ask an executor to checkpoint, including one still preparing its workspace."""
    _STOP_REQUESTS.setdefault(run_id, asyncio.Event()).set()
    return True



@dataclass(frozen=True)
class ExecConfig:
    workspace_root: str
    cancel_poll_s: float = 1.0
    cancel_grace_s: float = 15.0
    file_max_bytes: int = 256 * 1024
    files_total_bytes: int = 1024 * 1024
    files_max_count: int = 20
    files_ttl_s: int = 3600
    image_max_bytes: int = 8 * 1024 * 1024
    image_max_count: int = 4
    image_total_bytes: int = 24 * 1024 * 1024
    session_busy_delay_s: float = 5.0
    session_busy_max: int = 60       # compatibility only; deadline_s now bounds retries
    lease_ttl_s: float = 120.0         # > 3 x heartbeat: a crashed worker's lease expires
    lease_heartbeat_s: float = 30.0
    paid_continuation_verified_off: bool = False
    codex_paid_continuation_verified_off: bool = False
    codex_auth_wait_s: float = 90.0          # max wait for it before the run is requeued
    codex_auth_poll_s: float = 1.0           # how often a waiting run retries the lease
    codex_refresh_due_after_s: float = CODEX_REFRESH_DUE_AFTER_S
    codex_refresh_proof_s: float = 1800.0     # see agent/codex_refresh_proof.py
    codex_refresh_proof_max_age_s: float = 6.5 * 24 * 3600
    refresh_proof: RefreshProof = field(default_factory=lambda: REFRESH_PROOF)
    quota_backoff_base_s: float = 60.0
    quota_backoff_cap_s: float = 1800.0   # exponential backoff cap when no confirmed reset is given
    env: Mapping[str, str] | None = None   # worker env the billing guard inspects (default os.environ)


def exec_config_from_settings() -> ExecConfig:
    s = get_settings()
    return ExecConfig(
        codex_refresh_proof_s=s.AGENT_CODEX_REFRESH_PROOF_S,
        codex_refresh_proof_max_age_s=s.AGENT_CODEX_REFRESH_PROOF_MAX_AGE_S,
        workspace_root=s.AGENT_WORKSPACE_ROOT, cancel_poll_s=s.AGENT_CANCEL_POLL_S,
        cancel_grace_s=s.AGENT_CANCEL_GRACE_S, file_max_bytes=s.AGENT_FILE_MAX_BYTES,
        files_total_bytes=s.AGENT_FILES_TOTAL_BYTES, files_max_count=s.AGENT_FILES_MAX_COUNT,
        files_ttl_s=s.AGENT_FILES_TTL_S, image_max_bytes=s.AGENT_IMAGE_MAX_BYTES,
        image_max_count=s.AGENT_IMAGES_MAX_COUNT, image_total_bytes=s.AGENT_IMAGES_TOTAL_BYTES,
        lease_ttl_s=s.AGENT_SESSION_LEASE_TTL_S,
        lease_heartbeat_s=s.AGENT_SESSION_LEASE_HEARTBEAT_S,
        paid_continuation_verified_off=s.AGENT_PAID_CONTINUATION_VERIFIED_OFF,
        codex_paid_continuation_verified_off=s.AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF,
    )


async def _finish(run_id: int, terminal: ev.AnyEvent, totals: dict[str, int | None],
                  billing_mode: str | None = None, lease: Lease | None = None) -> str:
    await record_usage(run_id, totals, billing_mode, lease)
    with contextlib.suppress(RunConflict):   # closed under us: the first terminal event wins
        await append_event(run_id, terminal, lease)
    return ev.OUTCOME_BY_TYPE[terminal.type]


async def _cancel_flag(run_id: int) -> bool:
    async with get_session() as s:
        run = await s.get(AgentRunRow, run_id)
        return bool(run and run.cancel_requested)


async def _stop_adapter(adapter: AgentCLI, grace_s: float) -> None:
    """adapter.cancel() owns SIGTERM -> SIGKILL; we only bound how long we wait for it."""
    with contextlib.suppress(Exception):
        await asyncio.wait_for(adapter.cancel(), timeout=grace_s)


def _access_problem(run: AgentRunRow) -> tuple[str, str] | None:
    """(error_class, message) when the project may no longer run this agent run, else None."""
    if not project_allowed(run.project_id):
        return ("project_not_allowed",
                "project is not allowed agent runs (dashboard or AGENT_ALLOWED_PROJECT_IDS)")
    violation = policy_violation(run.project_id, run.model, run.account_id, run.capability)
    if violation:
        return violation, "outside the project's agent policy (dashboard or AGENT_PROJECT_POLICY)"
    return None


async def _worker_model_problem(run: AgentRunRow, req: dict[str, Any]) -> tuple[str, str] | None:
    """Recheck the same exact account proof before a queued discovery handoff can start."""
    client = req.get("client_job") or {}
    provider = client.get("provider")
    model = f"{provider}/{run.model}"
    reason = ("discovered_model_unverified", "the worker no longer has current proof for this model")
    if (not isinstance(provider, str) or PROVIDERS.get(provider) != run.capability
            or not run.model or client.get("model") != model
            or client.get("subscription_first") is not True or client.get("no_shell") is not True
            or client.get("tools") or req.get("allowed_tools") or req.get("attachments")
            or run.resume_session_id or not project_allowed(run.project_id)
            or not worker_model_allowed(run.project_id, model, run.account_id)):
        return reason
    try:
        async with get_session() as db:
            login = await db.get(AgentLoginStatusRow, (provider, run.account_id))
    except Exception:  # noqa: BLE001 - an unconfirmed proof cannot authorize inference
        log.warning("worker model proof unavailable for run %d", run.run_id)
        return reason
    return None if login is not None and current_model_proof(login, _now()) == model else reason


async def _scope_problem(run: AgentRunRow, project: ProjectRow, queue: str, error: str,
                         revoked: str) -> tuple[str, str] | None:
    """Only a clear yes lets the run start."""
    answer = await run_has_queue_scopes(run.run_id, project, queue)
    if answer is True:
        return None
    return error, revoked if answer is False else "scope check unavailable"


async def _request_access_problem(run: AgentRunRow, req: dict[str, Any]) -> tuple[str, str] | None:
    client = req.get("client_job") or {}
    if "stepan_public" in client:
        if (not stepan_public.valid_handoff(run.capability, req) or run.model != stepan_public.MODEL
                or run.account_id != "owner" or run.resume_session_id or run.executor_project_key):
            return "stepan_not_allowed", "invalid public text handoff"
        return _access_problem(run)
    if (client.get("route") or {}).get("queue") == NIGHTLY_QUEUE:
        from aibroker.services.subscription_chain import nightly_route_open

        model = client.get("model")
        provider = client.get("provider")
        if (client.get("capability") != "chat:smart" or client.get("workflow") != "office.nightly"
                or (client.get("fallback_request") or {}).get("queue") != NIGHTLY_QUEUE
                or client.get("subscription_first") is not True or client.get("no_shell") is not True
                or req.get("run_mode") != "autonomous" or req.get("accept_paid_continuation_risk") is not False
                or client.get("tools") or req.get("allowed_tools") or req.get("attachments") or run.resume_session_id
                or model != f"{provider}/{run.model}" or PROVIDERS.get(provider) != run.capability
                or req.get("model") != run.model or req.get("account_id") != run.account_id or run.account_id != "owner"):
            return "nightly_not_allowed", "invalid nightly handoff"
        async with get_session() as db:
            project = await db.get(ProjectRow, run.project_id)
        if not project or not nightly_route_open(project, model):
            return "nightly_not_allowed", "nightly access revoked"
        return await _scope_problem(run, project, NIGHTLY_QUEUE, "nightly_not_allowed",
                                    "nightly access revoked")
    if client.get("confirm_video_model") or (client.get("route") or {}).get("queue") == VIDEO_QUEUE:
        if (client.get("confirm_video_model") is not True or client.get("provider") != "codex-sub"
                or client.get("model") != VIDEO_MODEL or client.get("capability") != "vision"
                or (client.get("route") or {}).get("queue") != VIDEO_QUEUE
                or (client.get("fallback_request") or {}).get("queue") != VIDEO_QUEUE
                or client.get("subscription_first") is not True or client.get("no_shell") is not True
                or client.get("tools") or req.get("allowed_tools") or not req.get("attachments")
                or run.resume_session_id or not project_allowed(run.project_id)):
            return "video_not_allowed", "invalid video handoff"
        async with get_session() as db:
            project = await db.get(ProjectRow, run.project_id)
        if not project:
            return "video_not_allowed", "video scopes revoked"
        if problem := await _scope_problem(run, project, VIDEO_QUEUE, "video_not_allowed",
                                           "video scopes revoked"):
            return problem
        denial = policy_violation(run.project_id, run.model, run.account_id, run.capability,
                                  queue=VIDEO_QUEUE)
        return (denial, "video policy refused") if denial else None
    if (req.get("client_job") or {}).get("worker_verified_model") is True:
        return await _worker_model_problem(run, req)
    return _access_problem(run)


async def _end_disabled(run: AgentRunRow, job: DeepJobRow, lease: Lease | None = None) -> str:
    """The project was deactivated: end the claimed run before its CLI starts."""
    await end_disabled_run(run.run_id, run.project_id, lease=lease,
                           never_started=not (run.last_seq or run.quota_waits or job.retry_count))
    return "failed"


async def execute_run(run_id: int, cfg: ExecConfig) -> str | None:
    """Run one claimed run -> its outcome, or None when it was put back in the queue
    (resume session busy)."""
    async with get_session() as s:
        run = await s.get(AgentRunRow, run_id)
        job = await s.get(DeepJobRow, run_id)
    if run is None or job is None:
        return None
    if run.outcome is not None:
        return run.outcome
    if not await project_enabled(run.project_id):
        return await _end_disabled(run, job)
    if run.capability == "agent:codex" and not get_settings().AGENT_SUBSCRIPTION_CODEX_ENABLED:
        return await _finish(run_id, ev.RunFailed(
            error_class="route_disabled", message="codex subscription route is not enabled"), {})
    if run.capability == OPENCODE_CAPABILITY and not get_settings().AGENT_OPENCODE_RUNS_ENABLED:
        return await _finish(run_id, ev.RunFailed(
            error_class="route_disabled", message="OpenCode runs are not enabled"), {})
    if run.capability == "agent:claude" and (
            reserved := reserved_run_problem(run.account_id, run.executor_project_key)):
        return await _finish(run_id, ev.RunFailed(
            error_class="account_unavailable", message=reserved), {})
    req = dict(job.request)
    if run.capability == OPENCODE_CAPABILITY and run.executor_project_key is not None:
        from aibroker.agent.executor_profile import (
            OPENCODE_EXECUTOR_ACCOUNT,
            OPENCODE_EXECUTOR_MODEL,
        )
        if not get_settings().AGENT_OPENCODE_BALANCE_OFF_CONFIRMED.strip():
            return await _finish(run_id, ev.RunFailed(error_class="route_disabled",
                message="AGENT_OPENCODE_BALANCE_OFF_CONFIRMED is not set"), {})
        if (run.model != OPENCODE_EXECUTOR_MODEL or run.account_id != OPENCODE_EXECUTOR_ACCOUNT
                or req.get("accept_paid_continuation_risk") is not False):
            return await _finish(run_id, ev.RunFailed(error_class="route_disabled",
                message="OpenCode developer requires exact Go model and account, with no paid continuation"), {})
    client_tools = (req.get("client_job") or {}).get("tools") or []
    provider = next((p for p, cap in PROVIDERS.items() if cap == run.capability), "")
    if client_tools and (not run.model or not subscription_tools_accepted(
            f"{provider}/{run.model}", run.project_id)):
        return await _finish(run_id, ev.RunFailed(
            error_class="route_disabled", message="client tools are not verified"), {})
    totals: dict[str, int | None] = {}
    problem = await _request_access_problem(run, req)    # access removed while queued
    if problem is not None:
        # The dashboard snapshot can be REFRESH_S old (a box ticked a moment ago): confirm against
        # the database before a terminal failure.
        try:
            await refresh_access()
        except Exception:  # noqa: BLE001 - decide on the snapshot we have
            log.exception("agent access refresh failed before refusing run %s", run_id)
        problem = await _request_access_problem(run, req)
    if problem is not None:
        return await _finish(run_id, ev.RunFailed(error_class=problem[0], message=problem[1]), totals)
    if _now() >= job.created_at + timedelta(seconds=float(req.get("deadline_s", DEFAULT_DEADLINE_S))):
        return await _finish(run_id, ev.RunTimedOut(limit="deadline"), totals)
    if run.cancel_requested:
        return await _finish(run_id, ev.RunCancelled(), totals)
    log.info("agent run %d starting: project=%s %s%s", run_id, run.project_id, run.capability,
             log_tag(job.trace_id, job.labels))
    adapter = make_adapter(run.capability)
    if adapter is None:
        return await _finish(run_id, ev.RunFailed(
            error_class="adapter_unavailable", message=f"no adapter for {run.capability}"), totals)
    # No global lease: Codex runs execute in parallel. Generated images are exported from the
    # run's own thread directory (generated_images/<thread UUID>) against a per-run baseline, so
    # concurrent runs cannot take each other's PNGs. Only a resumed session is exclusive.
    async with run_ownership(run.account_id, run_id, job.started_at, ttl_s=cfg.lease_ttl_s,
                             heartbeat_s=cfg.lease_heartbeat_s) as owner:
        if owner is None:
            log.warning("agent run %d is already being executed", run_id)
            return None
        paused = await _known_account_pause(run, job, cfg, owner)
        if paused is not None:
            return paused
        async with account_check(run.account_id, run.capability, run_id, _backoff(cfg)) as limit:
            if limit is not None:
                return await _wait_for_check(run, job, limit, cfg, owner)
            return await _while_owned(owner, _execute_with_session(run, job, adapter, cfg))


async def _while_owned(owner: Lease, work: Coroutine[Any, Any, str | None]) -> str | None:
    """Run `work` as long as the ownership lease can be assumed ours; otherwise cancel it (which
    stops the CLI) and write nothing."""
    task = asyncio.ensure_future(work)
    lost = asyncio.ensure_future(owner.lost.wait())
    try:
        await asyncio.wait({task, lost}, return_when=asyncio.FIRST_COMPLETED)
        if not task.done():
            log.error("run %d lost its ownership lease; stopping without further writes",
                      owner.run_id)
            return None
        return task.result()
    finally:
        lost.cancel()
        if not task.done():
            task.cancel()
            with contextlib.suppress(BaseException):
                await task


async def _execute_with_session(run: AgentRunRow, job: DeepJobRow, adapter: AgentCLI,
                                cfg: ExecConfig) -> str | None:
    resume = run.resume_session_id
    if not resume:
        return await _held_drive(run, job, adapter, cfg, None)
    async with session_lock(run.account_id, resume, run.run_id, ttl_s=cfg.lease_ttl_s,
                            heartbeat_s=cfg.lease_heartbeat_s) as lease:
        if lease is None:
            await requeue_run(run.run_id, cfg.session_busy_delay_s)
            return None
        return await _held_drive(run, job, adapter, cfg, lease)


_AUTH_LEASE_LOST = ev.RunFailed(error_class="codex_auth_busy",
                                message="the Codex auth-refresh start-up lease was lost")


class _AuthRefreshBusy(Exception):
    """The Codex auth-refresh start-up lease stayed taken; the run is requeued."""


class _AuthWaitCancelled(Exception):
    """The run was cancelled while it waited for the auth-refresh start-up lease."""


@dataclass
class _AuthGate:
    """The held refresh lease with its exit stack: `lease.lost` says it can no longer be assumed ours.
    `last_refresh` is the login's timestamp when the gate was taken (for the refresh proof)."""
    stack: contextlib.AsyncExitStack
    lease: Lease
    last_refresh: datetime | None = None

    async def close(self) -> None:
        await self.stack.aclose()


async def _codex_auth_gate(adapter: AgentCLI, cfg: ExecConfig, run_id: int) -> _AuthGate | None:
    """Codex refreshes the shared CODEX_HOME/auth.json token while starting up, and refresh tokens
    rotate - two simultaneous refreshes can invalidate the login. When the file's `last_refresh`
    says one may be due (or cannot be read), hold ONE lease until the first event proving a completed
    model call, or until the run ended and its CLI was stopped; otherwise take nothing and runs stay
    fully parallel."""
    if not isinstance(adapter, CodexCLI):
        return None
    last = adapter.last_refresh()                 # read once per decision
    if not refresh_due(last, after_s=cfg.codex_refresh_due_after_s):
        return None
    if cfg.refresh_proof.covers(last, cfg.codex_refresh_proof_s,
                                max_age_s=cfg.codex_refresh_proof_max_age_s):
        return None      # a gated run just proved the login works at this very timestamp
    deadline = time.monotonic() + cfg.codex_auth_wait_s
    while True:
        stack = contextlib.AsyncExitStack()
        lease = await stack.enter_async_context(session_lock(
            "__codex_auth__", "refresh", run_id, ttl_s=cfg.lease_ttl_s, heartbeat_s=cfg.lease_heartbeat_s))
        if lease is not None:
            return _AuthGate(stack, lease, last)
        await stack.aclose()
        if await _cancel_flag(run_id):       # ends `cancelled` at once, never as codex_auth_busy
            raise _AuthWaitCancelled
        if time.monotonic() >= deadline:
            raise _AuthRefreshBusy
        await asyncio.sleep(cfg.codex_auth_poll_s)


async def _held_drive(run: AgentRunRow, job: DeepJobRow, adapter: AgentCLI, cfg: ExecConfig,
                      lease: Lease | None) -> str | None:
    """_drive, but a run whose lease was taken over (StaleLease on a fenced write) simply
    stops: the newer holder owns the session and this zombie writes nothing more."""
    try:
        return await _drive(run, job, adapter, cfg, lease)
    except StaleLease:
        log.error("run %d lost its session lease; stopping without further writes", run.run_id)
        return None
    except _AuthWaitCancelled:
        # Nothing was written yet (the gate is taken before run.started): the cancel is terminal.
        return await _finish(run.run_id, ev.RunCancelled(), {}, lease=lease)
    except _AuthRefreshBusy:
        # The overall deadline, checked before each claim, bounds this wait.
        if await _cancel_flag(run.run_id):    # a cancel that raced the last poll still wins
            return await _finish(run.run_id, ev.RunCancelled(), {}, lease=lease)
        await requeue_run(run.run_id, cfg.session_busy_delay_s)
        return None


async def _check_model(adapter: AgentCLI, model: str | None) -> ev.RunFailed | None:
    """An explicit model id is passed through EXACTLY or the run fails - never swapped
    for another/latest. The project's model allowlist (policy_violation) is MANDATORY and has
    already been enforced; this CLI-catalog check is additional, when the catalog is readable.
    `latest` is honoured only because the caller wrote it AND the policy lists it."""
    if not model or model == "latest":
        return None
    try:
        catalog = await adapter.list_models()
    except Exception:  # noqa: BLE001 - catalog unreadable: the (already enforced) allowlist decides
        return None
    if catalog is not None and model not in {m.id for m in catalog}:
        return ev.RunFailed(error_class="model_unavailable",
                            message=f"model {model!r} is not in the CLI catalog")
    return None


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _backoff(cfg: ExecConfig) -> Backoff:
    return Backoff(cfg.quota_backoff_base_s, cfg.quota_backoff_cap_s)


async def _wait_for_quota(run: AgentRunRow, job: DeepJobRow, failed: ev.RunFailed,
                          totals: dict[str, int | None], mode: str | None, cfg: ExecConfig,
                          lease: Lease | None = None, limit: PoolLimit | None = None) -> str:
    """Quota exhausted = WAIT: requeue until the reported reset time (+QUOTA_RESET_MARGIN_S), else
    exponential backoff capped at quota_backoff_cap_s, counted per account when the CLI refused the
    whole account with an estimated reset (agent/quota_wait.py). `limit`: this run's CLI was not
    started, it waits for another run's check. Same account, same subscription
    route - never API/OpenRouter, never another account. Past the run's overall
    deadline it ends `run.failed` (quota_exhausted) carrying the CLI's wording and reset time -
    still no fallback, no retry on another account."""
    now = _now()
    refused = limit is None and refuses_account(failed)
    if refused:
        limit = await pool_limit(run.account_id, run.capability, _backoff(cfg), Refusal(
            now, failed.reset_estimate, failed.message))
        assert limit is not None
        await postpone_waiting(run.account_id, run.capability, limit.next_check)
    if getattr(run, "capability", None) == OPENCODE_CAPABILITY and run.executor_project_key is not None:
        # Office should release this dedicated developer slot immediately, not park it.
        return await _finish(run.run_id, failed, totals, mode, lease)
    if ((job.request or {}).get("client_job") or {}).get("subscription_first"):
        # Subscription-first job: never wait for the quota - fail now so the job goes back to
        # the project's API walk (services/subscription_primary.py).
        return await _finish(run.run_id, ev.RunFailed(
            error_class="quota_exhausted", reset_at=failed.reset_at,
            reset_estimate=failed.reset_estimate, account_refused=refused,
            message=f"{failed.message} (subscription-first: back to the API walk)"),
            totals, mode, lease)
    reset = None
    if failed.reset_at:
        with contextlib.suppress(ValueError):
            reset = datetime.fromisoformat(failed.reset_at).astimezone(UTC).replace(tzinfo=None)
    delay = max(0.0, (reset - now).total_seconds()) + QUOTA_RESET_MARGIN_S if reset else min(
        cfg.quota_backoff_base_s * 2 ** run.quota_waits, cfg.quota_backoff_cap_s)
    not_before = limit.next_check if limit else now + timedelta(seconds=delay)
    deadline = job.created_at + timedelta(seconds=float(job.request.get("deadline_s", DEFAULT_DEADLINE_S)))
    if not_before >= deadline:
        when = f"reset {failed.reset_at}" if reset else f"next retry {not_before.isoformat()}Z"
        if failed.reset_estimate and not reset:
            when = f"{estimate_text(failed.reset_estimate)}; {when}"
        return await _finish(run.run_id, ev.RunFailed(
            error_class="quota_exhausted", reset_at=failed.reset_at,
            reset_estimate=failed.reset_estimate, account_refused=refused,
            message=f"{failed.message} ({when} is past the job deadline)"), totals, mode, lease)
    await record_usage(run.run_id, totals, mode, lease)
    await park_for_quota(run.run_id, not_before if refused or limit is None else limit.park_until(deadline),
                         reset_reported=reset is not None, lease=lease,
                         reason=failed.message[:300], reset_estimate=failed.reset_estimate,
                         account_refused=refused)
    if limit is not None and not refused:
        await wake_if_lifted(run.account_id, run.capability, _backoff(cfg))
    return "waiting_quota"


async def _wait_for_check(run: AgentRunRow, job: DeepJobRow, limit: PoolLimit, cfg: ExecConfig,
                          lease: Lease | None) -> str:
    """The account is out of quota and another run checks when it is back."""
    return await _wait_for_quota(run, job, ev.RunFailed(
        error_class="quota_exhausted", reset_estimate=limit.estimate,
        message=f"account {run.account_id} is out of quota{ADOPTED_CLI}{limit.wording[:200]})"),
        {}, run.billing_mode, cfg, lease, limit)


async def _known_account_pause(run: AgentRunRow, job: DeepJobRow, cfg: ExecConfig,
                               lease: Lease | None = None) -> str | None:
    """The account already reported when its usage limit resets (another run got the CLI's
    wording): wait for that reset - or end/hand back the run - WITHOUT starting the CLI, so a
    queue of runs does not burn one limit error each (prod 2026-12-18: 44 SIM runs retried every
    30 min). None = no known pause, start normally."""
    try:
        pause = await reported_pause(run.account_id, run.capability)
    except Exception:  # noqa: BLE001 - unreadable: the CLI itself will report the limit
        log.exception("agent run %d: account pause lookup failed", run.run_id)
        return None
    if pause is None:
        return None
    reset, wording = pause
    reset_iso = reset.replace(tzinfo=UTC).isoformat()
    message = f"account {run.account_id} usage limit until {reset_iso}"
    if ADOPTED_CLI in wording:      # adopted from a run that adopted it: keep only the CLI's text
        wording = wording.split(ADOPTED_CLI, 1)[1].removesuffix(")")
    if wording:
        message += f"{ADOPTED_CLI}{wording})"   # the CLI's own wording, for diagnostics
    return await _wait_for_quota(run, job, ev.RunFailed(
        error_class="quota_exhausted", reset_at=reset_iso, message=message),
        {}, run.billing_mode, cfg, lease)


async def _drive(run: AgentRunRow, job: DeepJobRow, adapter: AgentCLI,
                 cfg: ExecConfig, lease: Lease | None = None) -> str | None:
    run_id = run.run_id
    req = dict(job.request)
    totals: dict[str, int | None] = {}
    # Before ANY event or workspace: a requeue (_AuthRefreshBusy) then leaves nothing behind.
    gate = None
    try:
        gate = await _codex_auth_gate(adapter, cfg, run_id)
        if gate is not None and await _cancel_flag(run_id):   # cancelled while it waited for the gate
            return await _finish(run_id, ev.RunCancelled(), totals, lease=lease)
        return await _drive_held_gate(run, job, adapter, cfg, lease, req, totals, gate)
    finally:
        if gate is not None:
            await gate.close()
        _STOP_REQUESTS.pop(run_id, None)


async def _drive_held_gate(run: AgentRunRow, job: DeepJobRow, adapter: AgentCLI, cfg: ExecConfig,
                           lease: Lease | None, req: dict[str, Any], totals: dict[str, int | None],
                           gate: _AuthGate | None) -> str | None:
    run_id = run.run_id
    slot = 1 if run.executor_project_key is None else await free_slot(
        run.capability, run.executor_project_key, run_id)
    ws = open_run_workspace(cfg.workspace_root, run_id, run.executor_project_key, slot=slot)
    workspace = ws.path
    published = None
    if not ws.ephemeral:
        _STOP_REQUESTS.setdefault(run_id, asyncio.Event())
    try:
        async with get_session() as s:
            await check_fence(s, lease)          # a stale holder writes nothing, not even this
            row = await s.get(AgentRunRow, run_id)
            if row is not None:
                row.workspace = workspace
        await append_event(run_id, ev.RunStarted(
            capability=run.capability, account_id=run.account_id,
            resumed_session_id=run.resume_session_id), lease)
        if run.resume_session_id and not adapter.supports_resume:
            return await _finish(run_id, ev.RunFailed(error_class="resume_unsupported"), totals,
                                 "unverified", lease)
        kept = None if ws.ephemeral else await stored_workspace_ready(run_id)
        prepared = await prepare_run_workspace(ws, project_id=job.project_id,
                                               capability=run.capability, kept=kept, request=req)
        if isinstance(prepared, ev.RunFailed):
            return await _finish(run_id, prepared, totals, "unverified", lease)
        if prepared is not None and kept is None:
            await append_event(run_id, prepared, lease)
        verified_off = (cfg.codex_paid_continuation_verified_off
                        if run.capability == "agent:codex"
                        # its billing_mode() checks that itself, before every run
                        else run.capability == OPENCODE_CAPABILITY or cfg.paid_continuation_verified_off)
        mode, refusal = await check_billing_mode(
            run.capability, adapter, os.environ if cfg.env is None else cfg.env,
            run_mode=str(req.get("run_mode", "autonomous")),
            risk_ack=bool(req.get("accept_paid_continuation_risk", False)),
            verified_off=verified_off)
        auth = adapter.attestation() if refusal is None else None
        if refusal is None and auth is None:
            refusal = ev.RunFailed(error_class="billing_mode_refused",
                                   message="no auth attestation from the CLI probe")
        if refusal is not None and refusal.error_class == "quota_exhausted":
            return await _wait_for_quota(run, job, refusal, totals, mode, cfg, lease)
        if refusal is not None:   # fail closed, before the CLI is ever started
            return await _finish(run_id, refusal, totals, mode, lease)
        async with get_session() as s:
            project = await s.get(ProjectRow, run.project_id)
        # again: the auth-gate wait may have outlived the check in execute_run
        if is_disabled(project):
            return await _end_disabled(run, job, lease)
        client = req.get("client_job") or {}
        if (("stepan_public" in client or client.get("worker_verified_model") is True
             or (client.get("route") or {}).get("queue") in QUEUE_SCOPES)
                and (problem := await _request_access_problem(run, req))):
            return await _finish(run_id, ev.RunFailed(error_class=problem[0], message=problem[1]),
                                 totals, mode, lease)
        await append_event(run_id, ev.BillingAttested(
            auth_method=auth.auth_method, api_provider=auth.api_provider,
            paid_continuation_verified_off=verified_off,
            fallback="none",       # this path never falls back to API billing; recorded per run
            account_id=run.account_id,
            project_daily_cap_usd=(None if project.daily_cost_cap_usd is None
                                   else float(project.daily_cost_cap_usd))), lease)
        bad_model = await _check_model(adapter, run.model)
        if bad_model is not None:
            return await _finish(run_id, bad_model, totals, mode, lease)
        attachments = list(req.get("attachments") or [])
        try:
            attached = (write_attachments(workspace, attachments) if kept is None
                        else kept_attachments(workspace, attachments))
        except ValueError as exc:
            return await _finish(run_id, ev.RunFailed(error_class="attachment_invalid",
                                                      message=str(exc)[:500]), totals, mode, lease)
        prompt = req["prompt"] + await workspace_merge_guidance(ws)
        if not ws.ephemeral and not client.get("no_shell") and run.capability != OPENCODE_CAPABILITY:
            prompt += executor_test_env.guidance(await executor_test_env.prepare(
                Path(workspace), str(ws.project_key), alone=lambda: runs_of(str(ws.project_key)) == 1),
                no_shell=run.capability == "agent:claude")
        spec = AgentRunSpec(
            run_id=run_id, capability=run.capability,
            prompt=prompt,
            workspace=workspace, account_id=run.account_id, session_id=run.resume_session_id,
            allowed_tools=(list(req.get("allowed_tools") or []) if ws.ephemeral
                           else profile_tools(run.capability)), model=run.model,
            effort=req.get("effort"),
            attachments=attached,
            client_tools=list(client.get("tools") or []),
            tool_choice=client.get("tool_choice"),
            fence_leases=(lease,) if lease is not None else (),
            no_shell=bool(client.get("no_shell")),
            stepan_public=client.get("stepan_public") is True,
            confirm_video_model=client.get("confirm_video_model") is True,
            sniffer_direct_tools=client.get("sniffer_direct_tools") is True,
            executor_project=not ws.ephemeral)
        if isinstance(adapter, CodexCLI) and not spec.stepan_public:
            adapter.snapshot_artifacts()
        # 1 s of slack: file mtimes come from the kernel's coarse clock and can lag time.time()
        started_at = time.time() - 1.0
        if gate is not None and gate.lease.lost.is_set():
            # run.started is already written, so a requeue would repeat it: end the run instead.
            return await _finish(run_id, _AUTH_LEASE_LOST, totals, mode, lease)
        idle_s = float(req.get("wall_timeout_s", 1800) if not ws.ephemeral or spec.client_tools else
                       req.get("idle_timeout_s", 300))
        deadline = time.monotonic() + float(req.get("wall_timeout_s", 1800))
        note_finished_run(ws)
        terminal, changed = await _stream(
            run_id, adapter, spec, totals, float(req.get("wall_timeout_s", 1800)),
            idle_s, cfg, lease, gate, limited=not ws.ephemeral)
        if isinstance(terminal, ev.RunCompleted) and not ws.ephemeral:
            # the last measurement may be older than the last files
            over = await asyncio.to_thread(workspace_problem, workspace, executor_profile_config())
            terminal = over or terminal
        if (isinstance(terminal, ev.RunFailed) and terminal.error_class == "quota_exhausted"
                and not (run_id in _STOP_REQUESTS and _STOP_REQUESTS[run_id].is_set())
                and not (run.capability == OPENCODE_CAPABILITY and run.executor_project_key is not None)):
            return await _wait_for_quota(run, job, terminal, totals, mode, cfg, lease)
        if (isinstance(terminal, ev.RunFailed) and terminal.error_class == "model_unavailable"
                and run.model):
            terminal = ev.RunFailed(
                error_class="model_unavailable",
                message=f"{run.model} is not available on this subscription account "
                        f"({terminal.message[:500]})")
        if (run.capability == OPENCODE_CAPABILITY and run.executor_project_key is not None
                and isinstance(terminal, ev.RunFailed) and terminal.error_class == "billing_mode_refused"):
            return await _finish(run_id, terminal, totals, mode, lease)
        if isinstance(prepared, ev.WorkspaceReady):
            base_sha, project_key = prepared.head_sha, prepared.project_key

            async def announce(made: PublishedBranch) -> None:
                await append_event(run_id, ev.WorkspacePublishing(
                    project_key=project_key, branch=made.branch, base_sha=base_sha,
                    head_sha=made.head_sha, files=made.files), lease)

            while True:
                published = await publish_run_workspace(
                    ws, prepared, run_id, req, project_id=job.project_id,
                    before_push=announce)
                if published is None or published.error_class != "workspace_merge_conflict":
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    terminal = ev.RunTimedOut(limit="wall")
                    break
                if not isinstance(terminal, ev.RunCompleted):
                    break
                await append_event(run_id, published, lease)
                resolve = replace(spec, prompt=spec.prompt + GUIDANCE + (published.message or ""),
                                  session_id=None)
                terminal, merge_changed = await _stream(run_id, adapter, resolve, totals, remaining,
                                            idle_s, cfg, lease, gate, limited=True)
                changed += merge_changed
                note_finished_run(ws)
                if not isinstance(terminal, ev.RunCompleted):
                    published = await publish_run_workspace(
                        ws, prepared, run_id, req, project_id=job.project_id, before_push=announce)
                    break
            if published is not None:
                await append_event(run_id, published, lease)
            if await _cancel_flag(run_id):     # came during the push: the branch stays on record
                terminal = ev.RunCancelled()
        if _STOP_REQUESTS.get(run_id) is not None and _STOP_REQUESTS[run_id].is_set():
            await record_usage(run_id, totals, mode, lease)
            return await _requeue_checkpoint(run, job, ws.path, prepared, published, lease)
        if isinstance(terminal, ev.RunFailed) and terminal.error_class == "quota_exhausted":
            return await _wait_for_quota(run, job, terminal, totals, mode, cfg, lease)
        if isinstance(terminal, ev.RunCompleted) and not spec.stepan_public:
            paths = changed + [f.path for f in terminal.files]
            files = await asyncio.to_thread(
                collect_files, workspace, paths, max_bytes=cfg.file_max_bytes,
                total_bytes=cfg.files_total_bytes, max_count=cfg.files_max_count,
                ttl_s=cfg.files_ttl_s)
            images = await asyncio.to_thread(_export_images, adapter, spec, started_at, cfg)
            out_images = await asyncio.to_thread(_collect_out_images, workspace, files, images, cfg)
            terminal = ev.RunCompleted(final_text=terminal.final_text,
                                       files=[*files, *images, *out_images])
        if published is not None and published.error_class is not None:
            await _preserve_unpublished(ws)
        return await _finish(run_id, terminal, totals, mode, lease)
    finally:
        _STOP_REQUESTS.pop(run_id, None)
        close_run_workspace(ws)


async def _preserve_unpublished(ws: RunWorkspace) -> None:
    """Keep a local-git workspace out of the next sync's deletion path after failed publication."""
    if ws.ephemeral or ws.via_agent_git:
        return
    try:
        mark_unsaved(Path(ws.path), ws.run_id)
        await asyncio.to_thread(set_unsaved_aside, Path(ws.path))
    except OSError:
        log.exception("could not set aside unpublished files of run %d", ws.run_id)


async def recover_executor_workspace(run: AgentRunRow, job: DeepJobRow) -> None:
    """Publish a dead worker's kept workspace under a new ownership fence, without starting a CLI."""
    async with run_ownership(run.account_id, run.run_id, job.started_at) as owner:
        if owner is None:
            return
        async with get_session() as s:
            await check_fence(s, owner)
            current = await s.get(DeepJobRow, run.run_id, with_for_update=True)
            row = await s.get(AgentRunRow, run.run_id)
            if (current is None or row is None or row.outcome is not None or current.status != "running"
                    or current.started_at != job.started_at):
                return
        ready = await stored_workspace_ready(run.run_id)
        if ready is None:
            await append_event(run.run_id, ev.WorkspacePublished(
                project_key=run.executor_project_key, base_sha="unknown",
                error_class="workspace_lost"), owner)
            await _finish(run.run_id, ev.RunFailed(error_class="worker_lost"), {}, lease=owner)
            return
        slot = await free_slot(run.capability, str(run.executor_project_key), run.run_id)
        ws = open_run_workspace("", run.run_id, run.executor_project_key, slot=slot)
        try:
            if ws.path != run.workspace:
                raise RunConflict("recovery workspace no longer matches the recorded path")
            kept = await prepare_run_workspace(ws, project_id=run.project_id,
                capability=run.capability, kept=ready, request=job.request)
            if isinstance(kept, ev.RunFailed):
                await append_event(run.run_id, ev.WorkspacePublished(
                    project_key=ready.project_key, base_sha=ready.head_sha,
                    error_class=kept.error_class, message=kept.message), owner)
                await _finish(run.run_id, ev.RunFailed(error_class="worker_lost"), {}, lease=owner)
                return

            async def announce(made: PublishedBranch) -> None:
                if owner.lost.is_set():
                    raise StaleLease("recovery lost its ownership lease")
                await append_event(run.run_id, ev.WorkspacePublishing(
                    project_key=ready.project_key, branch=made.branch, base_sha=ready.head_sha,
                    head_sha=made.head_sha, files=made.files), owner)

            note_finished_run(ws)
            published = await publish_run_workspace(ws, ready, run.run_id, job.request,
                project_id=run.project_id, before_push=announce)
            if published is not None:
                await append_event(run.run_id, published, owner)
                if published.error_class is not None:
                    await _preserve_unpublished(ws)
            await _finish(run.run_id, ev.RunFailed(error_class="worker_lost"), {}, lease=owner)
        finally:
            close_run_workspace(ws)


async def _requeue_checkpoint(run: AgentRunRow, job: DeepJobRow, workspace: str,
                              ready: ev.WorkspaceReady | ev.RunFailed | None,
                              published: ev.WorkspacePublished | None, lease: Lease | None) -> str | None:
    """Keep a local workspace on requeue; agent-git's single-publication protocol needs a new run."""
    if uses_agent_git(run.capability) and published is not None and published.branch:
        await append_event(run.run_id, ev.RunFailed(error_class="checkpoint_resume_required", message=(
            "worker stopped after publication; confirm workspace.published on the remote, then submit "
            "a new run with that base_branch and base_sha; agent-git permits one publication per run")), lease)
        return "failed"
    if isinstance(ready, ev.WorkspaceReady) and published is not None and (
            published.error_class is None and published.branch and published.head_sha):
        ready = ready.model_copy(update={"branch": published.branch, "head_sha": published.head_sha,
                                         "fresh_clone": False})
        note_workspace_run(Path(workspace), run.run_id, ready.head_sha)
        await append_event(run.run_id, ready, lease)
    async with get_session() as s:
        await check_fence(s, lease)
        row = await s.get(AgentRunRow, run.run_id, with_for_update=True)
        queued = await s.get(DeepJobRow, run.run_id, with_for_update=True)
        if row is None or queued is None or row.outcome is not None or queued.started_at != job.started_at:
            raise RunConflict("the checkpoint no longer owns this attempt")
        if published is not None and published.error_class is None and published.branch and published.head_sha:
            queued.request = {**queued.request, "base_branch": published.branch, "base_sha": published.head_sha}
        if row.session_id:
            row.resume_session_id = row.session_id
        queued.status, queued.started_at, queued.run_after = "pending", None, None
        queued.result_meta = {**(queued.result_meta or {}), "pending_reason": "worker_checkpoint"}
    return None


def _export_images(adapter: AgentCLI, spec: AgentRunSpec, since: float,
                   cfg: ExecConfig) -> list[ev.FileRef]:
    """The worker collects the CLI's out-of-workspace artifacts (Codex: generated PNGs)."""
    for attr, value in (("image_max_bytes", cfg.image_max_bytes), ("image_max_count", cfg.image_max_count),
                        ("image_total_bytes", cfg.image_total_bytes),
                        ("image_ttl_s", cfg.files_ttl_s)):
        if hasattr(adapter, attr):
            setattr(adapter, attr, value)
    try:
        return adapter.export_artifacts(spec, since)
    except Exception:  # noqa: BLE001 - a missing image must never fail an otherwise finished run
        log.exception("artifact export failed for run %d", spec.run_id)
        return []


def _collect_out_images(workspace: str, files: list[ev.FileRef], images: list[ev.FileRef],
                        cfg: ExecConfig) -> list[ev.FileRef]:
    """Images the run wrote under out/ itself (any adapter), minus what is already reported (by
    path, or by content: the exported images and the `files` that carry bytes) and within what is
    left of the run's image byte budget."""
    try:
        shas = {f.sha256 for f in images if f.sha256}
        for f in files:
            if f.content_b64:
                try:
                    shas.add(hashlib.sha256(base64.b64decode(f.content_b64)).hexdigest())
                except ValueError:      # one undecodable entry must not drop the whole collection
                    log.debug("files entry %s: content is not valid base64", f.path)
        spent = sum(f.size for f in images if f.content_b64)
        return collect_out_images(
            workspace, max_bytes=cfg.image_max_bytes, max_count=cfg.image_max_count,
            ttl_s=cfg.files_ttl_s, total_bytes=max(cfg.image_total_bytes - spent, 0),
            exclude_sha256=shas, exclude_paths={f.path for f in [*files, *images]})
    except Exception:  # noqa: BLE001 - a missing image must never fail an otherwise finished run
        log.exception("out/ image collection failed in %s", workspace)
        return []


async def _stream(run_id: int, adapter: AgentCLI, spec: AgentRunSpec,
                  totals: dict[str, int | None], wall_s: float, idle_s: float,
                  cfg: ExecConfig, lease: Lease | None = None,
                  gate: _AuthGate | None = None, limited: bool = False) -> tuple[ev.AnyEvent, list[str]]:
    """`limited`: the workspace is a project's persistent one, so its disk limits apply."""
    if (stop := _STOP_REQUESTS.get(run_id)) is not None and stop.is_set():
        return ev.RunFailed(error_class="worker_stopping"), []
    q: asyncio.Queue[ev.AnyEvent | None] = asyncio.Queue()
    office = OfficeMessages() if spec.executor_project and spec.capability in {"agent:claude", "agent:codex"} else None
    changed: list[str] = []
    answered: set[str] = set()      # models read off API responses since the last usage

    async def pump() -> None:
        try:
            async for item in adapter.start(spec):
                await q.put(item)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - any adapter crash is a failed run
            await q.put(ev.RunFailed(error_class="adapter_error", message=str(exc)[:500]))
        await q.put(None)

    task = asyncio.create_task(pump())
    size_watch = asyncio.create_task(watch_workspace(spec.workspace)) if limited else None
    t0 = last = last_poll = time.monotonic()
    began, answer_noted = _now(), False
    terminal: ev.AnyEvent | None = None
    lease_lost = False
    stop_cli = False
    try:
        while terminal is None:
            now = time.monotonic()
            if lease is not None and lease.lost.is_set():
                lease_lost = True       # stop the CLI at once, like a cancel, but write nothing
                break
            if gate is not None and gate.lease.lost.is_set():
                terminal = _AUTH_LEASE_LOST     # refresh must not go on unfenced: stop the CLI now
                stop_cli = True
                break
            if (stop := _STOP_REQUESTS.get(run_id)) is not None and stop.is_set():
                terminal = ev.RunFailed(error_class="worker_stopping")
                stop_cli = True
                break
            if size_watch is not None and size_watch.done():
                terminal = size_watch.result()
                stop_cli = True
                break
            if now - t0 >= wall_s:
                terminal = ev.RunTimedOut(limit="wall")
            elif now - last >= idle_s:
                terminal = ev.RunTimedOut(limit="idle")
            elif now - last_poll >= cfg.cancel_poll_s:
                last_poll = now
                if await _cancel_flag(run_id):
                    terminal = ev.RunCancelled()
            if terminal is not None:
                break
            wait = min(cfg.cancel_poll_s, wall_s - (now - t0), idle_s - (now - last))
            try:
                item = await asyncio.wait_for(q.get(), timeout=max(wait, 0.001))
            except TimeoutError:
                continue
            if item is None:
                break
            if spec.stepan_public and (isinstance(item, ev.ToolCall | ev.ToolResult | ev.FileChanged)
                                       or (isinstance(item, ev.RunCompleted) and item.files)):
                terminal = ev.RunFailed(error_class="stepan_not_allowed", message="text output required")
                stop_cli = True
                break
            last = time.monotonic()
            # Release on the first event that proves a model call completed (assistant text, a
            # tool call, or turn usage) - NOT on session.assigned, which precedes the first model
            # request. UNVERIFIED: that Codex refreshes its token at/before that first request.
            if gate is not None and isinstance(item, ev.MessageDelta | ev.ToolCall | ev.Usage):
                if isinstance(adapter, CodexCLI):
                    cfg.refresh_proof.record(gate.last_refresh, adapter.last_refresh())
                await gate.close()
                gate = None
            if not answer_noted and proves_quota(item):
                answer_noted = True
                await note_answer(run_id, spec.account_id, spec.capability, began, _backoff(cfg), lease)
            if (office is not None and isinstance(item, ev.MessageDelta | ev.RunCompleted)
                    and (update := office.read(item))):
                await append_event(run_id, update, lease)
            if isinstance(item, ev.RunCompleted | ev.RunFailed | ev.RunCancelled | ev.RunTimedOut):
                terminal = item
                break
            if isinstance(item, ev.ModelObserved) and item.kind == "response":
                answered.add(item.model)
            if isinstance(item, ev.Usage):
                # Several models share one count: naming one of them would be a guess.
                item = item.model_copy(update={
                    "model": next(iter(answered)) if len(answered) == 1 else None,
                    "account_id": spec.account_id})
                answered.clear()
                for key in ("input_tokens", "output_tokens", "total_tokens",
                            "cache_read_tokens", "reasoning_tokens", "turns"):
                    val = getattr(item, key)
                    if val is not None:
                        totals[key] = (totals.get(key) or 0) + val
            elif isinstance(item, ev.FileChanged) and item.action != "deleted":
                changed.append(item.path)
            await append_event(run_id, item, lease)
            if isinstance(item, ev.Usage):
                log.info(
                    "agent_usage job_id=%d run_id=%d source=%s input_tokens=%s output_tokens=%s "
                    "total_tokens=%s cache_read_tokens=%s reasoning_tokens=%s cost_usd=unknown",
                    run_id, run_id, item.source, item.input_tokens, item.output_tokens,
                    item.total_tokens, item.cache_read_tokens, item.reasoning_tokens,
                )
    finally:
        if size_watch is not None:
            size_watch.cancel()
        # Still holding the gate: the CLI ended its start-up by itself (an error before any model
        # event), so make sure it is gone too - cancel() is idempotent - before the gate opens.
        if (terminal is None or stop_cli or gate is not None
                or isinstance(terminal, ev.RunCancelled | ev.RunTimedOut | ev.RunFailed)):
            await _stop_adapter(adapter, cfg.cancel_grace_s)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
        # Released only now: a waiting run must not start while this CLI is still in its TERM->KILL window.
        # Forced task cancellation leaves ownership to expire: recovery must use a new fence.
        # Normal worker shutdown requests a checkpoint without cancelling this task, so the
        # heartbeat and publication stay alive throughout the drain budget.
        if gate is not None:
            await gate.close()
        if lease_lost:
            # Unfenced on purpose: it only withdraws this run's own unanswered tool call, and a
            # lost lease means no terminal event will ever do it.
            try:
                await clear_pending_call(run_id)
            except Exception:
                log.exception("could not withdraw the pending client tool of run %d", run_id)
    if lease_lost:
        raise StaleLease(f"run {run_id} can no longer assume its session lease")
    return terminal or ev.RunFailed(error_class="no_terminal_event"), changed
