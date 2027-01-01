"""Agent runs API (owner-only, scope llm:agent): /v1/agent/runs. See docs/agent-runs.md."""
from __future__ import annotations

from dataclasses import replace
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field

from aibroker.agent import opencode_login
from aibroker.agent.adapter import Effort
from aibroker.agent.attachments import MAX_FILES, NAME_PATTERN, validate_attachments
from aibroker.agent.codex_cli import UUID_RE
from aibroker.agent.codex_cloud import CARD_PATTERN
from aibroker.agent.constants import (
    AGENT_SCOPE,
    DEFAULT_DEADLINE_S,
    OPENCODE_CAPABILITY,
    AgentProjectNotAllowed,
    project_allowed,
)
from aibroker.agent.executor_account import executor_account
from aibroker.agent.executor_capacity import executor_capacity, project_key_in_flight
from aibroker.agent.executor_profile import (
    OPENCODE_EXECUTOR_ACCOUNT,
    OPENCODE_EXECUTOR_MODEL,
    PROFILE_EPHEMERAL,
    PROFILE_EXECUTOR,
    PROJECT_KEY_PATTERN,
    ExecutorProfileRefused,
    check_executor_submit,
    claude_account_problem,
    continued_branch,
    executor_profile_config,
)
from aibroker.agent.git_client import claude_executor_ready, opencode_executor_projects
from aibroker.agent.job_files import live_files
from aibroker.agent.policy import AgentPolicyViolation, policy_violation
from aibroker.agent.rpc import request_cloud_launch, request_workspace_check, wake_worker
from aibroker.agent.runs import (
    RunConflict,
    RunRejected,
    cancel_run,
    create_run,
    get_attestation,
    get_run,
    idempotency_key_used,
    list_events,
    safe_observation_label,
)
from aibroker.agent.tools import tool_problem
from aibroker.auth import ProjectCtx, require_project
from aibroker.config import get_settings
from aibroker.providers.subscriptions import subscription_model_verified
from aibroker.telemetry.request_context import REQUEST_ID_HEADER, job_request_id

router = APIRouter(tags=["agent"], prefix="/agent")

_ID = r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$"


class AttachmentIn(BaseModel):
    name: str = Field(pattern=NAME_PATTERN)
    media_type: str
    data_b64: str = Field(min_length=1)


class AgentRunRequest(BaseModel):
    capability: Literal["agent:codex", "agent:claude", "agent:opencode"]
    prompt: str = Field(min_length=1, max_length=200_000)
    task_id: str = Field(min_length=1, max_length=128, pattern=_ID)
    account_id: str = Field(min_length=1, max_length=64, pattern=_ID)
    session_id: str | None = Field(None, min_length=1, max_length=128, pattern=_ID,
                                   description="exact CLI session to resume")
    idempotency_key: str | None = Field(None, min_length=1, max_length=128)
    wall_timeout_s: int = Field(10800, ge=10, le=10800)
    idle_timeout_s: int = Field(10800, ge=5, le=10800)
    allowed_tools: list[str] = Field(default_factory=list, max_length=32)
    run_mode: Literal["manual", "autonomous", "exam"] = Field(
        "autonomous", description="autonomous/exam runs are refused until the owner verified "
                                  "paid continuation OFF")
    accept_paid_continuation_risk: bool = Field(
        False, description="manual runs only: accept that extra usage may be enabled")
    deadline_s: int = Field(DEFAULT_DEADLINE_S, ge=60, le=604800,
                            description="overall limit incl. quota waits; then run.timed_out")
    attachments: list[AttachmentIn] = Field(default_factory=list, max_length=MAX_FILES,
                                            description="real input files (images)")
    model: str | None = Field(None, min_length=1, max_length=128,
                              pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:/@-]*$",
                              description="exact model id; passed through, never substituted")
    effort: Effort | None = Field(None, description="reasoning depth; omitted = the default of the CLI and model")
    profile: Literal["ephemeral", "agent-executor"] = Field(
        PROFILE_EPHEMERAL, description="agent-executor: the project's persistent workspace with "
                                       "its repo synced; needs project_key")
    project_key: str | None = Field(None, pattern=PROJECT_KEY_PATTERN,
                                    description="agent-executor only: a configured project")
    publish_message: str | None = Field(
        None, min_length=1, max_length=200,
        description="agent-executor only: commit message of the pushed run branch")
    base_branch: str | None = Field(
        None, max_length=100, examples=["office/muai/run-123"],
        description="agent-executor only, with base_sha: continue an authorized non-default PR branch "
                    "of this project. The run starts from it and its result "
                    "is pushed to it, never by force")
    base_sha: str | None = Field(
        None, max_length=64,
        description="the full commit id base_branch must be at; otherwise the run fails with "
                    "workspace_base_moved before the model starts")


