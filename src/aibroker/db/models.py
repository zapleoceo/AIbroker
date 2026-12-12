"""ORM models — mirror infra/sql/init.sql."""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB as _PG_JSONB
from sqlalchemy.sql import expression as sa_expr

# JSONB on Postgres, plain JSON on SQLite (for tests). Same Python API.
JSONB = JSON().with_variant(_PG_JSONB(), "postgresql")

# BIGINT PK on Postgres, INTEGER on SQLite (for tests): SQLite only
# autoincrements an exact `INTEGER PRIMARY KEY` (rowid alias) — a BIGINT PK
# there fails NOT NULL on any insert without a hand-picked explicit id.
PkBigInt = BigInteger().with_variant(Integer(), "sqlite")
from sqlalchemy.orm import Mapped, mapped_column

from aibroker.db.engine import Base


class ProjectRow(Base):
    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(PkBigInt, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    owner_email: Mapped[str | None] = mapped_column(String(255))
    project_key_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    project_key_prefix: Mapped[str] = mapped_column(String(20), nullable=False)
    allowed_scopes: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    daily_cost_cap_usd: Mapped[float | None] = mapped_column(Float)
    monthly_cost_cap_usd: Mapped[float | None] = mapped_column(Float)
    # Lifetime client-request cap (NULL = unlimited, every pre-existing project)
    # and its atomic counter — see services/request_cap.py.
    total_request_cap: Mapped[int | None] = mapped_column(Integer)
    total_requests_used: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False)
    # Created through the former public self-registration (removed); such projects keep
    # working, and the video MCP refuses them.
    self_signup: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=sa_expr.false(), nullable=False)
    signup_ip: Mapped[str | None] = mapped_column(String(64))
    # Migration 033: historical Telegram verification of a self-registered project.
    signup_verified_at: Mapped[datetime | None] = mapped_column(DateTime)
    signup_telegram_id: Mapped[int | None] = mapped_column(BigInteger)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    notes: Mapped[str] = mapped_column(Text, default="", nullable=False)
    # Agent access edited on the dashboard (migration 026; agent/project_access.py).
    agent_enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=sa_expr.false(), nullable=False)
    agent_models: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'"), nullable=False)
    agent_accounts: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )


class ApiKeyRow(Base):
    __tablename__ = "api_keys"
    __table_args__ = (UniqueConstraint("provider", "label", name="uq_api_keys_provider_label"),)

    id: Mapped[int] = mapped_column(PkBigInt, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    label: Mapped[str] = mapped_column(String(100), nullable=False)
    tier: Mapped[str] = mapped_column(String(10), default="free", nullable=False)
    scopes: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    token_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_alive: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Reserved-lane: picked LAST within its (provider, scope) group. A key scoped
    # only to llm:edit + is_reserve=True is the Coach safety net — used only when
    # all shared edit keys are exhausted, and invisible to bot llm:chat traffic.
    is_reserve: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    daily_limit: Mapped[int] = mapped_column(Integer, default=999_999, nullable=False)
    daily_used: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    daily_cost_cap_usd: Mapped[float | None] = mapped_column(Float)
    daily_cost_used_usd: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    monthly_cost_cap_usd: Mapped[float | None] = mapped_column(Float)
    monthly_cost_used_usd: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    total_cost_usd: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    daily_reset_at: Mapped[date | None] = mapped_column(Date)
    # First day of the UTC month monthly_cost_used_usd belongs to (lazy monthly reset).
    monthly_reset_at: Mapped[date | None] = mapped_column(Date)
    cooldown_until: Mapped[datetime | None] = mapped_column(DateTime)
    error_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_alive_check_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Human-readable reason for the CURRENT dead/cooldown state — a short
    # provider message or probe hint ("no funds", "rate limit", the exception
    # text), not a full error log. Cleared back to NULL the moment the key is
    # confirmed alive again, so it never shows a stale reason once resolved.
    last_error: Mapped[str | None] = mapped_column(String(200))
    # Discovered free-tier limits — populated from response headers at
    # first probe (admin/dashboard key-create flows). NULL ⇒ fall back to
    # PROVIDER_QUOTAS defaults in providers/quotas.py.
    discovered_req_limit: Mapped[int | None] = mapped_column(BigInteger)
    discovered_tok_limit: Mapped[int | None] = mapped_column(BigInteger)
    limits_discovered_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Manual per-key quota override — highest priority. Set when the operator
    # knows the real cap (e.g. a corporate Gemini key: 3M in / 80k out). NULL
    # on any axis ⇒ defer to discovered_*, then PROVIDER_QUOTAS default.
    manual_req_limit: Mapped[int | None] = mapped_column(BigInteger)
    manual_tok_limit: Mapped[int | None] = mapped_column(BigInteger)
    manual_tok_in_limit: Mapped[int | None] = mapped_column(BigInteger)
    manual_tok_out_limit: Mapped[int | None] = mapped_column(BigInteger)
    # Non-secret per-provider config that must ride along with the key. Only
    # cloudflare needs this so far (account ID is embedded in its API URL,
    # not sent as a header/param litellm can take separately) — NULL for
    # every other provider.
    account_id: Mapped[str | None] = mapped_column(String(64))
    notes: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)


