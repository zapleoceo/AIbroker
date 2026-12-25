"""Stored login health of every subscription worker, and the verdict shown to the owner.

A worker writes only its own row (record_status). The dashboard and the monitor read all rows
(account_logins) and judge each account the same way (verdict), so the page and the Telegram
alert can never disagree. docs/subscription-logins.md.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select

from aibroker.agent.account_choices import CAPABILITY_PROVIDER, login_choices
from aibroker.agent.accounts import ACCOUNT_DOWN_CODES, QUOTA_LOOKBACK
from aibroker.agent.job_status import STATUS_ERROR, error_code
from aibroker.agent.login_identity import APP_LABEL, LoginReport, display_name
from aibroker.agent.quota_reading import current_reading
from aibroker.db import get_session
from aibroker.db.models import AgentLoginStatusRow, AgentRunEventRow, AgentRunRow
from aibroker.providers.subscription_families import subscription_family

# The worker probes every AGENT_LOGIN_PROBE_S (5 min); four missed probes = the worker is silent.
STALE_AFTER = timedelta(minutes=20)
MODEL_DISCOVERY_TTL = timedelta(hours=36)

LISTING_KEY = "listing"        # model_discovery: what the CLI offers, apart from the route proof

# model_discovery: since when the CLI has named its mailbox without a gap; null while it does not.
# Absent = since changed_at.
MAILBOX_KEY = "mailbox_since"

OK, LOGGED_OUT, BROKEN, STALE, UNKNOWN = "ok", "logged_out", "broken", "stale", "unknown"
DOWN_STATES = frozenset({LOGGED_OUT, BROKEN})


@dataclass(frozen=True)
class ModelEvidence:
    """Safe fields of one current same-account model proof."""

    model_id: str
    kind: str
    verified_at: datetime


@dataclass(frozen=True)
class ModelListing:
    """Models the account's CLI offers. `checked_at` is naive UTC. Not a proof that one answers."""

    models: tuple[str, ...]
    checked_at: datetime


@dataclass(frozen=True)
class AccountLogin:
    provider: str
    account_id: str
    name: str
    app: str
    email: str | None
    plan: str | None
    state: str
    reason: str
    checked_at: datetime | None
    model_evidence: ModelEvidence | None = None
    model_listing: ModelListing | None = None
    identity_since: datetime | None = None      # naive UTC; None = whose login it is, is unknown
    subject: str | None = None      # equal for two logins of one real subscription; never shown

    @property
    def key(self) -> str:
        return f"{self.provider}/{self.account_id}"


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def verdict(row: AgentLoginStatusRow | None, down_at: datetime | None,
            ok_at: datetime | None, now: datetime) -> tuple[str, str]:
    """(state, reason). `down_at`: latest run that failed because the LOGIN cannot serve
    (ACCOUNT_DOWN_CODES); it marks the account broken only if it is newer than both the last
    successful run and the moment the login last changed (a fresh sign-in clears it)."""
    if row is None:
        return UNKNOWN, "no report from the worker yet"
    if now - row.checked_at > STALE_AFTER:
        return STALE, "the worker has not reported its login since this time"
    if not row.logged_in:
        return LOGGED_OUT, row.detail or "not logged in"
    if down_at is not None and down_at > row.changed_at and (ok_at is None or down_at > ok_at):
        return BROKEN, "logged in, but runs fail: the login cannot serve (auth refresh / access)"
    return OK, ""


