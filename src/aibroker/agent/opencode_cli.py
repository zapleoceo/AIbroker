"""Runs a task in the agent-opencode container: the AgentCLI of `agent:opencode` and the lane that claims
its runs (docs/opencode-login.md, "Running a task").

The CLI and its login stay in the container; this side only talks to the socket. The container answers
with fixed codes. The lane runs inside the api, which is the only
process with the socket. AGENT_CONCURRENCY_OPENCODE runs go at a time, for all web workers together.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import math
import secrets
import tempfile
import time
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any

from sqlalchemy import select

from aibroker.agent import events as ev
from aibroker.agent import login_sessions as ls
from aibroker.agent import opencode_login as ol
from aibroker.agent import opencode_workspace as workspace_tools
from aibroker.agent.adapter import (
    AgentRunSpec,
    AuthAttestation,
    BillingMode,
    ModelInfo,
    StreamEvent,
)
from aibroker.agent.billing import BILLING_REFUSED
from aibroker.agent.client_tools import (
    ClientToolCancelled,
    ClientToolConflict,
    ClientToolInvalidArguments,
    next_call_id,
    publish_call,
    take_result,
)
from aibroker.agent.constants import OPENCODE_CAPABILITY
from aibroker.agent.executor import ExecConfig, exec_config_from_settings, execute_run
from aibroker.agent.executor_profile import OPENCODE_EXECUTOR_ACCOUNT, OPENCODE_EXECUTOR_MODEL
from aibroker.agent.lock import check_fence, session_lock
from aibroker.agent.opencode_runner import PROVIDER
from aibroker.agent.quota_reading import store_box_reading
from aibroker.agent.registry import register_adapter
from aibroker.agent.worker import (
    claim_agent_runs,
    expire_overdue_waiting,
    fail_stale_agent_runs,
    stop_confirmations,
)
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import DeepJobRow

log = logging.getLogger(__name__)
POLL_S = 0.5
AWAY_S = 20.0           # no answer for that long: the container and its run are gone
CANCEL_S = 60.0         # for the container to stop the CLI and to delete its sessions
CLAIM_S = 2.0
TOOL_S = 1.0            # between two looks for the client's answer to a tool call
_CLASSES = {
    "overage_unconfirmed": (BILLING_REFUSED, "OpenCode developer zero overage budget was not confirmed"),
    "provider": (BILLING_REFUSED, "only models of the OpenCode Go subscription may be used"),
    "api_key": (BILLING_REFUSED, "an API key is stored in the CLI instead of a subscription sign-in"),
    "limit": ("quota_exhausted", "an OpenCode Go usage limit is reached"),
    "signed_out": ("auth_failed", "the OpenCode subscription is not signed in"),
    "needs_auth": ("auth_failed", "the OpenCode sign-in or subscription is no longer valid"),
    "policy": ("adapter_error", "the CLI was not started: its policy file is missing or changed"),
    "disk": ("workspace_disk_full", "the disk space of the OpenCode login is used up"),
    "workspace": ("workspace_disk_full", "the task's files are over the limit of its folder"),
    "busy": ("account_unavailable", "the OpenCode container is busy with a sign-in or other runs"),
    "unavailable": ("worker_lost", "the OpenCode container does not answer"),
    "unknown_run": ("worker_lost", "the OpenCode container was restarted during the run"),
    "abandoned": ("worker_lost", "the container stopped the run because the Broker did not ask for it"),
    "timeout": ("adapter_error", "the container stopped the run at its own time limit"),
    "model": ("model_unavailable", "the CLI does not know this model"),
    "model_failed": ("adapter_error", "the model request failed"),
    "cli_failed": ("adapter_error", "the CLI stopped with an error"),
}


def failure(code: object, reset_at: object = None) -> ev.RunFailed:
    kind, message = _CLASSES.get(str(code), ("adapter_error", "the OpenCode container reported an error"))
    reset = reset_at if kind == "quota_exhausted" and isinstance(reset_at, str) else None
    return ev.RunFailed(error_class=kind, message=message, reset_at=reset)


def _usage(tokens: dict[str, Any]) -> ev.Usage:
    cache = tokens.get("cache")
    cache = cache if isinstance(cache, dict) else {}

    def count(value: object) -> int | None:
        if type(value) is int:
            return value if value >= 0 else None
        return int(value) if type(value) is float and math.isfinite(value) and value >= 0 else None

    def reported_sum(*values: int | None) -> int | None:
        known = [value for value in values if value is not None]
        return sum(known) if known else None

    fresh, visible, reasoning = (count(tokens.get(k)) for k in ("input", "output", "reasoning"))
    read, write = count(cache.get("read")), count(cache.get("write"))
    return ev.Usage(input_tokens=fresh, output_tokens=reported_sum(visible, reasoning), reasoning_tokens=reasoning,
                    cache_read_tokens=read, cache_write_tokens=write, cache_in_input=False,
                    total_tokens=reported_sum(fresh, visible, reasoning, read, write), turns=1,
                    source="opencode_reported")


def _lane(number: int) -> tuple[str, str]:
    return "__opencode__", f"run-{number}"


def _tools(run: AgentRunSpec) -> list[dict[str, Any]]:
    """The client's tools, as the container's MCP server lists them."""
    if run.tool_choice == "none":
        return []
    return [{"name": f["name"], "description": f.get("description") or f["name"], "inputSchema": f["parameters"]}
            for f in (tool["function"] for tool in run.client_tools)]


def _must_call(run: AgentRunSpec) -> bool:
    return bool(run.client_tools) and (run.tool_choice == "required" or isinstance(run.tool_choice, dict))


def _prompt(run: AgentRunSpec) -> str:
    if not _must_call(run):
        return run.prompt
    named = run.tool_choice["function"]["name"] if isinstance(run.tool_choice, dict) else None
    which = f"the {named} tool" if named else "at least one of the broker tools"
    return f"{run.prompt}\n\nCall {which} before you answer."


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
        self._after = 0                     # events of the container already handled
        self._calls = self._rejected = 0
        self._terminal = False              # the client's result ended the turn
        self._observed: set[str] = set()

    # ─── before the run ─────────────────────────────────────────────────────

    async def billing_mode(self) -> BillingMode:
        """The container asks the CLI: a browser sign-in only, and no limit used up."""
        self._auth = None
        try:
            found = await ol.call("GET", "/v1/run/check", timeout=120)
        except ol.BoxError as exc:
            self.refusal = failure(exc)
            return "unknown"
        await self._store(found)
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
    async def _store(reply: dict[str, Any]) -> None:
        try:
            await store_box_reading(*ol.ACCOUNT, reply)
        except Exception:  # noqa: BLE001 - the run does not depend on the stored copy
            log.exception("could not store the OpenCode limits")

    # ─── the run ────────────────────────────────────────────────────────────

    async def start(self, run: AgentRunSpec) -> AsyncIterator[StreamEvent]:
        if run.executor_project and (run.model != OPENCODE_EXECUTOR_MODEL or
                                     run.account_id != OPENCODE_EXECUTOR_ACCOUNT or run.client_tools):
            yield ev.RunFailed(error_class="tool_invalid", message="OpenCode developer model/account/tools refused")
            return
        if run.allowed_tools or run.attachments or run.session_id:
            yield ev.RunFailed(error_class="tool_invalid", message="an OpenCode run takes a prompt and the "
                               "client's tools: no tools of the CLI, attachments or session")
            return
        model = run.model or ""
        if run.executor_project:
            self._attempt = secrets.randbits(48)
            self._after = 0
            self._reply.clear()
            self._observed.clear()
        self._active = True
        over = False
        try:
            try:
                await ol.call("POST", "/v1/developer/run" if run.executor_project else "/v1/run", {
                    "id": self._attempt, "prompt": _prompt(run) + (workspace_tools.GUIDANCE if run.executor_project else ""),
                    "tools": workspace_tools.TOOLS if run.executor_project else _tools(run),
                    "model": model if "/" in model else f"{PROVIDER}/{model}"}, timeout=20)
            except ol.BoxError as exc:
                if str(exc) not in ("unavailable", "internal"):     # a plain refusal: nothing was started
                    self._active = False
                raise
            async for item in self._events():
                over = item["type"] == "end"
                async for event in self._translate(run, item):
                    yield event
        except ol.BoxError as exc:
            yield failure(exc)
        except ClientToolCancelled:
            yield ev.RunCancelled()
        except ClientToolConflict as exc:
            yield ev.RunFailed(error_class="client_tool_protocol", message=str(exc)[:500])
        finally:
            if over:
                self._active = False
            else:
                await self.cancel()

    async def _poll(self) -> dict[str, Any]:
        """The events not handled yet. Asking also tells the container that somebody still wants the run."""
        asked = time.monotonic()
        while True:
            try:
                return await ol.call("POST", "/v1/run/poll", {"id": self._attempt, "after": self._after},
                                     timeout=10)
            except ol.BoxError as exc:
                if str(exc) != "unavailable" or time.monotonic() - asked > AWAY_S:
                    raise
                await asyncio.sleep(POLL_S)

    async def _events(self) -> AsyncIterator[dict[str, Any]]:
        while True:
            reply = await self._poll()
            for item in reply["events"]:
                yield item
                if item["type"] == "end":
                    return
            if reply["next"] == self._after:
                await asyncio.sleep(POLL_S)
            self._after = reply["next"]

    async def _client_call(self, run: AgentRunSpec, item: dict[str, Any]) -> AsyncIterator[StreamEvent]:
        """One call of a client's tool: the same exchange as for Claude and Codex (client_tools.py)."""
        if self._terminal:
            raise ClientToolConflict("model requested another tool after terminal output")
        self._reply.clear()
        name, arguments = item["name"], item["arguments"]
        call_id = await next_call_id(run.run_id, run.fence_leases)
        try:
            await publish_call(run.run_id, call_id, name, arguments, run.fence_leases)
        except ClientToolInvalidArguments as exc:
            if self._rejected >= get_settings().AGENT_TOOL_ARG_RETRIES:
                raise
            self._rejected += 1
            await self._answer(item["id"], f"Tool arguments rejected: {exc.detail or exc.label}. Call {name[:80]} "
                               "again with arguments that satisfy its schema.", True)
            yield ev.ToolResult(call_id=call_id, ok=False, output="[arguments rejected]")
            return
        self._calls += 1
        yield ev.ToolCall(call_id=call_id, name=name, input=arguments if isinstance(arguments, dict) else {})
        while (result := await take_result(run.run_id, call_id, run.fence_leases)) is None:
            if any(event["type"] == "end" for event in (await self._poll())["events"]):
                raise ClientToolConflict("OpenCode stopped while waiting for client tool")
            await asyncio.sleep(TOOL_S)
        success, content, self._terminal = result
        if self._terminal:                  # the result is the output: the model does not go on
            await ol.call("POST", "/v1/run/cancel", {"id": self._attempt}, timeout=CANCEL_S)
        else:
            await self._answer(item["id"], content, not success)
        yield ev.ToolResult(call_id=call_id, ok=success, output="[client tool result withheld]")

    async def _answer(self, call: int, text: str, error: bool) -> None:
        await ol.call("POST", "/v1/run/answer", {"id": self._attempt, "call": call, "text": text, "error": error})

    def _end(self, run: AgentRunSpec, item: dict[str, Any]) -> StreamEvent:
        if self._terminal and item["error"] == "cancelled":
            return ev.RunCompleted(final_text="")
        if item["error"] is not None:
            return failure(item["error"], item["reset_at"])
        if _must_call(run) and not self._calls:
            raise ClientToolConflict("required client tool was not called")
        if run.executor_project and self._observed != {OPENCODE_EXECUTOR_MODEL.split("/", 1)[1]}:
            return ev.RunFailed(error_class=BILLING_REFUSED, message="exact OpenCode developer model was not observed")
        return ev.RunCompleted(final_text="\n".join(self._reply))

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
        elif kind == "call":
            if run.executor_project:
                self._reply.clear()
                call_id = str(item["id"])
                yield ev.ToolCall(call_id=call_id, name=item["name"], input={"path": str(
                    (item["arguments"] or {}).get("path", ""))[:1024]} if isinstance(item["arguments"], dict) else {})
                if any(lease.lost.is_set() for lease in run.fence_leases):
                    raise ClientToolConflict("repository owner lease lost")
                async with get_session() as session:
                    for lease in run.fence_leases:
                        await check_fence(session, lease)
                    result, success = workspace_tools.call(Path(run.workspace), item["name"], item["arguments"])
                await self._answer(item["id"], result, not success)
                yield ev.ToolResult(call_id=call_id, ok=success, output="[repository tool result withheld]")
            else:
                async for event in self._client_call(run, item):
                    yield event
        elif kind == "usage":
            yield _usage(item["tokens"])
        elif kind == "model":
            self._observed.add(item["model"])
            yield ev.ModelObserved(model=item["model"], kind="response", source="opencode_session")
        elif kind == "limits":
            await self._store(item["windows"])
        elif kind == "file":
            if run.executor_project:
                return  # CLI scratch is never imported into the project
            if item["data"] is not None:
                await asyncio.to_thread(_write, Path(run.workspace), item["path"], item["data"])
            yield ev.FileChanged(path=item["path"], action="created")
        elif kind == "end":
            yield self._end(run, item)

    async def cancel(self) -> None:
        """Idempotent. The container ends the CLI and deletes its sessions."""
        if not self._active:
            return
        self._active = False
        try:
            await ol.call("POST", "/v1/run/cancel", {"id": self._attempt}, timeout=CANCEL_S)
        except ol.BoxError as exc:          # unreachable: it stops the run itself after LOST_S
            log.warning("the OpenCode container did not confirm the stop of a run (%s)", exc)


