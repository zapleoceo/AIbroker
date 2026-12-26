"""Versioned, typed event schema of an agent run (docs/agent-runs.md).

Adapters yield these; the recorder stamps seq/ts and stores them in
agent_run_events. `usage` carries tokens/turns exactly as the CLI reported -
never dollars. Exactly one terminal event ends every run.
"""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

EVENT_SCHEMA_VERSION = 1
MAX_TEXT_CHARS = 64_000


class _Event(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal[1] = EVENT_SCHEMA_VERSION


class FileRef(BaseModel):
    """A produced file. `content_b64` is filled by the executor within the caps."""
    model_config = ConfigDict(extra="forbid")
    path: str
    size: int = 0
    content_b64: str | None = None
    skipped: str | None = None   # too_large | cap_reached | unsafe_path | missing
    expires_at: str | None = None   # ISO UTC; past it the content is no longer served
    expired: bool = False
    sha256: str | None = None       # set for exported images
    width: int | None = None
    height: int | None = None
    image_call_id: str | None = None  # Codex artifact filename stem, never a filesystem path
    image_provenance: Literal["artifact_filename"] | None = None


class RunStarted(_Event):
    type: Literal["run.started"] = "run.started"
    capability: str
    account_id: str
    resumed_session_id: str | None = None


class WorkspaceReady(_Event):
    """agent-executor profile only: the project repo is synced; no URL, path or credential.
    `repo` is owner/name from the worker's own config (None on events stored before it existed)."""
    type: Literal["workspace.ready"] = "workspace.ready"
    project_key: str = Field(min_length=1, max_length=63)
    repo: str | None = Field(default=None, max_length=300)
    head_sha: str = Field(min_length=7, max_length=64)
    branch: str = Field(min_length=1, max_length=100)
    fresh_clone: bool


class WorkspacePublishing(_Event):
    """agent-executor profile only: written right before the push, so the exact branch and commit are
    on record even if the worker dies before it learns the result."""
    type: Literal["workspace.publishing"] = "workspace.publishing"
    project_key: str = Field(min_length=1, max_length=63)
    branch: str = Field(max_length=200)
    base_sha: str = Field(min_length=7, max_length=64)
    head_sha: str = Field(min_length=7, max_length=64)
    files: int = Field(ge=0)


class WorkspacePublished(_Event):
    """agent-executor profile only: the run's edits pushed as a new branch, or why not.
    `branch` is None with `files` 0 when nothing changed; `error_class` is set when the push failed.
    With `workspace_publish_unconfirmed` branch and head_sha name what may be on the remote.
    `message` says which path was refused and why (`workspace_path_refused`) or where the continued
    branch is now (`workspace_base_moved`); None on other results and on events stored before the field
    existed. `lint` says why the imports of a pushed branch were not fixed (executor_lint.py)."""
    type: Literal["workspace.published"] = "workspace.published"
    project_key: str = Field(min_length=1, max_length=63)
    branch: str | None = Field(default=None, max_length=200)
    base_sha: str = Field(min_length=7, max_length=64)
    head_sha: str | None = Field(default=None, min_length=7, max_length=64)
    files: int = Field(default=0, ge=0)
    error_class: str | None = Field(default=None, max_length=64)
    message: str | None = Field(default=None, max_length=300)
    lint: str | None = Field(default=None, max_length=100)


class CheckFinished(_Event):
    """agent-executor profile with quick checks on (docs/quick-checks.md): one run_checks call. `base_sha`
    is the commit the workspace started from, `snapshot_sha256` the digest of the copy that was checked
    (that commit plus the edits so far). `refused` means that nothing was started; `reason` says why."""
    type: Literal["check.finished"] = "check.finished"
    base_sha: str = Field(min_length=7, max_length=64)
    snapshot_sha256: str | None = Field(default=None, max_length=64)
    profile: str = Field(max_length=16)
    paths: list[str] = Field(default_factory=list, max_length=20)
    outcome: Literal["finished", "timed_out", "failed", "refused"]
    started_at: str
    finished_at: str
    exit_code: int | None = None
    peak_memory_bytes: int | None = Field(default=None, ge=0)
    cpu_seconds: float | None = Field(default=None, ge=0)
    reason: str | None = Field(default=None, max_length=300)


class SessionAssigned(_Event):
    type: Literal["session.assigned"] = "session.assigned"
    session_id: str = Field(min_length=1, max_length=128)


class ModelRerouted(_Event):
    type: Literal["model.rerouted"] = "model.rerouted"
    from_model: str
    to_model: str
    source: Literal["codex_app_server"] = "codex_app_server"


class ModelObserved(_Event):
    """The model a run reports it was served by, with how strong that evidence is. `response` =
    read off an API response message; `thread_config` = what the CLI configured for the thread
    (NOT proof of each response's backend); `session_init` = the session's announced model."""
    type: Literal["model.observed"] = "model.observed"
    model: str = Field(min_length=1, max_length=200)
    kind: Literal["response", "session_init", "thread_config"]
    source: str = Field(min_length=1, max_length=64)


class MessageDelta(_Event):
    type: Literal["message.delta"] = "message.delta"
    text: str


class ToolCall(_Event):
    type: Literal["tool.call"] = "tool.call"
    call_id: str
    name: str
    input: dict[str, object] = Field(default_factory=dict)


class ToolResult(_Event):
    type: Literal["tool.result"] = "tool.result"
    call_id: str
    ok: bool = True
    output: str = ""


class FileChanged(_Event):
    type: Literal["file.changed"] = "file.changed"
    path: str
    action: Literal["created", "modified", "deleted"] = "modified"


class Usage(_Event):
    type: Literal["usage"] = "usage"
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cache_read_tokens: int | None = None
    turns: int | None = None
    reasoning_tokens: int | None = None
    source: str = "cli_reported"   # where the numbers come from; never a price
    cache_write_tokens: int | None = None
    cache_in_input: bool | None = None   # do `input_tokens` already hold the cache counts? None: not known
    model: str | None = Field(default=None, max_length=200)   # the one model that answered, never the requested
    account_id: str | None = Field(default=None, max_length=64)   # short login label of the run, not an identity


class RunWaitingQuota(_Event):
    """Non-terminal: the CLI hit its usage limit; the run waits and is retried later on the
    SAME account and billing route (never an API fallback)."""
    type: Literal["run.waiting_quota"] = "run.waiting_quota"
    not_before: str
    attempt: int
    reset_reported: bool = False
    reason: str = ""      # the CLI's limit wording (<=300 chars), kept for a deadline expiry
    # A reset time read from the wording but not confirmed (no zone, past time rolled forward,
    # stale date): never a pause by itself, the wait used the backoff.
    reset_estimate: str | None = None
    # This run's CLI was refused for the whole account (agent/quota_wait.py); False for a run that
    # only waits for another run's check.
    account_refused: bool = False
    # The pool (account + agent lane) that hit the limit, fixed when the event is written: a run
    # whose row later moves to another pool (failover) never carries this pause along.
    pool_account_id: str | None = None
    pool_capability: str | None = None


class RunQuotaRecovered(_Event):
    """Non-terminal: the model answered this run after the account had been out of quota, so the
    runs waiting for that account may start (agent/quota_wait.py)."""
    type: Literal["run.quota_recovered"] = "run.quota_recovered"
    pool_account_id: str
    pool_capability: str


class RunFailover(_Event):
    """Non-terminal: the queued run moved to the other subscription provider because its own
    account was out of quota (agent/failover.py). Written before the new route starts."""
    type: Literal["run.failover"] = "run.failover"
    from_capability: str
    from_account_id: str
    from_model: str
    to_capability: str
    to_account_id: str
    to_model: str
    reason: Literal["quota_wait", "primary_paused"]
    paused_until: str | None = None


class BillingAttested(_Event):
    """What the broker actually checked on THIS run, written after the billing guard passed and
    before the CLI starts. Never written when the guard refuses. No secrets: only the auth
    method / provider the `auth status` probe reported, the setting, and the project cap."""
    type: Literal["billing.attested"] = "billing.attested"
    auth_method: str
    api_provider: str
    paid_continuation_verified_off: bool
    fallback: Literal["none"]            # set by the code path that refuses API fallback
    project_daily_cap_usd: float | None = None
    account_id: str | None = None        # which subscription login the run used


class RunSpend(_Event):
    """Non-terminal: what is known about a charge of the CLI attempt that has just ended, whatever the
    outcome of the run (agent/opencode_cli.py). An attempt without it: the spend was never read."""
    type: Literal["run.spend"] = "run.spend"
    charged: Literal["no", "yes", "unknown"]


class RunCompleted(_Event):
    type: Literal["run.completed"] = "run.completed"
    final_text: str = ""
    files: list[FileRef] = Field(default_factory=list)


class RunFailed(_Event):
    type: Literal["run.failed"] = "run.failed"
    error_class: str
    message: str = ""
    reset_at: str | None = None   # ISO UTC when a quota limit resets, if the CLI said
    reset_estimate: str | None = None    # read but unconfirmed reset (see RunWaitingQuota)
    account_refused: bool = False        # see RunWaitingQuota
    pool_account_id: str | None = None   # the pool the failure belongs to (any error class)
    pool_capability: str | None = None


class RunCancelled(_Event):
    type: Literal["run.cancelled"] = "run.cancelled"


class RunTimedOut(_Event):
    type: Literal["run.timed_out"] = "run.timed_out"
    limit: Literal["wall", "idle", "deadline"] = "wall"


AnyEvent = (RunStarted | WorkspaceReady | WorkspacePublishing | WorkspacePublished | SessionAssigned | ModelRerouted | ModelObserved | MessageDelta | ToolCall | ToolResult
            | FileChanged | Usage | RunCompleted | RunFailed | RunCancelled | RunTimedOut | RunWaitingQuota
            | BillingAttested | RunSpend | RunFailover | RunQuotaRecovered | CheckFinished)
AgentEvent = Annotated[AnyEvent, Field(discriminator="type")]
_ADAPTER: TypeAdapter[AgentEvent] = TypeAdapter(AgentEvent)

TERMINAL_TYPES = frozenset({"run.completed", "run.failed", "run.cancelled", "run.timed_out"})
OUTCOME_BY_TYPE = {
    "run.completed": "completed", "run.failed": "failed",
    "run.cancelled": "cancelled", "run.timed_out": "timed_out",
}


def parse_event(data: dict[str, object]) -> AnyEvent:
    """Validate a raw dict into its typed event (ValidationError on unknown type/extra field)."""
    return _ADAPTER.validate_python(data)