class WorkspaceCheckRequest(BaseModel):
    capability: Literal["agent:codex", "agent:claude", "agent:opencode"]
    project_key: str = Field(pattern=PROJECT_KEY_PATTERN)
    nonce: str = Field(min_length=16, max_length=200, pattern=r"^[A-Za-z0-9_-]+$",
                       description="opaque to the broker: returned as sent, never logged or stored")


class WorkspaceCheckResponse(BaseModel):
    project_key: str
    repo: str = Field(description="owner/name")
    branch: str
    local_head: str = Field(description="the commit a run would start from, after a fresh fetch")
    remote_head: str = Field(description="the branch head the remote itself answered")
    nonce: str


class CloudLaunchRequest(BaseModel):
    card_id: str = Field(pattern=CARD_PATTERN, description="Office card; the session reads the rest in Office")


class CloudLaunchResponse(BaseModel):
    thread_id: str


class AgentRunSubmitResponse(BaseModel):
    run_id: int
    status: str
    deduplicated: bool = False
    poll_url: str


class AgentRunResponse(BaseModel):
    run_id: int
    status: str = Field(
        description="pending|waiting_quota|running|completed|failed|cancelled|timed_out")
    not_before: str | None = Field(None, description="waiting_quota: earliest next attempt (UTC)")
    quota_waits: int = 0
    capability: str
    task_id: str
    account_id: str
    session_id: str | None = None
    cancel_requested: bool = False
    final_text: str | None = None
    files: list[dict[str, Any]] | None = None
    error: str | None = None
    model: str | None = None
    requested_model: str | None = Field(None, description="exact CLI model requested for this run")
    model_served: str | None = Field(
        None, description="model confirmed by response evidence; null without confirmation")
    billing_mode: str | None = None
    usage: dict[str, int | None] | None = None
    usage_source: str | None = None
    auth_method: str | None = Field(None, description="`claude auth status` method of THIS run")
    api_provider: str | None = Field(None, description="`claude auth status` provider of THIS run")
    paid_continuation_verified_off: bool | None = Field(
        None, description="the worker setting at run start")
    fallback: str | None = Field(None, description="`none`: API fallback is refused, recorded per run")
    project_daily_cap_usd: float | None = Field(None, description="the project's cap at run start")
    cost_usd: float | None = Field(
        None, description="NULL unless a cost is confirmed; subscription usage is not priced")
    profile: str = PROFILE_EPHEMERAL
    project_key: str | None = None


class AgentEventOut(BaseModel):
    seq: int
    ts: str
    type: str
    payload: dict[str, Any]


class AgentEventsResponse(BaseModel):
    run_id: int
    events: list[AgentEventOut]
    next_after_seq: int
    finished: bool


def _require_agent_scope(ctx: ProjectCtx) -> None:
    """Scope first, then the server-side project allowlist (fail closed when it is empty)."""
    if not ctx.has_scope(AGENT_SCOPE):
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"project lacks scope: {AGENT_SCOPE}")
    if not project_allowed(ctx.project.id):
        raise AgentProjectNotAllowed(ctx.project.id)


async def _files_of(job: Any) -> list[dict[str, Any]] | None:
    return await live_files(job.id, (job.result_meta or {}).get("files"))


