"""Owner console access to the subscription workers' existing sign-in flow."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Path, Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from aibroker.agent import login_sessions as ls
from aibroker.agent.account_choices import OPENCODE, login_choices
from aibroker.agent.login_identity import parse_login_url
from aibroker.agent.login_status import (
    LOGGED_OUT,
    OK,
    AccountLogin,
    ModelEvidence,
    account_logins,
)
from aibroker.agent.model_listing import listing_current
from aibroker.agent.model_runs import account_run_proofs
from aibroker.agent.opencode_box import clean_code, clean_link
from aibroker.agent.opencode_login import sign_out
from aibroker.auth import client_ip
from aibroker.config import get_settings
from aibroker.db.models import AgentLoginSessionRow
from aibroker.providers.subscription_families import served_as
from aibroker.providers.subscriptions import subscription_models, verified_subscription_ids
from aibroker.routes.management import _require
from aibroker.routes.management_secret import SecretManagementRoute
from aibroker.telemetry import audit
from aibroker.telemetry.management_actor import management_actor

router = APIRouter(prefix="/management/subscriptions", include_in_schema=False,
                   dependencies=[_require("subscriptions:manage")], route_class=SecretManagementRoute)
SessionId = Annotated[int, Path(gt=0, le=2**63 - 1)]
_MESSAGES = {
    ls.REQUESTED: "Waiting for the subscription worker",
    ls.STARTING: "The worker is starting sign-in",
    ls.AWAITING: "Waiting for your sign-in code",
    ls.CODE_SUBMITTED: "The worker received your code",
    ls.VERIFYING: "The worker is checking your sign-in",
    ls.DONE: "Signed in",
    ls.FAILED: "Sign-in failed",
    ls.EXPIRED: "Sign-in timed out",
    ls.CANCELLED: "Sign-in cancelled",
}

CONSOLE_URL = "https://opencode.ai/console"
_OPENCODE_NOTICE = (
    "Before signing in, open the OpenCode Console: turn off Use balance on the Go subscription page and "
    "set a $0 budget. The budget also stops every other paid call of the workspace.")


class LoginPanel(BaseModel):
    id: int
    state: str
    active: bool
    polling: bool
    wants_code: bool
    auth_url: str | None
    user_code: str | None = None        # to confirm on the auth_url page; nothing is pasted back
    expires_at: datetime | None
    message: str
    updated_at: datetime


class ListedModel(BaseModel):
    """A model this account's CLI offers. `catalog` is the Broker-wide status; only `proven_at`
    says that this very account has answered with the model."""
    id: str
    catalog: Literal["verified", "unverified", "absent"]
    proven_at: datetime | None


class AccountModels(BaseModel):
    checked_at: datetime
    current: bool               # false: only the last known list, not what is available now
    models: list[ListedModel]
    missing: list[str]          # catalog models this account's CLI does not offer


class SubscriptionAccount(BaseModel):
    provider: str
    account_id: str
    name: str
    app: str
    email: str | None
    plan: str | None
    state: str
    reason: str
    checked_at: datetime | None
    login: LoginPanel | None
    model_evidence: ModelEvidence | None = None
    account_models: AccountModels | None = None
    # Other accounts of this provider that are the same real subscription, so they spend the same
    # limits. Null: whose subscription this login is, is unknown.
    shares_limits_with: list[str] | None = None
    can_sign_out: bool = False
    notice: str | None = None           # what the owner has to do before signing in
    notice_url: str | None = None


class Subscriptions(BaseModel):
    accounts: list[SubscriptionAccount]


class LoginCode(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    code: SecretStr = Field(min_length=1, max_length=4000)


def _check_account(provider: str, account_id: str) -> None:
    if not any(choice.provider == provider and choice.account_id == account_id
               for choice in login_choices()):
        raise HTTPException(404, "Unknown subscription account")


def _panel(row: AgentLoginSessionRow | None, now: datetime) -> LoginPanel | None:
    row = ls.visible_session(row, now)
    if row is None:
        return None
    updated_at = row.updated_at.replace(tzinfo=UTC)
    link = row.verify_url if row.state == ls.AWAITING else None
    device = row.provider == OPENCODE.provider
    expires_at = None
    if link and (clean_link(link) if device else parse_login_url(link)) == link:
        expires_at = updated_at + timedelta(seconds=get_settings().AGENT_LOGIN_CODE_WAIT_S)
    if expires_at is None or expires_at <= now.replace(tzinfo=UTC):
        link = None
    # CLI output and any secret fields stay with the worker. Only known owner-facing states cross.
    message = _MESSAGES.get(row.state, "Unknown sign-in state")
    if device and row.state == ls.AWAITING:
        message = "Confirm the code on the OpenCode page"
    if row.state in ls.ACTIVE and (row.message or "").startswith("waiting for running jobs"):
        message = "Waiting for running jobs to finish"
    return LoginPanel(id=row.id, state=row.state, active=row.state in ls.ACTIVE,
                      polling=row.state in ls.POLLING or (device and row.state == ls.AWAITING),
                      wants_code=bool(link) and not device, auth_url=link,
                      user_code=clean_code(row.user_code) if device and link else None,
                      expires_at=expires_at, message=message, updated_at=updated_at)


def _account_models(account: AccountLogin, runs: dict[str, datetime],
                    now: datetime) -> AccountModels | None:
    """What the account offers, compared with the catalog, and what it has itself answered with."""
    listing, evidence = account.model_listing, account.model_evidence
    if listing is None:
        return None
    provider = account.provider
    catalog = {m.id for m in subscription_models() if m.provider == provider}
    verified = verified_subscription_ids()

    def proven_at(model: str) -> datetime | None:
        times = [at.replace(tzinfo=UTC) for served, at in runs.items() if served_as(model, served)]
        if (evidence and evidence.model_id == f"{provider}/{model}" and account.identity_since
                and evidence.verified_at >= account.identity_since.replace(tzinfo=UTC)):
            times.append(evidence.verified_at)
        return max(times, default=None)

    offered = {f"{provider}/{model}": model for model in listing.models}
    return AccountModels(
        checked_at=listing.checked_at.replace(tzinfo=UTC),
        current=account.state == OK and listing_current(listing, account.identity_since, now),
        models=[ListedModel(id=mid, proven_at=proven_at(model),
                            catalog="verified" if mid in verified else
                            "unverified" if mid in catalog else "absent")
                for mid, model in offered.items()],
        missing=sorted(catalog - offered.keys()))


def _shares_limits_with(account: AccountLogin, logins: list[AccountLogin]) -> list[str] | None:
    if account.subject is None:
        return None
    return [other.account_id for other in logins if other.key != account.key
            and (other.provider, other.subject) == (account.provider, account.subject)]


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def _existing_session(session_id: int) -> AgentLoginSessionRow:
    row = await ls.get_login(session_id)
    if row is None:
        raise HTTPException(404, "Unknown sign-in session")
    _check_account(row.provider, row.account_id)
    return row


@router.get("")
async def console_subscriptions() -> Subscriptions:
    now = _now()
    accounts = []
    logins = await account_logins(now)
    proofs = await account_run_proofs(
        {(login.provider, login.account_id): login.identity_since for login in logins}, now)
    for account in logins:
        row = await ls.latest_session(account.provider, account.account_id)
        accounts.append(SubscriptionAccount(
            provider=account.provider, account_id=account.account_id, name=account.name,
            app=account.app, email=account.email, plan=account.plan, state=account.state,
            reason="Not signed in" if account.state == LOGGED_OUT else account.reason,
            checked_at=account.checked_at.replace(tzinfo=UTC) if account.checked_at else None,
            login=_panel(row, now), model_evidence=account.model_evidence,
            shares_limits_with=_shares_limits_with(account, logins),
            can_sign_out=account.provider == OPENCODE.provider and account.state == OK,
            notice=_OPENCODE_NOTICE if account.provider == OPENCODE.provider else None,
            notice_url=CONSOLE_URL if account.provider == OPENCODE.provider else None,
            account_models=_account_models(
                account, proofs.get((account.provider, account.account_id), {}), now)))
    return Subscriptions(accounts=accounts)


@router.get("/{provider}/{account_id}/login")
async def console_subscription_login(provider: str, account_id: str) -> LoginPanel | None:
    _check_account(provider, account_id)
    return _panel(await ls.latest_session(provider, account_id), _now())


@router.post("/{provider}/{account_id}/login")
async def console_subscription_login_start(provider: str, account_id: str,
                                           request: Request) -> LoginPanel | None:
    _check_account(provider, account_id)
    session_id = await ls.start_session(provider, account_id, reuse_active=True)
    await audit(actor=management_actor("vera-console"), action="subscription.relogin",
                target=f"{provider}/{account_id} session={session_id}", ip=client_ip(request))
    return _panel(await ls.get_login(session_id), _now())


@router.post("/{provider}/{account_id}/logout", status_code=204)
async def console_subscription_logout(provider: str, account_id: str, request: Request) -> None:
    _check_account(provider, account_id)
    if provider != OPENCODE.provider:
        raise HTTPException(404, "This account has no sign-out here")
    problem = await sign_out()
    await audit(actor=management_actor("vera-console"), action="subscription.logout",
                target=f"{provider}/{account_id} ok={problem is None}", ip=client_ip(request))
    if problem:
        raise HTTPException(409, problem)


@router.post("/login/{session_id}/code")
async def console_subscription_login_code(session_id: SessionId, body: LoginCode,
                                          request: Request) -> LoginPanel | None:
    row = await _existing_session(session_id)
    panel = _panel(row, _now())
    if panel is None or not panel.wants_code:
        raise HTTPException(409, "This sign-in cannot accept the code")
    problem = await ls.submit_code(session_id, body.code.get_secret_value())
    await audit(actor=management_actor("vera-console"), action="subscription.relogin.code",
                target=f"session={session_id} ok={problem is None}", ip=client_ip(request))
    if problem:
        raise HTTPException(409, "This sign-in cannot accept the code")
    return _panel(await ls.get_login(session_id), _now())


@router.post("/login/{session_id}/cancel")
async def console_subscription_login_cancel(session_id: SessionId,
                                            request: Request) -> LoginPanel | None:
    await _existing_session(session_id)
    if not await ls.cancel_session(session_id):
        raise HTTPException(409, "This sign-in has already finished")
    await audit(actor=management_actor("vera-console"), action="subscription.relogin.cancel",
                target=f"session={session_id}", ip=client_ip(request))
    return _panel(await ls.get_login(session_id), _now())