class ApiKeyModelCooldownRow(Base):
    """Per-(key, model) cooldown — one exhausted model (gemini's per-model daily
    free quota) parks only itself, not the whole key. See migration 014 and
    routing/model_cooldown.py."""
    __tablename__ = "api_key_model_cooldowns"

    api_key_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("api_keys.id", ondelete="CASCADE"), primary_key=True
    )
    model: Mapped[str] = mapped_column(String(120), primary_key=True)
    cooldown_until: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    reason: Mapped[str | None] = mapped_column(String(200))


class LeaseRow(Base):
    __tablename__ = "leases"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    api_key_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("api_keys.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    workflow: Mapped[str | None] = mapped_column(String(50))
    request_meta: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    leased_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    lease_until: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    released_at: Mapped[datetime | None] = mapped_column(DateTime)


class UsageLogRow(Base):
    __tablename__ = "usage_log"

    id: Mapped[int] = mapped_column(PkBigInt, primary_key=True, autoincrement=True)
    api_key_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("api_keys.id", ondelete="SET NULL")
    )
    project_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("projects.id", ondelete="SET NULL")
    )
    lease_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("leases.id", ondelete="SET NULL")
    )
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    model: Mapped[str | None] = mapped_column(String(100))
    # The exact model that ANSWERED, when it is more than `model` (the routing
    # name) says — see providers/model_identity.py. NULL when the routing name
    # is already the exact model id, and on every row predating migration 011.
    model_served: Mapped[str | None] = mapped_column(String(120))
    # Groups every attempt row of ONE client request (its fallback trail);
    # returned to the client as X-Request-Id. NULL on rows predating migration
    # 015 and on attempts made outside a request scope (monitor probes).
    request_id: Mapped[str | None] = mapped_column(String(64))
    key_tier: Mapped[str | None] = mapped_column(String(10))   # migration 032
    capability: Mapped[str | None] = mapped_column(String(30))
    workflow: Mapped[str | None] = mapped_column(String(50))
    tokens_in: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # Prompt-cache tokens (currently anthropic only — see providers/prompt_cache.py
    # apply_prompt_cache). 0 for providers/calls that never touch the cache.
    cache_read_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cache_write_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    error_kind: Mapped[str | None] = mapped_column(String(80))
    http_status: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)


class ProviderObservationRow(Base):
    """Self-learned, provider-level facts from real responses — so hardcoded
    constants are only seeds, overridden once reality is observed."""
    __tablename__ = "provider_observations"

    provider: Mapped[str] = mapped_column(String(50), primary_key=True)
    learned_max_request_tokens: Mapped[int | None] = mapped_column(BigInteger)
    learned_at: Mapped[datetime | None] = mapped_column(DateTime)
    sample_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class AuditLogRow(Base):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    actor: Mapped[str] = mapped_column(String(100), nullable=False)
    action: Mapped[str] = mapped_column(String(50), nullable=False)
    target: Mapped[str | None] = mapped_column(String(120))
    metadata_: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSONB, default=dict, nullable=False
    )
    ip: Mapped[str | None] = mapped_column(String(45))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)