def _shape(run: Any, job: Any, attested: dict[str, Any] | None = None,
           files: list[dict[str, Any]] | None = None) -> AgentRunResponse:
    state = run.outcome or ("running" if job.status == "running" else (
        "waiting_quota" if run.quota_waits else "pending"))
    usage = None
    if run.usage_source is not None:
        observed = (job.result_meta or {}).get("usage_observed") or {}
        usage = {"input_tokens": run.usage_input_tokens, "output_tokens": run.usage_output_tokens,
                 "total_tokens": observed.get("total_tokens"),
                 "cache_read_tokens": run.usage_cache_read_tokens,
                 "reasoning_tokens": observed.get("reasoning_tokens"), "turns": run.usage_turns}
    meta = job.result_meta or {}
    return AgentRunResponse(
        run_id=run.run_id, status=state, capability=run.capability, task_id=run.task_id,
        account_id=run.account_id, session_id=run.session_id,
        cancel_requested=run.cancel_requested, final_text=job.result_text,
        files=files, error=job.error_message, model=run.model,
        requested_model=run.model,
        model_served=(safe_observation_label(meta.get("model_served"))
                      if meta.get("model_served_kind") == "response" else None),
        quota_waits=run.quota_waits,
        not_before=job.run_after.isoformat() if state == "waiting_quota" and job.run_after else None,
        billing_mode=run.billing_mode, usage=usage, usage_source=run.usage_source,
        cost_usd=run.cost_usd,
        profile=(job.request or {}).get("profile", PROFILE_EPHEMERAL),
        project_key=(job.request or {}).get("project_key"),
        **{k: (attested or {}).get(k) for k in (
            "auth_method", "api_provider", "paid_continuation_verified_off", "fallback",
            "project_daily_cap_usd")},
    )


@router.post("/runs", response_model=AgentRunSubmitResponse, status_code=status.HTTP_202_ACCEPTED)
async def agent_run_submit(
    body: AgentRunRequest, response: Response, ctx: ProjectCtx = Depends(require_project),
) -> AgentRunSubmitResponse:
    """Queue an agent run. Owner-only: needs the llm:agent scope, the project on the allowlist and a
    policy that lists this exact model and account."""
    _require_agent_scope(ctx)
    violation = policy_violation(ctx.project.id, body.model, body.account_id, body.capability)
    if violation:
        raise AgentPolicyViolation(violation)
    if wrong_login := claude_account_problem(body.capability, body.account_id, body.profile):
        raise HTTPException(*wrong_login)
    if body.capability == "agent:codex":
        _require_codex_route()
        if body.allowed_tools:
            raise HTTPException(422, "agent:codex is sandboxed to the workspace; allowed_tools must be empty")
        if body.session_id and not UUID_RE.match(body.session_id):
            raise HTTPException(422, "agent:codex resumes only an exact thread id (UUID)")
    if body.capability == OPENCODE_CAPABILITY:
        if not get_settings().AGENT_OPENCODE_RUNS_ENABLED:
            raise HTTPException(503, "OpenCode runs are not enabled")
        if body.allowed_tools or body.attachments or body.session_id or body.effort:
            raise HTTPException(422, "agent:opencode takes only a prompt: no allowed_tools, attachments, "
                                     "session_id or effort")
        if body.profile == PROFILE_EXECUTOR and (body.model != OPENCODE_EXECUTOR_MODEL
                or body.account_id != OPENCODE_EXECUTOR_ACCOUNT or body.accept_paid_continuation_risk):
            raise HTTPException(422, "OpenCode developer requires exact Go model, owner account, no paid continuation")
    allowed_tools = await _executor_tools(body, ctx.project.id)
    for tool in body.allowed_tools if body.capability == "agent:claude" else ():
        problem = tool_problem(tool)
        if problem:
            raise HTTPException(422, problem)
    try:
        validate_attachments([a.model_dump() for a in body.attachments])
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    try:
        run_id, created = await create_run(
            project=ctx.project, capability=body.capability, prompt=body.prompt,
            task_id=body.task_id, account_id=body.account_id, session_id=body.session_id,
            idempotency_key=body.idempotency_key, wall_timeout_s=body.wall_timeout_s,
            idle_timeout_s=body.wall_timeout_s,
            allowed_tools=body.allowed_tools if allowed_tools is None else allowed_tools,
            model=body.model, deadline_s=body.deadline_s, run_mode=body.run_mode,
            accept_paid_continuation_risk=body.accept_paid_continuation_risk,
            attachments=[a.model_dump() for a in body.attachments], charge_request=True,
            executor_project_key=body.project_key if allowed_tools is not None else None,
            publish_message=body.publish_message if allowed_tools is not None else None,
            base_branch=body.base_branch, base_sha=body.base_sha, effort=body.effort,
        )
    except RunRejected as e:
        raise HTTPException(400, str(e)) from e
    except RunConflict as e:
        raise HTTPException(409, str(e)) from e
    await wake_worker(body.capability, run_id)
    response.headers[REQUEST_ID_HEADER] = job_request_id(run_id)
    return AgentRunSubmitResponse(run_id=run_id, status="pending", deduplicated=not created,
                                  poll_url=f"/v1/agent/runs/{run_id}")