def _model_evidence(row: AgentLoginStatusRow, now: datetime) -> ModelEvidence | None:
    if (not row.logged_in or not isinstance(row.model_discovery, dict)
            or now - row.checked_at > STALE_AFTER):
        return None
    proof = row.model_discovery.get("proof")
    candidates = row.model_discovery.get("candidates")
    expected = {"codex-sub": ("configured_and_completed", "terra"),
                "claude-sub": ("response", "haiku")}.get(row.provider)
    if not isinstance(proof, dict) or not isinstance(candidates, list) or expected is None:
        return None
    kind, family_name = expected
    model, stamped = proof.get("model"), proof.get("verified_at")
    if (proof.get("account") != row.account_id or proof.get("billing") != "subscription"
            or proof.get("kind") != kind or not isinstance(model, str) or not isinstance(stamped, str)
            or model.partition("/")[2] not in candidates):
        return None
    family = subscription_family(model)
    if not family or family[0] != f"family:{row.provider}/{family_name}":
        return None
    try:
        verified_at = datetime.fromisoformat(stamped)
    except ValueError:
        return None
    if verified_at.tzinfo is None and row.changed_at <= verified_at <= now and now - verified_at < MODEL_DISCOVERY_TTL:
        return ModelEvidence(model, kind, verified_at.replace(tzinfo=UTC))
    return None


def stored_listing(row: AgentLoginStatusRow) -> ModelListing | None:
    """The last model list of the current sign-in, whatever its age: the date goes with it."""
    raw = row.model_discovery.get(LISTING_KEY) if isinstance(row.model_discovery, dict) else None
    models = raw.get("models") if isinstance(raw, dict) else None
    if not isinstance(models, list) or not all(isinstance(m, str) for m in models):
        return None
    try:
        checked_at = datetime.fromisoformat(raw.get("checked_at") or "")
    except (TypeError, ValueError):
        return None
    if checked_at.tzinfo is not None or checked_at < row.changed_at:
        return None
    return ModelListing(tuple(models), checked_at)


def identity_since(row: AgentLoginStatusRow) -> datetime | None:
    """Since when this login is known to be the same mailbox. Older runs belong to nobody known."""
    if not row.logged_in or row.email is None:
        return None
    stored = row.model_discovery if isinstance(row.model_discovery, dict) else {}
    if MAILBOX_KEY not in stored:
        return row.changed_at
    raw = stored[MAILBOX_KEY]
    return max(row.changed_at, datetime.fromisoformat(raw)) if isinstance(raw, str) else None


def _mailbox_mark(row: AgentLoginStatusRow, report: LoginReport, now: datetime,
                  moved: bool) -> dict[str, Any]:
    """The MAILBOX_KEY entry after this report; {} = none needed. A CLI that never names a
    mailbox gets the same null every time."""
    if not report.logged_in:
        return {}
    if report.email is None:
        return {MAILBOX_KEY: None}
    stored = row.model_discovery if isinstance(row.model_discovery, dict) else {}
    if moved or MAILBOX_KEY not in stored:
        return {}
    return {MAILBOX_KEY: stored[MAILBOX_KEY] or now.isoformat()}


def current_model_proof(row: AgentLoginStatusRow, now: datetime) -> str | None:
    """Exact ID from the current login's completed-turn evidence, if available."""
    evidence = _model_evidence(row, now)
    return evidence.model_id if evidence else None


async def record_status(provider: str, account_id: str, report: LoginReport,
                        now: datetime | None = None, *, new_login: bool = False,
                        signed_in: bool = False) -> None:
    """Upsert this worker's row. The last known mailbox survives a logout (a logged-out CLI
    reports none). changed_at is the start of the current identity: it moves when logged_in
    flips, when a console sign-in succeeded (`signed_in`; a cancelled one leaves the old login in
    place) and when the CLI names another mailbox. A probe that could not ask the CLI
    (`report.failed`) writes nothing: the row ages into "stale", never "logged out"."""
    if report.failed:
        return
    now = now or _now()
    async with get_session() as s:
        row = await s.get(AgentLoginStatusRow, (provider, account_id), with_for_update=True)
        if row is None:
            s.add(AgentLoginStatusRow(
                provider=provider, account_id=account_id, logged_in=report.logged_in,
                email=report.email, plan=report.plan, detail=report.detail,
                checked_at=now, changed_at=now))
            return
        moved = (row.logged_in != report.logged_in or signed_in
                 or (report.email is not None and row.email != report.email))
        mark = _mailbox_mark(row, report, now, moved)
        if moved:
            row.changed_at = now
        if new_login or moved or (report.plan is not None and row.plan != report.plan):
            row.model_discovery = row.model_discovery_at = None
            row.quota_reading = None
        kept = {k: v for k, v in (row.model_discovery or {}).items() if k != MAILBOX_KEY}
        if (row.model_discovery or {}) != kept | mark:
            row.model_discovery = kept | mark or None
        row.logged_in = report.logged_in
        row.email = report.email or row.email
        row.plan = report.plan or row.plan
        row.detail = report.detail
        row.checked_at = now


