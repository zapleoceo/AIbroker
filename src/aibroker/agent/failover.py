"""Quota failover between subscription providers (owner decision 2026-12-18): "whoever has quota
takes the job". A queued /v1/jobs subscription run whose account is parked on a usage limit moves,
before it starts again, to a compatible model of the OTHER subscription provider whose account
has quota now (codex-sub <-> claude-sub). docs/agent-runs.md "Quota failover".

Setting AGENT_QUOTA_FAILOVER (JSON, "{}" = off; by default every project moves codex-sub to Claude Sonnet):
    {"21": {"codex-sub": "claude-sub/claude-haiku-5-5", "claude-sub": "codex-sub/gpt-6.1-sol"},
     "*":  {"codex-sub": "claude-sub/claude-sonnet-5-5"}}
A project's own entry replaces "*" entirely. Each value is the exact subscription model the run
moves to when the key provider is out of quota.

Which runs move (all must hold; anything else stays where the client put it):
- a /v1/jobs subscription job (`client_job`), not subscription-first (that one already falls back
  to the API walk) and not pinned with `strict_provider: true`. Runs created through
  /v1/agent/runs are ALWAYS strict: that contract names the exact capability, account and model;
- still `pending` (never `running`), no cancel asked, no session resume asked by the client, and
  the previous attempts did no work: only lifecycle events (started, attested, session, quota
  wait, model / usage reports), no text, tool call, file change or client tool;
- its account is paused (quota wait or account-down pause) for at least FAILOVER_MIN_PAUSE_S more;
- the target model is verified, its route enabled, the project's agent policy allows it with the
  picked account, client tools / image input / the Codex billing gate are accepted there, and a
  `no_shell` job only moves to Codex (the only adapter that runs without command tools);
- an account of the target provider is free now: listed by the project policy, not excluded, paid
  continuation confirmed off for it, no
  quota or account-down pause, and PROVEN able to serve: its worker reports the login OK, or, with
  login probes off (AGENT_LOGIN_ENABLED=false), a run completed on it within POOL_PROOF_WINDOW;
- the run has moved fewer than MAX_HOPS times.

The move is one transaction that locks the queue row and the run row (FOR UPDATE) and re-checks,
on the locked data, the run version seen by the sweep (agent_runs.last_seq + deep_jobs.retry_count),
the cancel flags, the pin rules and "did no work"; anything changed (e.g. a worker claimed the run,
emitted text and parked it again on the same capability) aborts the move. A worker claim and the
move can never both win: exactly one executor runs the job. It is recorded
in `request.failover`, as a `run.failover` event and in the audit log, and the job poll / dashboard
show it. Runs in the LLM dispatcher (owner DB role); the agent workers' role cannot rewrite a
run's capability, account or model.
"""
from __future__ import annotations

import functools
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from aibroker.agent.accounts import (
    excluded_accounts,
    quota_resets,
    stamp_pool,
    unfinished_runs,
)
from aibroker.agent.billing import paid_continuation_flag, paid_continuation_refusal
from aibroker.agent.constants import AGENT_CAPABILITIES, project_allowed
from aibroker.agent.events import RunFailover
from aibroker.agent.login_status import OK, verdict
from aibroker.agent.policy import policy_for, policy_violation
from aibroker.agent.rpc import wake_worker
from aibroker.config import Settings, get_settings
from aibroker.db import get_session
from aibroker.db.models import AgentLoginStatusRow, AgentRunEventRow, AgentRunRow, DeepJobRow
from aibroker.providers.subscriptions import (
    PROVIDERS,
    subscription_model,
    subscription_model_verified,
    subscription_tools_accepted,
)
from aibroker.telemetry import audit

log = logging.getLogger(__name__)