def _write(root: Path, name: str, data: str) -> None:
    target = (root / name).resolve()
    if root.resolve() in target.parents:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(base64.b64decode(data))


# ─── the lanes ────────────────────────────────────────────────────────────────


def lane_config() -> ExecConfig:
    cfg = exec_config_from_settings()
    # A stop that is cut short leaves the container busy for the next run.
    return replace(cfg, cancel_grace_s=max(cfg.cancel_grace_s, CANCEL_S + 5),
                   workspace_root=str(Path(tempfile.gettempdir(), "opencode-runs")))


async def run_next(cfg: ExecConfig, lane: int = 0) -> bool:
    """Claim and finish one run, if there is one and no other web worker holds this lane."""
    async with get_session() as s:
        waiting = await s.scalar(select(DeepJobRow.id).where(
            DeepJobRow.capability == OPENCODE_CAPABILITY, DeepJobRow.status == "pending").limit(1))
    if waiting is None:
        return False
    sign_in = await ls.latest_session(*ol.ACCOUNT)
    if sign_in is not None and sign_in.state in ls.ACTIVE:
        return False
    async with session_lock(*_lane(lane), ttl_s=cfg.lease_ttl_s, heartbeat_s=cfg.lease_heartbeat_s) as lease:
        if lease is None:
            return False
        for run_id in await claim_agent_runs(OPENCODE_CAPABILITY, 1):
            await execute_run(run_id, cfg)
            return True
    return False