class DeepJobRow(Base):
    """Async job for chat:deep — nemotron's real latency (seen up to ~8 min on
    the free NVIDIA pool) exceeds Cloudflare's and nginx's proxy read timeouts
    (~100-120s), so a synchronous HTTP response can't carry the result: the
    client gets a 504 while the broker is still waiting on the provider.
    Submit here, poll for the result — see services/deep_jobs.py."""
    __tablename__ = "deep_jobs"

    # Integer on SQLite so the ORM insert autoincrements there (agent-run tests).
    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    project_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    # Which capability this async job runs. Built for chat:deep; now generic
    # (POST /v1/jobs?capability=X) — the table/model name stays for continuity.
    capability: Mapped[str] = mapped_column(String(30), default="chat:deep", nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="pending", nullable=False)  # pending|running|done|error|cancelled
    request: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    # md5 of project+capability+canonical request (migration 010): lets submit
    # return an EXISTING in-flight job for an identical resubmit instead of
    # enqueueing a duplicate. Nullable — rows predating the migration have none.
    payload_hash: Mapped[str | None] = mapped_column(String(32))
    result_text: Mapped[str | None] = mapped_column(Text)
    result_meta: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    error_message: Mapped[str | None] = mapped_column(Text)
    # Queue state (migration 009): submit only enqueues; a dispatcher drains.
    retry_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    run_after: Mapped[datetime | None] = mapped_column(DateTime)   # backoff; NULL = eligible now
    started_at: Mapped[datetime | None] = mapped_column(DateTime)  # claimed → running
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Client correlation + idempotency + cancel (migration 020). NOT part of payload_hash.
    trace_id: Mapped[str | None] = mapped_column(String(128))
    labels: Mapped[dict[str, str] | None] = mapped_column(JSONB)
    idempotency_key: Mapped[str | None] = mapped_column(String(128))
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa_expr.false(),
                                                   nullable=False)
    # Claim order (migration 023): 0 = interactive, 1 = batch (the default for old clients).
    priority: Mapped[int] = mapped_column(SmallInteger, default=1, server_default=text("1"),
                                          nullable=False)

    __table_args__ = (
        Index("ux_deep_jobs_idempotency", "project_id", "idempotency_key", unique=True,
              postgresql_where=text("idempotency_key IS NOT NULL"),
              sqlite_where=text("idempotency_key IS NOT NULL")),
        Index("ix_deep_jobs_trace", "project_id", "trace_id",
              postgresql_where=text("trace_id IS NOT NULL"),
              sqlite_where=text("trace_id IS NOT NULL")),
    )


class AgentLoginStatusRow(Base):
    """Login health of one subscription worker, as its own CLI reports it (migration 027,
    docs/subscription-logins.md). Written only by that worker."""
    __tablename__ = "agent_login_status"

    provider: Mapped[str] = mapped_column(String(32), primary_key=True)
    account_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    logged_in: Mapped[bool] = mapped_column(Boolean, nullable=False)
    email: Mapped[str | None] = mapped_column(String(320))
    plan: Mapped[str | None] = mapped_column(String(64))
    detail: Mapped[str | None] = mapped_column(String(200))
    checked_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    changed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class AgentLoginSessionRow(Base):
    """A dashboard-started re-login, carried out by the account's own worker (migration 027)."""
    __tablename__ = "agent_login_sessions"

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    account_id: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(20), nullable=False)
    verify_url: Mapped[str | None] = mapped_column(Text)
    user_code: Mapped[str | None] = mapped_column(String(64))
    public_key: Mapped[str | None] = mapped_column(Text)
    code_sealed: Mapped[str | None] = mapped_column(Text)
    message: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    __table_args__ = (Index("ix_agent_login_sessions_account", "provider", "account_id", "state"),)