# A pause that ends sooner than this is waited out on the same account.
FAILOVER_MIN_PAUSE_S = 60.0
MAX_HOPS = 2
# With login probes off, a target account counts as able to serve only after a run completed on it
# within this window.
POOL_PROOF_WINDOW = timedelta(hours=6)
# Candidates looked at per sweep (oldest first within priority).
SCAN_LIMIT = 200
# Events an attempt may have left and still count as "did no work".
LIFECYCLE_EVENTS = frozenset({"run.started", "billing.attested", "session.assigned",
                              "run.waiting_quota", "model.observed", "model.rerouted", "usage",
                              "run.failover", "run.quota_recovered"})
Reason = Literal["quota_wait", "primary_paused"]
_CAPABILITY_PROVIDER = {cap: provider for provider, cap in PROVIDERS.items()}


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


@functools.lru_cache(maxsize=4)
def _parse(raw: str) -> dict[str, dict[str, str]]:
    """Parsed AGENT_QUOTA_FAILOVER ("default" = the default of Settings); malformed = off (one error log)."""
    if raw == "default":
        raw = Settings.model_fields["AGENT_QUOTA_FAILOVER"].default
    try:
        table = json.loads(raw or "{}")
        if not isinstance(table, dict):
            raise ValueError("top level must be an object")
        out: dict[str, dict[str, str]] = {}
        for key, entry in table.items():
            if not (key == "*" or str(key).isdigit()) or not isinstance(entry, dict):
                raise ValueError(f"bad entry {key!r}")
            for provider, model in entry.items():
                if provider not in PROVIDERS or not isinstance(model, str) or "/" not in model:
                    raise ValueError(f"bad target in {key!r}")
            out[str(key)] = dict(entry)
        return out
    except ValueError as exc:
        log.error("AGENT_QUOTA_FAILOVER is malformed (%s): quota failover off", exc)
        return {}


def target_model(project_id: int, provider: str) -> str | None:
    """The subscription model a run of `provider` moves to for this project, or None."""
    table = _parse(get_settings().AGENT_QUOTA_FAILOVER)
    entry = table.get(str(project_id), table.get("*")) or {}
    target = entry.get(provider)
    if target is None or target.partition("/")[0] == provider:
        return None
    return target


def strict_reason(job: DeepJobRow, run: AgentRunRow) -> str | None:
    """Why this run is pinned to its provider (None: it may move)."""
    req = job.request or {}
    client = req.get("client_job")
    if not isinstance(client, dict):
        return "agent API run (exact capability, account and model)"
    if client.get("subscription_first"):
        return "subscription-first run (falls back to the API walk)"
    if client.get("strict_provider"):
        return "client pinned the provider (strict_provider)"
    if req.get("session_id"):
        return "client asked to resume a session"
    if len((req.get("failover") or {}).get("hops") or []) >= MAX_HOPS:
        return "moved too often"
    meta = job.result_meta or {}
    if meta.get("client_tool") or meta.get("client_tool_history"):
        return "client tool already called"
    if job.cancel_requested or run.cancel_requested:
        return "cancel requested"
    return None


def compatibility_problem(job: DeepJobRow, target: str) -> str | None:
    """Why the run cannot be served by the `target` subscription model (None: it can)."""
    spec = subscription_model(target)
    if spec is None:
        return f"{target} is not a subscription catalog model"
    if not subscription_model_verified(target):
        return f"{target} is not verified"
    if spec.provider == "codex-sub":
        s = get_settings()
        if not s.AGENT_SUBSCRIPTION_CODEX_ENABLED:
            return "codex subscription route is not enabled"
        req = job.request or {}
        if paid_continuation_refusal(str(req.get("run_mode", "autonomous")),
                                     bool(req.get("accept_paid_continuation_risk", False)),
                                     s.AGENT_CODEX_PAID_CONTINUATION_VERIFIED_OFF):
            return "billing gate: codex paid continuation not verified off"
    client = (job.request or {}).get("client_job") or {}
    listed = client.get("subscription_models")
    if listed is not None and target not in listed:
        return f"{target} is not in the client's subscription_models"
    if client.get("no_shell") and spec.provider != "codex-sub":
        # only the Codex adapter can run without command tools: the client forbade a shell
        return f"no_shell is not enforced on {spec.provider}"
    if client.get("tools") and not subscription_tools_accepted(target, job.project_id):
        return f"client tools are not accepted on {target}"
    if (job.request or {}).get("attachments") and "vision" not in spec.capabilities:
        return f"image input is not verified on {target}"
    return None


