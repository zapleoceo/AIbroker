"""The login side of a subscription worker: report its own login, run dashboard re-logins.

One worker = one login (docker-compose AGENT_ACCOUNT_ID; the single Codex worker serves the
`owner` login without it). docs/subscription-logins.md.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging

from aibroker.agent import login_sessions as ls
from aibroker.agent.account_choices import CAPABILITY_PROVIDER
from aibroker.agent.login_flow import run_login
from aibroker.agent.login_probe import probe
from aibroker.agent.login_status import known_email, record_status
from aibroker.agent.model_discovery import refresh_worker_models
from aibroker.agent.model_listing import refresh_listing
from aibroker.agent.model_probe import probe_requested_model
from aibroker.agent.quota_reading import refresh_quota
from aibroker.config import get_settings

log = logging.getLogger(__name__)
SESSION_POLL_S = 2.0
MODEL_PROBE_POLL_S = 5.0
QUOTA_RETRY_S = 5.0              # the login lock was busy: a run of this login is starting
MODEL_PROBE_PAUSE_S = 300.0      # after an error (for example the table is not there yet)
CODEX_ACCOUNT = "owner"


def worker_login_identity(capabilities: tuple[str, ...]) -> tuple[str, str] | None:
    """(provider, account_id) of this worker's login; None for a worker that serves several
    capabilities (it has no single login to report)."""
    if len(capabilities) != 1 or capabilities[0] not in CAPABILITY_PROVIDER:
        return None
    account = get_settings().AGENT_ACCOUNT_ID.strip() or CODEX_ACCOUNT
    return CAPABILITY_PROVIDER[capabilities[0]], account


async def login_step(provider: str, account_id: str, probe_due: bool) -> bool:
    """One pass: run a requested re-login, else probe when due. -> True when the login was
    just (re)checked, so the caller restarts its probe clock."""
    if (session := await ls.claim_requested(provider, account_id)) is not None:
        log.info("re-login %s started for %s/%s", session.id, provider, account_id)
        await run_login(provider, account_id, session.id,
                        await known_email(provider, account_id))
        return True
    if probe_due:
        report = await probe(provider)
        if report.failed:
            log.warning("login check of %s/%s could not ask the CLI: %s",
                        provider, account_id, report.detail)
        await record_status(provider, account_id, report)
        if report.logged_in:
            await refresh_worker_models(provider, account_id)
            await refresh_listing(provider, account_id)
        return True
    return False


class QuotaClock:
    """Measures the quota after every login check, and again in seconds while the login lock is busy."""

    def __init__(self, provider: str, account_id: str) -> None:
        self._who = (provider, account_id)
        self._due: float | None = None           # None = nothing to do until the next login check
        self._busy_since: float | None = None

    def login_checked(self) -> None:
        self._due = 0.0

    async def tick(self, now: float) -> None:
        if self._due is None or now < self._due:
            return
        self._due = None
        try:
            looked = await refresh_quota(*self._who)
        except Exception:  # noqa: BLE001 - jobs and logins are unaffected; the next check retries
            log.warning("quota measurement failed for %s/%s", *self._who, exc_info=True)
            return
        if not looked:
            self._due = now + QUOTA_RETRY_S
            if self._busy_since is None:
                self._busy_since = now
                log.warning("quota measurement of %s/%s skipped: the login lock is busy, "
                            "again every %.0f s", *self._who, QUOTA_RETRY_S)
        elif self._busy_since is not None:
            log.info("quota measurement of %s/%s got the login lock after %.0f s",
                     *self._who, now - self._busy_since)
            self._busy_since = None


async def login_loop(stop: asyncio.Event, capabilities: tuple[str, ...]) -> None:
    settings = get_settings()
    identity = worker_login_identity(capabilities)
    if identity is None or not settings.AGENT_LOGIN_ENABLED:
        return
    provider, account_id = identity
    with contextlib.suppress(Exception):
        await ls.expire_orphans(provider, account_id)
    loop = asyncio.get_running_loop()
    next_probe = 0.0
    next_model_probe = 0.0
    quota = QuotaClock(provider, account_id)
    while not stop.is_set():
        try:
            if await login_step(provider, account_id, loop.time() >= next_probe):
                next_probe = loop.time() + settings.AGENT_LOGIN_PROBE_S
                quota.login_checked()
        except Exception:  # noqa: BLE001 - the next pass retries; jobs are unaffected
            log.exception("login check failed for %s/%s", provider, account_id)
            next_probe = loop.time() + settings.AGENT_LOGIN_PROBE_S
        await quota.tick(loop.time())
        if loop.time() >= next_model_probe:
            next_model_probe = loop.time() + MODEL_PROBE_POLL_S
            try:
                await probe_requested_model(provider, account_id)
            except Exception:  # noqa: BLE001 - jobs and logins are unaffected
                log.warning("model probe failed for %s/%s", provider, account_id, exc_info=True)
                next_model_probe = loop.time() + MODEL_PROBE_PAUSE_S
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), SESSION_POLL_S)