def _require_codex_route() -> None:
    if not get_settings().AGENT_SUBSCRIPTION_CODEX_ENABLED:
        raise HTTPException(503, "codex subscription route is not enabled")


async def _executor_tools(body: AgentRunRequest, project_id: int) -> list[str] | None:
    """None on the ephemeral path; the profile's fixed tool list for agent-executor."""
    if body.profile != PROFILE_EXECUTOR:
        if any(v is not None for v in (body.project_key, body.publish_message, body.base_branch,
                                       body.base_sha)):
            raise HTTPException(422, "project_key, publish_message, base_branch and base_sha are only "
                                     "for profile agent-executor")
        return None
    # a repeat only asks for the run it already has: no slot, workspace or agent-git is needed for that
    repeat = await idempotency_key_used(project_id, body.idempotency_key)
    tools = await _executor_admission(project_id, body.capability, body.project_key,
                                      body.allowed_tools, body.idempotency_key, repeat=repeat)
    try:
        continued_branch(body.model_dump(include={"base_branch", "base_sha"}),
                         executor_profile_config().repos[body.project_key or ""])
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    if body.capability == "agent:claude" and not repeat and not await claude_executor_ready():
        raise HTTPException(503, "agent-executor for agent:claude is not ready: its worker has not "
                                 "passed the isolation checks, or agent-git is down")
    if (body.capability == OPENCODE_CAPABILITY and not repeat
            and body.project_key not in await _opencode_ready_projects(project_id)):
        raise HTTPException(503, "OpenCode developer workspace or Go login/model not ready")
    return tools


async def _opencode_ready_projects(project_id: int) -> list[str]:
    cfg = executor_profile_config()
    if not cfg.enabled_for(OPENCODE_CAPABILITY) or not get_settings().AGENT_OPENCODE_BALANCE_OFF_CONFIRMED.strip():
        return []
    account = await executor_account(cfg, OPENCODE_CAPABILITY, project_id)
    if (account is None or account.quota_unknown == "login_unconfirmed"
            or not subscription_model_verified("opencode-sub/kimi-k3.1-pro")):
        return []
    served = await opencode_executor_projects()
    if not served:
        return []
    try:
        proof = await opencode_login.call("GET", "/v1/developer/check", timeout=20)
    except opencode_login.BoxError:
        return []
    if not proof.get("windows") or proof.get("problem") is not None:    # unknown or used-up quota
        return []
    return [k for k in cfg.keys_of(project_id) if k in served and cfg.serves(OPENCODE_CAPABILITY, k)]


async def _executor_admission(project_id: int, capability: str, project_key: str | None,
                              allowed_tools: list[str], idempotency_key: str | None, *,
                              repeat: bool = False) -> list[str]:
    """The agent-executor refusals, one place for submit and workspace-check -> the run's tools."""
    try:
        tools = check_executor_submit(executor_profile_config(), project_id, capability,
                                      project_key, allowed_tools)
    except ExecutorProfileRefused as e:
        raise HTTPException(e.status, str(e)) from e
    if not repeat and await project_key_in_flight(project_key or "", capability,
                                                  project_id=project_id, idempotency_key=idempotency_key):
        raise HTTPException(409, "project_workspace_busy: an unfinished agent-executor run "
                                 "holds this project")
    return tools


@router.get("/executor/capacity")
async def agent_executor_capacity(
    capability: Literal["agent:codex", "agent:claude", "agent:opencode"] = Query(...),
    ctx: ProjectCtx = Depends(require_project),
) -> dict[str, Any]:
    """Free agent-executor slots of one capability, for the caller's accept/decline decision, and
    the subscription account behind them."""
    _require_agent_scope(ctx)
    cfg = executor_profile_config()
    if ctx.project.id not in cfg.project_ids:
        raise HTTPException(403, "project is not allowed to use the agent-executor profile")
    load = await executor_capacity(cfg, capability, ctx.project.id)
    if capability == "agent:claude" and load.enabled and not await claude_executor_ready():
        load = replace(load, enabled=False, free=0)
    account = await executor_account(cfg, capability, ctx.project.id)
    result = load.as_dict() | {"account": account.as_dict() if account else None}
    if capability == OPENCODE_CAPABILITY:
        ready = await _opencode_ready_projects(ctx.project.id)
        result.update(opencode_developer_ready=bool(ready), enabled=bool(ready),
                      free=load.free if ready else 0,
                      projects=[k for k in load.projects if k in ready])
    return result


