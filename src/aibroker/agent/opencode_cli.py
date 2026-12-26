"""Runs a task in the agent-opencode container: the AgentCLI of `agent:opencode` and the lane that claims
its runs (docs/opencode-login.md, "Running a task").

The CLI and its login stay in the container; this side only talks to the socket. The container checks the
spend before and after a run and answers with fixed codes. The lane runs inside the api, which is the only
process with the socket, one run at a time for all web workers.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import secrets
import tempfile
import time
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import select

from aibroker.agent import events as ev
from aibroker.agent import login_sessions as ls
from aibroker.agent import opencode_login as ol
from aibroker.agent.adapter import (
    AgentRunSpec,
    AuthAttestation,
    BillingMode,
    ModelInfo,
    StreamEvent,
)
from aibroker.agent.billing import BILLING_REFUSED
from aibroker.agent.constants import OPENCODE_CAPABILITY
from aibroker.agent.executor import ExecConfig, exec_config_from_settings, execute_run
from aibroker.agent.lock import session_lock
from aibroker.agent.opencode_runner import PROVIDER
from aibroker.agent.quota_reading import store_reading
from aibroker.agent.registry import register_adapter
from aibroker.agent.worker import claim_agent_runs
from aibroker.db import get_session
from aibroker.db.models import DeepJobRow

log = logging.getLogger(__name__)
POLL_S = 0.5
AWAY_S = 20.0           # no answer for that long: the container and its run are gone
CANCEL_S = 60.0         # for the container to stop the CLI and to read what the run cost
CLAIM_S = 2.0
LANE = ("__opencode__", "run")
_CLASSES = {
    "balance": (BILLING_REFUSED, "OpenCode charged this run, or tried to, to the balance; it was stopped"),
    "balance_open": (BILLING_REFUSED, "the OpenCode workspace has no $0 budget for all spend, so usage could "
                                      "be charged to its balance"),
    "provider": (BILLING_REFUSED, "only models of the OpenCode Go subscription may be used"),
    "unverified": (BILLING_REFUSED, "the CLI did not confirm that the run was free of charge"),
    "api_key": (BILLING_REFUSED, "an API key is stored in the CLI instead of a subscription sign-in"),
    "limit": ("quota_exhausted", "an OpenCode Go usage limit is reached"),
    "no_limits": ("quota_unknown", "the CLI did not report the OpenCode Go limits"),
    "signed_out": ("auth_failed", "the OpenCode subscription is not signed in"),
    "needs_auth": ("auth_failed", "the OpenCode sign-in or subscription is no longer valid"),
    "policy": ("adapter_error", "the CLI was not started: its policy file is missing or changed"),
    "disk": ("workspace_disk_full", "the disk space of the OpenCode login is used up"),
    "workspace": ("workspace_disk_full", "the task's files are over the limit of its folder"),
    "busy": ("account_unavailable", "the OpenCode container is busy with a sign-in or another run"),
    "unavailable": ("worker_lost", "the OpenCode container does not answer"),
    "unknown_run": ("worker_lost", "the OpenCode container was restarted during the run"),
    "abandoned": ("worker_lost", "the container stopped the run because the Broker did not ask for it"),
    "timeout": ("adapter_error", "the container stopped the run at its own time limit"),
    "model": ("model_unavailable", "the CLI does not know this model"),
    "model_failed": ("adapter_error", "the model request failed"),
    "cli_failed": ("adapter_error", "the CLI stopped with an error"),
}


# The ends that say the spend is not a checked zero ("internal": the check itself may have broken).
_SPEND_CODES = ("balance", "provider", "unverified", "internal")


def failure(code: object, reset_at: object = None) -> ev.RunFailed:
    kind, message = _CLASSES.get(str(code), ("adapter_error", "the OpenCode container reported an error"))
    reset = reset_at if kind == "quota_exhausted" and isinstance(reset_at, str) else None
    return ev.RunFailed(error_class=kind, message=message, reset_at=reset)


def _charged(spend: object) -> Literal["no", "yes", "unknown"]:
    """The container's `spend` as a fact: None is a checked zero, "balance" a charge, all else is not known."""
    return "no" if spend is None else "yes" if spend == "balance" else "unknown"