async def _did_work(s: AsyncSession, run_id: int) -> bool:
    """True when an earlier attempt left anything but lifecycle events (read in `s`)."""
    found = (await s.execute(
        select(AgentRunEventRow.seq).where(
            AgentRunEventRow.run_id == run_id,
            AgentRunEventRow.type.not_in(LIFECYCLE_EVENTS)).limit(1))).first()
    return found is not None


async def _did_work_now(run_id: int) -> bool:
    async with get_session() as s:
        return await _did_work(s, run_id)


def _changed(job: DeepJobRow, run: AgentRunRow, locked: DeepJobRow | None,
             row: AgentRunRow | None) -> str | None:
    """What changed between the sweep's snapshot and the locked rows (None: nothing).
    The run version is (last_seq, retry_count): every event (a start, text, a tool call, a quota
    park) bumps last_seq, every requeue before a start bumps retry_count, so a claim that ran
    and came back to `pending` on the same capability never looks unchanged."""
    if locked is None or row is None:
        return "row gone or locked by a claim"
    if locked.status != "pending" or locked.started_at is not None:
        return f"queue row is {locked.status}"
    if locked.cancel_requested or row.cancel_requested:
        return "cancel requested"
    if (locked.capability, row.capability, row.account_id) != (job.capability, run.capability,
                                                               run.account_id):
        return "route changed"
    if row.outcome is not None:
        return f"run ended ({row.outcome})"
    if (row.last_seq, locked.retry_count) != (run.last_seq, job.retry_count):
        return "run version changed"
    return None


@dataclass
class _State:
    """Per-sweep cache of account pauses and logins."""
    now: datetime
    paused: dict[tuple[str, str], datetime | None]
    login_ok: dict[tuple[str, str], bool]

    async def pause_end(self, account: str, capability: str) -> datetime | None:
        key = (account, capability)
        if key not in self.paused:
            self.paused[key] = (await quota_resets([account], capability, self.now)).get(account)
        return self.paused[key]

    async def login_ready(self, provider: str, account: str) -> bool:
        """The target account is PROVEN able to serve: its worker reports the login OK. With
        login probes off (AGENT_LOGIN_ENABLED=false) nothing reports it, so a run completed on
        that account within POOL_PROOF_WINDOW is required instead; without either, no move."""
        key = (provider, account)
        if key not in self.login_ok:
            if get_settings().AGENT_LOGIN_ENABLED:
                async with get_session() as s:
                    row = await s.get(AgentLoginStatusRow, (provider, account))
                self.login_ok[key] = verdict(row, None, None, self.now)[0] == OK
            else:
                self.login_ok[key] = await _recent_success(PROVIDERS[provider], account, self.now)
                if not self.login_ok[key]:
                    log.info("quota failover: %s/%s not used as a target (login probes off and "
                             "no completed run within %s)", provider, account, POOL_PROOF_WINDOW)
        return self.login_ok[key]


async def _recent_success(capability: str, account: str, now: datetime) -> bool:
    """A run of this capability completed on this account within POOL_PROOF_WINDOW."""
    async with get_session() as s:
        found = (await s.execute(
            select(AgentRunEventRow.seq)
            .join(AgentRunRow, AgentRunRow.run_id == AgentRunEventRow.run_id)
            .where(AgentRunRow.account_id == account, AgentRunRow.capability == capability,
                   AgentRunEventRow.type == "run.completed",
                   AgentRunEventRow.ts >= now - POOL_PROOF_WINDOW).limit(1))).first()
    return found is not None