@router.post("/executor/workspace-check", response_model=WorkspaceCheckResponse)
async def agent_executor_workspace_check(
    body: WorkspaceCheckRequest, ctx: ProjectCtx = Depends(require_project),
) -> WorkspaceCheckResponse:
    """Prove that the executor worker can fetch this project's repo now. The worker does it: this
    process has no deploy key. No run is created and no model or subscription is used."""
    _require_agent_scope(ctx)
    if body.capability == "agent:codex":
        _require_codex_route()
    await _executor_admission(ctx.project.id, body.capability, body.project_key, [], None)
    code, reply = await request_workspace_check(body.capability, ctx.project.id, body.project_key)
    if code != status.HTTP_200_OK:
        retry = reply.get("retry_after_s")
        raise HTTPException(code, str(reply.get("error") or "workspace check failed"),
                            headers={"Retry-After": str(retry)} if retry else None)
    return WorkspaceCheckResponse(project_key=body.project_key, nonce=body.nonce, **{
        k: str(reply[k]) for k in ("repo", "branch", "local_head", "remote_head")})


@router.post("/cloud-launches", response_model=CloudLaunchResponse)
async def agent_cloud_launch(
    body: CloudLaunchRequest, ctx: ProjectCtx = Depends(require_project),
) -> CloudLaunchResponse:
    """Start one Codex Cloud session for an Office card. Off until the worker has AGENT_CODEX_CLOUD_ENV_ID."""
    _require_agent_scope(ctx)
    _require_codex_route()
    if ctx.project.id not in executor_profile_config().project_ids:
        raise HTTPException(403, "project is not allowed to use the agent-executor profile")
    code, reply = await request_cloud_launch(body.card_id)
    if code != status.HTTP_200_OK:
        raise HTTPException(code, str(reply.get("error") or "cloud launch failed"))
    return CloudLaunchResponse(thread_id=str(reply["thread_id"]))


async def _owned_run(run_id: int, ctx: ProjectCtx) -> Any:
    """The caller's run, re-checked against AGENT_PROJECT_POLICY on read: a policy
    removed after the run was queued must close its output, like scope and allowlist."""
    hit = await get_run(run_id, ctx.project.id)
    if hit is None:
        raise HTTPException(404, "run not found")
    run, job = hit
    violation = policy_violation(ctx.project.id, run.model, run.account_id, run.capability)
    if violation:
        raise AgentPolicyViolation(violation)
    return hit


@router.get("/runs/{run_id}", response_model=AgentRunResponse)
async def agent_run_get(run_id: int, ctx: ProjectCtx = Depends(require_project)) -> AgentRunResponse:
    _require_agent_scope(ctx)
    hit = await _owned_run(run_id, ctx)
    return _shape(*hit, await get_attestation(run_id), await _files_of(hit[1]))


@router.get("/runs/{run_id}/events", response_model=AgentEventsResponse)
async def agent_run_events(
    run_id: int, after_seq: int = Query(0, ge=0), limit: int = Query(500, ge=1, le=1000),
    ctx: ProjectCtx = Depends(require_project),
) -> AgentEventsResponse:
    """Poll events after `after_seq`; pass `next_after_seq` back until `finished`."""
    _require_agent_scope(ctx)
    hit = await _owned_run(run_id, ctx)
    rows = await list_events(run_id, after_seq, limit)
    last = rows[-1].seq if rows else after_seq
    return AgentEventsResponse(
        run_id=run_id,
        events=[AgentEventOut(seq=r.seq, ts=r.ts.isoformat(), type=r.type, payload=r.payload)
                for r in rows],
        next_after_seq=last, finished=hit[0].outcome is not None and last >= hit[0].last_seq,
    )


@router.post("/runs/{run_id}/cancel", response_model=AgentRunResponse)
async def agent_run_cancel(run_id: int, ctx: ProjectCtx = Depends(require_project)) -> AgentRunResponse:
    _require_agent_scope(ctx)
    hit = await cancel_run(run_id, ctx.project.id)
    if hit is None:
        raise HTTPException(404, "run not found")
    return _shape(*hit, await get_attestation(run_id), await _files_of(hit[1]))