async def _last_run_marks(since: datetime) -> tuple[dict[tuple[str, str], datetime],
                                                    dict[tuple[str, str], datetime]]:
    """({(provider, account): last account-down failure}, {...: last completed run})."""
    down: dict[tuple[str, str], datetime] = {}
    async with get_session() as s:
        failed = (await s.execute(
            select(AgentRunRow.capability, AgentRunRow.account_id, AgentRunEventRow.ts,
                   AgentRunEventRow.payload)
            .join(AgentRunEventRow, AgentRunEventRow.run_id == AgentRunRow.run_id)
            .where(AgentRunEventRow.type == "run.failed", AgentRunEventRow.ts >= since))).all()
        done = (await s.execute(
            select(AgentRunRow.capability, AgentRunRow.account_id, func.max(AgentRunEventRow.ts))
            .join(AgentRunEventRow, AgentRunEventRow.run_id == AgentRunRow.run_id)
            .where(AgentRunEventRow.type == "run.completed", AgentRunEventRow.ts >= since)
            .group_by(AgentRunRow.capability, AgentRunRow.account_id))).all()
    for cap, account, ts, payload in failed:
        payload = payload or {}
        code = error_code(STATUS_ERROR, payload.get("error_class"), payload.get("message"))
        key = (CAPABILITY_PROVIDER.get(cap, cap), account)
        if code in ACCOUNT_DOWN_CODES and (key not in down or ts > down[key]):
            down[key] = ts
    ok = {(CAPABILITY_PROVIDER.get(cap, cap), account): ts for cap, account, ts in done}
    return down, ok


async def account_logins(now: datetime | None = None) -> list[AccountLogin]:
    """Every subscription account with a sign-in card (login_choices), judged by verdict()."""
    now = now or _now()
    async with get_session() as s:
        rows = {(r.provider, r.account_id): r
                for r in (await s.execute(select(AgentLoginStatusRow))).scalars().all()}
    down, ok = await _last_run_marks(now - QUOTA_LOOKBACK)
    out = []
    for choice in login_choices():
        key = (choice.provider, choice.account_id)
        row = rows.get(key)
        state, reason = verdict(row, down.get(key), ok.get(key), now)
        email = row.email if row else None
        quota = current_reading(row, now) if row is not None and row.logged_in else None
        out.append(AccountLogin(
            provider=choice.provider, account_id=choice.account_id,
            name=display_name(choice.provider, email, choice.account_id),
            app=APP_LABEL.get(choice.provider, choice.provider), email=email,
            plan=row.plan if row else None, state=state, reason=reason,
            checked_at=row.checked_at if row else None,
            model_evidence=_model_evidence(row, now) if row is not None and state == OK else None,
            model_listing=stored_listing(row) if row is not None and row.logged_in else None,
            identity_since=identity_since(row) if row is not None else None,
            subject=quota.subject if quota else None))
    return out


async def known_email(provider: str, account_id: str) -> str | None:
    """The last mailbox this login reported, to pre-fill the next sign-in page."""
    async with get_session() as s:
        row = await s.get(AgentLoginStatusRow, (provider, account_id))
        return row.email if row else None