def _usage(tokens: dict[str, Any]) -> ev.Usage:
    cache = tokens.get("cache")
    cache = cache if isinstance(cache, dict) else {}

    def count(value: object) -> int:
        return int(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0

    fresh, visible, reasoning = (count(tokens.get(k)) for k in ("input", "output", "reasoning"))
    read, write = count(cache.get("read")), count(cache.get("write"))
    return ev.Usage(input_tokens=fresh, output_tokens=visible + reasoning, reasoning_tokens=reasoning,
                    cache_read_tokens=read, cache_write_tokens=write, cache_in_input=False,
                    total_tokens=fresh + visible + reasoning + read + write, turns=1)


class OpenCodeCLI:
    """One run. `refusal` says why `billing_mode()` was not "subscription"."""
    supports_resume = False

    def __init__(self) -> None:
        self.refusal: ev.RunFailed | None = None
        self._auth: AuthAttestation | None = None
        # The container's name for this attempt: a run that waited for its quota comes back with the same
        # run_id, and the container never repeats an id it has seen.
        self._attempt = secrets.randbits(48)
        self._active = False                # the container may be running it
        self._reply: list[str] = []         # the text since the last tool call
        # Was this attempt charged? The executor stores it as `run.spend` for every outcome.
        self.spend: Literal["no", "yes", "unknown"] = "no"

    # ─── before the run ─────────────────────────────────────────────────────

    async def billing_mode(self) -> BillingMode:
        """The container asks the CLI: a browser sign-in only, all limits known, a closed balance."""
        self._auth = None
        try:
            found = await ol.call("GET", "/v1/run/check", timeout=120)
        except ol.BoxError as exc:
            self.refusal = failure(exc)
            return "unknown"
        await self._store(found.get("windows"))
        if "problem" not in found or found["problem"] is not None:
            self.refusal = failure(found.get("problem"), found.get("reset_at"))
            return "unknown"
        self.refusal, self._auth = None, AuthAttestation("oauth", PROVIDER)
        return "subscription"

    def attestation(self) -> AuthAttestation | None:
        return self._auth

    async def list_models(self) -> list[ModelInfo] | None:
        return None

    def export_artifacts(self, run: AgentRunSpec, since: float) -> list[ev.FileRef]:
        del run, since                      # start() brings the files into the workspace
        return []

    @staticmethod
    async def _store(windows: object) -> None:
        if not isinstance(windows, list) or not windows:
            return
        try:
            await store_reading(*ol.ACCOUNT, windows)
        except Exception:  # noqa: BLE001 - the run does not depend on the stored copy
            log.exception("could not store the OpenCode limits")

    # ─── the run ────────────────────────────────────────────────────────────

    async def start(self, run: AgentRunSpec) -> AsyncIterator[StreamEvent]:
        if run.allowed_tools or run.client_tools or run.attachments or run.session_id:
            yield ev.RunFailed(error_class="tool_invalid", message="an OpenCode run takes only a prompt: no "
                               "tools, attachments or session")
            return
        model = run.model or ""
        self._active, self.spend = True, "unknown"
        over = False
        try:
            try:
                await ol.call("POST", "/v1/run", {
                    "id": self._attempt, "prompt": run.prompt,
                    "model": model if "/" in model else f"{PROVIDER}/{model}"}, timeout=20)
            except ol.BoxError as exc:
                if str(exc) not in ("unavailable", "internal"):     # a plain refusal: nothing was started
                    self._active, self.spend = False, "no"
                raise
            async for item in self._events():
                if over := item["type"] == "end":
                    error = item["error"]
                    self.spend = _charged(error if error in _SPEND_CODES else None)
                async for event in self._translate(run, item):
                    yield event
        except ol.BoxError as exc:
            yield failure(exc)
        finally:
            if over:
                self._active = False
            else:
                await self.cancel()

    async def _events(self) -> AsyncIterator[dict[str, Any]]:
        after, answered = 0, time.monotonic()
        while True:
            try:
                reply = await ol.call("POST", "/v1/run/poll", {"id": self._attempt, "after": after},
                                      timeout=10)
            except ol.BoxError as exc:
                if str(exc) != "unavailable" or time.monotonic() - answered > AWAY_S:
                    raise
                await asyncio.sleep(POLL_S)
                continue
            answered = time.monotonic()
            for item in reply["events"]:
                yield item
                if item["type"] == "end":
                    return
            if reply["next"] == after:
                await asyncio.sleep(POLL_S)
            after = reply["next"]

    async def _translate(self, run: AgentRunSpec, item: dict[str, Any]) -> AsyncIterator[StreamEvent]:
        kind = item["type"]
        if kind == "session":
            yield ev.SessionAssigned(session_id=item["id"])
        elif kind == "text":
            self._reply.append(item["text"])
            yield ev.MessageDelta(text=item["text"])
        elif kind == "tool":
            self._reply.clear()
            yield ev.ToolCall(call_id=item["id"], name=item["name"], input=item["input"])
            yield ev.ToolResult(call_id=item["id"], ok=item["ok"], output=item["output"])
        elif kind == "usage":
            yield _usage(item["tokens"])
        elif kind == "model":
            yield ev.ModelObserved(model=item["model"], kind="response", source="opencode_session")
        elif kind == "limits":
            await self._store(item["windows"])
        elif kind == "file":
            if item["data"] is not None:
                await asyncio.to_thread(_write, Path(run.workspace), item["path"], item["data"])
            yield ev.FileChanged(path=item["path"], action="created")
        elif kind == "end":
            if item["error"] is None:
                yield ev.RunCompleted(final_text="\n".join(self._reply))
            else:
                yield failure(item["error"], item["reset_at"])

    async def cancel(self) -> None:
        """Idempotent. The container ends the CLI, then reads what the run cost."""
        if not self._active:
            return
        self._active = False
        try:
            spend = (await ol.call("POST", "/v1/run/cancel", {"id": self._attempt},
                                   timeout=CANCEL_S))["spend"]
        except ol.BoxError as exc:          # unreachable: it stops the run itself after LOST_S
            log.warning("the OpenCode container did not confirm the stop of a run (%s)", exc)
            return
        self.spend = _charged(spend)
        if spend:
            log.error("a stopped OpenCode run: %s", failure(spend).message)


def _write(root: Path, name: str, data: str) -> None:
    target = (root / name).resolve()
    if root.resolve() in target.parents:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(base64.b64decode(data))


# ─── the lane ────────────────────────────────────────────────────────────────


def lane_config() -> ExecConfig:
    cfg = exec_config_from_settings()
    # A stop that is cut short leaves the spend unknown, and that pauses the PR reviews.
    return replace(cfg, cancel_grace_s=max(cfg.cancel_grace_s, CANCEL_S + 5),
                   workspace_root=str(Path(tempfile.gettempdir(), "opencode-runs")))


async def run_next(cfg: ExecConfig) -> bool:
    """Claim and finish one run, if there is one and nobody else is at it."""
    async with get_session() as s:
        waiting = await s.scalar(select(DeepJobRow.id).where(
            DeepJobRow.capability == OPENCODE_CAPABILITY, DeepJobRow.status == "pending").limit(1))
    if waiting is None:
        return False
    sign_in = await ls.latest_session(*ol.ACCOUNT)
    if sign_in is not None and sign_in.state in ls.ACTIVE:
        return False
    async with session_lock(*LANE, ttl_s=cfg.lease_ttl_s, heartbeat_s=cfg.lease_heartbeat_s) as lease:
        if lease is None:
            return False
        for run_id in await claim_agent_runs(OPENCODE_CAPABILITY, 1):
            await execute_run(run_id, cfg)
            return True
    return False


async def opencode_run_loop(stop: asyncio.Event) -> None:
    register_adapter(OPENCODE_CAPABILITY, OpenCodeCLI)
    cfg = lane_config()
    while not stop.is_set():
        try:
            if await run_next(cfg):
                continue
        except Exception:  # noqa: BLE001 - the run stays `running` until the stale sweep fails it
            log.exception("OpenCode run lane failed")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), CLAIM_S)