async def _free_account(job: DeepJobRow, target: str, cli_model: str, st: _State) -> str | None:
    """The least-loaded account of the target provider that may serve this project now."""
    spec = subscription_model(target)
    if spec is None:
        return None
    capability, project_id, req = PROVIDERS[spec.provider], job.project_id, job.request or {}
    policy = policy_for(project_id)
    if policy is None:
        return None
    excluded = excluded_accounts()
    free = []
    for account in policy.ordered_accounts(capability):
        if account in excluded or policy_violation(project_id, cli_model, account, capability):
            continue
        # the worker of that login would end the run instead of serving it: leave it waiting
        if paid_continuation_refusal(str(req.get("run_mode", "autonomous")),
                                     bool(req.get("accept_paid_continuation_risk", False)),
                                     getattr(get_settings(), paid_continuation_flag(spec.provider, account))):
            continue
        if await st.pause_end(account, capability) is not None:
            continue
        if not await st.login_ready(spec.provider, account):
            continue
        free.append(account)
    if not free:
        return None
    load = await unfinished_runs(free, capability)
    return min(free, key=lambda a: (load.get(a, 0), free.index(a)))


async def _move(job: DeepJobRow, run: AgentRunRow, target: str, account: str, reason: Reason,
                paused_until: datetime | None, now: datetime) -> bool:
    """Move the run onto the target route -> False when anything changed since the sweep read it.
    One transaction: lock the queue row and the run row (FOR UPDATE; a row a worker is claiming
    right now is skipped), re-check the run version, the cancel flags, the pin rules and "did no
    work" on the LOCKED data, and only then rewrite both rows from that fresh state."""
    spec = subscription_model(target)
    assert spec is not None
    to_cap = PROVIDERS[spec.provider]
    cli_model = target.split("/", 1)[1]
    try:
        async with get_session() as s:
            locked = (await s.execute(
                select(DeepJobRow).where(DeepJobRow.id == job.id)
                .with_for_update(skip_locked=True))).scalar_one_or_none()
            row = (await s.execute(
                select(AgentRunRow).where(AgentRunRow.run_id == job.id)
                .with_for_update())).scalar_one_or_none() if locked is not None else None
            problem = _changed(job, run, locked, row)
            if problem is None:
                assert locked is not None and row is not None
                problem = strict_reason(locked, row)
            if problem is None and await _did_work(s, job.id):
                problem = "an earlier attempt did work"
            if problem is not None:
                log.info("job %d: quota failover aborted (%s)", job.id, problem)
                await s.rollback()
                return False
            assert locked is not None and row is not None
            req = dict(locked.request or {})
            client = dict(req.get("client_job") or {})
            prior = dict(req.get("failover") or {})
            hop = {"from_capability": locked.capability, "from_provider": client.get("provider"),
                   "from_account_id": row.account_id, "from_model": client.get("model"),
                   "to_capability": to_cap, "to_provider": spec.provider, "to_account_id": account,
                   "to_model": target, "reason": reason, "at": now.isoformat() + "Z",
                   "paused_until": paused_until.isoformat() + "Z" if paused_until else None}
            record = {**hop, "original_model": prior.get("original_model") or client.get("model"),
                      "hops": [*(prior.get("hops") or []), hop]}
            from_cap, from_account, seq = row.capability, row.account_id, row.last_seq + 1
            # the run's older quota / failure events keep the pool they happened on (#12835)
            await stamp_pool(s, row)
            # Written as compare-and-set UPDATEs on the version just checked: on Postgres the row
            # locks already make them unconditional, on a database without row locks (SQLite in
            # tests) they are the arbiter; the (run_id, seq) key of the event is the last one.
            job_set = await s.execute(
                update(DeepJobRow)
                .where(DeepJobRow.id == job.id, DeepJobRow.status == "pending",
                       DeepJobRow.started_at.is_(None), DeepJobRow.capability == from_cap,
                       DeepJobRow.retry_count == locked.retry_count,
                       DeepJobRow.cancel_requested.is_(False))
                .values(capability=to_cap, run_after=now,
                        request={**req, "account_id": account, "model": cli_model, "session_id": None,
                                 "client_job": {**client, "provider": spec.provider, "model": target},
                                 "failover": record},
                        result_meta={k: v for k, v in (locked.result_meta or {}).items()
                                     if k not in ("model_observations", "observations_truncated",
                                                  "pending_reason")})
                .execution_options(synchronize_session=False))
            run_set = await s.execute(
                update(AgentRunRow)
                .where(AgentRunRow.run_id == job.id, AgentRunRow.last_seq == seq - 1,
                       AgentRunRow.capability == from_cap, AgentRunRow.account_id == from_account,
                       AgentRunRow.outcome.is_(None), AgentRunRow.cancel_requested.is_(False))
                .values(capability=to_cap, account_id=account, model=cli_model, session_id=None,
                        resume_session_id=None, quota_waits=0, last_seq=seq, last_event_at=now)
                .execution_options(synchronize_session=False))
            if not getattr(job_set, "rowcount", 0) or not getattr(run_set, "rowcount", 0):
                log.info("job %d: quota failover aborted (changed while moving)", job.id)
                await s.rollback()
                return False
            s.add(AgentRunEventRow(
                run_id=job.id, seq=seq, ts=now, type="run.failover",
                payload=RunFailover(
                    from_capability=from_cap, from_account_id=from_account,
                    from_model=str(client.get("model") or ""), to_capability=to_cap,
                    to_account_id=account, to_model=target, reason=reason,
                    paused_until=hop["paused_until"]).model_dump(mode="json")))
    except IntegrityError:          # another mover wrote this seq first: it won
        log.info("job %d: quota failover aborted (moved concurrently)", job.id)
        return False
    return True