class AgentRunRow(Base):
    """Agent-run side record (migration 017): one row per `agent:*` deep_jobs row.

    The queue row owns status/result/retention; this row owns what only an
    agent run has (see docs/agent-runs.md)."""
    __tablename__ = "agent_runs"

    run_id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"),
        ForeignKey("deep_jobs.id", ondelete="CASCADE"), primary_key=True,
    )
    project_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    capability: Mapped[str] = mapped_column(String(30), nullable=False)
    task_id: Mapped[str] = mapped_column(String(128), nullable=False)
    account_id: Mapped[str] = mapped_column(String(64), nullable=False)
    session_id: Mapped[str | None] = mapped_column(String(128))   # CLI session, set from the first event
    resume_session_id: Mapped[str | None] = mapped_column(String(128))
    idempotency_key: Mapped[str | None] = mapped_column(String(128))
    workspace: Mapped[str | None] = mapped_column(Text)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    last_event_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_seq: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    outcome: Mapped[str | None] = mapped_column(String(20))  # completed|failed|cancelled|timed_out
    model: Mapped[str | None] = mapped_column(String(128))   # EXACT requested id, never substituted
    # Subscription usage is kept apart from API billing (never written to usage_log):
    # tokens/turns as the CLI reported; cost_usd stays NULL unless a cost is confirmed.
    billing_mode: Mapped[str | None] = mapped_column(String(16))
    usage_source: Mapped[str | None] = mapped_column(String(24))
    usage_input_tokens: Mapped[int | None] = mapped_column(Integer)
    usage_output_tokens: Mapped[int | None] = mapped_column(Integer)
    usage_cache_read_tokens: Mapped[int | None] = mapped_column(Integer)
    usage_turns: Mapped[int | None] = mapped_column(Integer)
    cost_usd: Mapped[float | None] = mapped_column(Float)
    quota_waits: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class AgentSessionLeaseRow(Base):
    """Lease on one CLI session (migration 018): at most one live run per (account, session)."""
    __tablename__ = "agent_session_leases"

    account_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    run_id: Mapped[int] = mapped_column(BigInteger, nullable=False)   # holder
    lease_until: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    heartbeat_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    # Fence token: +1 on every acquisition; a run's writes must carry the current one.
    fence: Mapped[int] = mapped_column(BigInteger, default=1, nullable=False)


class AgentRunEventRow(Base):
    """One typed event of an agent run (agent/events.py), ordered by seq."""
    __tablename__ = "agent_run_events"

    run_id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"),
        ForeignKey("deep_jobs.id", ondelete="CASCADE"), primary_key=True,
    )
    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    ts: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    type: Mapped[str] = mapped_column(String(32), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)


class DeepJobFileRow(Base):
    """Raw bytes of one file a finished agent job produced (migration 025). The job's
    result_meta.files[idx] keeps the metadata and a `content_ref`; the bytes live here, not as
    base64 inside result_meta. Deleted with the job (retention) through the FK."""
    __tablename__ = "deep_job_files"

    job_id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"),
        ForeignKey("deep_jobs.id", ondelete="CASCADE"), primary_key=True,
    )
    idx: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    mime: Mapped[str] = mapped_column(String(127), nullable=False)
    size: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime)
    data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)


class CompareRequestRow(Base):
    """One prompt submitted on the public /compare page (migration 021)."""
    __tablename__ = "compare_requests"

    id: Mapped[int] = mapped_column(PkBigInt, primary_key=True, autoincrement=True)
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    browser_id: Mapped[str] = mapped_column(String(64), nullable=False)
    client_ip: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)


class CompareResultRow(Base):
    """One model's answer to a compare request (migration 021)."""
    __tablename__ = "compare_results"

    id: Mapped[int] = mapped_column(PkBigInt, primary_key=True, autoincrement=True)
    request_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("compare_requests.id", ondelete="CASCADE"), nullable=False)
    model_id: Mapped[str] = mapped_column(String(200), nullable=False)
    capability: Mapped[str] = mapped_column(String(30), nullable=False)
    intelligence_index: Mapped[float | None] = mapped_column(Float)
    job_id: Mapped[int | None] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(20), default="pending", nullable=False)
    answer: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    model_served: Mapped[str | None] = mapped_column(String(200))
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    # Usage from the job's result_meta (migration 022); NULL = Broker reported nothing.
    tokens_in: Mapped[int | None] = mapped_column(Integer)
    tokens_out: Mapped[int | None] = mapped_column(Integer)
    cost_usd: Mapped[float | None] = mapped_column(Float)
    finish_reason: Mapped[str | None] = mapped_column(String(32))
    billing_type: Mapped[str | None] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime)

    __table_args__ = (Index("ix_compare_results_request", "request_id"),)