async def opencode_run_loop(stop: asyncio.Event) -> None:
    register_adapter(OPENCODE_CAPABILITY, OpenCodeCLI)
    cfg = lane_config()
    lanes = [_lane_loop(stop, cfg, lane) for lane in range(get_settings().AGENT_CONCURRENCY_OPENCODE)]
    if get_settings().AGENT_EXECUTOR_OPENCODE_ENABLED:
        lanes.append(_developer_housekeeping(stop))
    await asyncio.gather(*lanes)


async def _developer_housekeeping(stop: asyncio.Event) -> None:
    """The API, not a CLI worker, has the OpenCode workspace and can recover its lost push."""
    try:
        while not stop.is_set():
            try:
                await fail_stale_agent_runs()
                await expire_overdue_waiting()
            except Exception:  # noqa: BLE001
                log.exception("OpenCode developer housekeeping failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), 30)
    finally:
        await stop_confirmations()


async def _lane_loop(stop: asyncio.Event, cfg: ExecConfig, lane: int) -> None:
    while not stop.is_set():
        try:
            if await run_next(cfg, lane):
                continue
        except Exception:  # noqa: BLE001 - the run stays `running` until the stale sweep fails it
            log.exception("OpenCode run lane %s failed", lane)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), CLAIM_S)