async def failover_waiting_runs(now: datetime | None = None) -> int:
    """One sweep: move every eligible queued run off a paused provider -> how many moved."""
    if not _parse(get_settings().AGENT_QUOTA_FAILOVER):
        return 0
    now = now or _now()
    async with get_session() as s:
        rows = (await s.execute(
            select(DeepJobRow, AgentRunRow)
            .join(AgentRunRow, AgentRunRow.run_id == DeepJobRow.id)
            .where(DeepJobRow.status == "pending", DeepJobRow.capability.in_(AGENT_CAPABILITIES),
                   DeepJobRow.cancel_requested.is_(False), AgentRunRow.outcome.is_(None))
            .order_by(DeepJobRow.priority, DeepJobRow.created_at).limit(SCAN_LIMIT))).all()
    st = _State(now=now, paused={}, login_ok={})
    moved = 0
    for job, run in rows:
        provider = _CAPABILITY_PROVIDER.get(job.capability)
        target = target_model(job.project_id, provider) if provider else None
        if target is None or strict_reason(job, run) is not None:
            continue
        paused_until = await st.pause_end(run.account_id, job.capability)
        if paused_until is None or paused_until < now + timedelta(seconds=FAILOVER_MIN_PAUSE_S):
            continue                       # the primary has quota (or will in a moment)
        if not project_allowed(job.project_id):
            continue
        if problem := compatibility_problem(job, target):
            log.info("job %d: quota failover to %s skipped (%s)", job.id, target, problem)
            continue
        if await _did_work_now(job.id):
            continue
        account = await _free_account(job, target, target.split("/", 1)[1], st)
        if account is None:
            continue                       # nobody on the other side has quota either
        reason: Reason = "quota_wait" if run.quota_waits else "primary_paused"
        if not await _move(job, run, target, account, reason, paused_until, now):
            continue                       # claimed, cancelled or moved meanwhile
        moved += 1
        log.warning("job %d: %s/%s paused until %sZ - quota failover to %s (account %s)",
                    job.id, provider, run.account_id, paused_until.isoformat(), target, account)
        await audit(actor="system:quota_failover", action="agent_quota_failover",
                    target=f"job:{job.id}",
                    metadata={"from": f"{provider}/{run.account_id}", "to": f"{target}@{account}",
                              "reason": reason})
        await wake_worker(PROVIDERS[target.partition("/")[0]], job.id)
    return moved
