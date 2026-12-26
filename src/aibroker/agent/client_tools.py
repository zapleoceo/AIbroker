"""Durable handoff for subscription tool calls; Broker never executes the tool."""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from itertools import islice
from typing import Any

from jsonschema import Draft202012Validator
from sqlalchemy import select

from aibroker.agent.constants import SUBSCRIPTION_CAPABILITIES
from aibroker.agent.lock import Lease, check_fence
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AgentRunRow, DeepJobRow
from aibroker.services.tool_contract import validate_result

log = logging.getLogger(__name__)

MAX_CALLS = 16
MAX_ARGUMENT_BYTES = 64 * 1024
MAX_RESULT_BYTES = 64 * 1024
SNIFFER_CATALOG_NAMESPACE = "sniffer_catalog"
_SNIFFER_CATALOG_TOOLS = frozenset({"catalog_search", "catalog_coverage"})
_NO_ARGUMENTS = {"type": "object", "properties": {}, "required": [],
                 "additionalProperties": False}


def sniffer_catalog_tools(tools: Any) -> bool:
    """Match the two exact, no-argument catalogue schemas at both trust boundaries."""
    if not isinstance(tools, list) or len(tools) != len(_SNIFFER_CATALOG_TOOLS):
        return False
    names = set()
    for tool in tools:
        if not isinstance(tool, dict) or tool.get("type") != "function":
            return False
        function = tool.get("function")
        if not isinstance(function, dict) or function.get("parameters") != _NO_ARGUMENTS:
            return False
        name = function.get("name")
        if not isinstance(name, str) or name not in _SNIFFER_CATALOG_TOOLS:
            return False
        names.add(name)
    return names == _SNIFFER_CATALOG_TOOLS


class ClientToolConflict(Exception):
    """A tool call or result is absent, expired, invalid, or no longer current."""


class ClientToolInvalidArguments(ClientToolConflict):
    """The call broke its tool's argument schema (label InvalidToolArguments + rule detail,
    never a value). Unlike every other conflict the model may be told and may retry within
    the run; a wrong, undeclared or malformed call is a plain ClientToolConflict."""

    def __init__(self, label: str, detail: str) -> None:
        super().__init__(f"tool call is outside the declared schema [{label}]"
                         + (f": {detail}" if detail else ""))
        self.label, self.detail = label, detail


class ClientToolCancelled(ClientToolConflict):
    """The caller cancelled the run while it waited for a tool result: not a protocol fault."""


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def is_waiting(call: dict[str, Any]) -> bool:
    """True while a call may still be answered; past its deadline submit_result refuses it,
    so the poll response must stop advertising it too."""
    return call.get("state") == "waiting" and _now() < datetime.fromisoformat(call["deadline"])


def _digest(success: bool, content: str, terminal: bool = False) -> str:
    # the terminal flag joins the digest only when set, so older replays keep their digest
    body = [success, content, True] if terminal else [success, content]
    return hashlib.sha256(json.dumps(body, ensure_ascii=False).encode()).hexdigest()


_SHOWN_RULES = {"maxLength", "minLength", "maxItems", "minItems", "maximum", "minimum", "type",
                "required", "additionalProperties", "enum", "const", "pattern", "format"}


def _safe_path(schema: dict[str, Any], path: Any) -> str:
    """The instance path with ONLY names the client's schema declares in `properties`; a key the
    model chose (free-form dict, additional/pattern properties) is shown as `*`, an index as-is."""
    cur: Any = schema
    out = []
    for seg in path:
        if isinstance(seg, int):
            out.append(str(seg))
            cur = cur.get("items") if isinstance(cur, dict) else None
        elif isinstance(cur, dict) and isinstance(cur.get("properties"), dict)                 and seg in cur["properties"]:
            out.append(str(seg)[:40])
            cur = cur["properties"][seg]
        else:
            out.append("*")
            cur = cur.get("additionalProperties") if isinstance(cur, dict) else None
    return "/".join(out)[:80] or "<root>"


def schema_violation(tools: list[dict[str, Any]], name: str, arguments: Any) -> str:
    """Which declared-schema rule a tool call broke, WITHOUT any argument value or model-chosen
    key: JSON path (schema-declared names only), the rule, its limit and the observed size/type
    (the first 3 errors - never a full scan of a large argument). '' when it cannot be told."""
    tool = next((t.get("function", {}) for t in tools
                 if t.get("function", {}).get("name") == name), None)
    if tool is None:
        return f"undeclared tool {name[:40]!r}" if isinstance(name, str) else ""
    schema = tool.get("parameters")
    if not isinstance(schema, dict):
        return "tool has no parameters schema"
    try:
        errors = sorted(islice(Draft202012Validator(schema).iter_errors(arguments), 3),
                        key=lambda e: [str(p) for p in e.absolute_path])
    except Exception:  # noqa: BLE001 - diagnosis only; the call is rejected either way
        return ""
    parts = []
    for e in errors:
        path = _safe_path(schema, e.absolute_path)
        rule = e.validator if e.validator in _SHOWN_RULES else "schema"
        sized = rule != "type" and isinstance(e.instance, str | list | dict)
        got = f"len {len(e.instance)}" if sized else f"type {type(e.instance).__name__}"
        limit = "" if rule in ("required", "additionalProperties", "enum", "const", "pattern",
                               "schema") else f" {str(e.validator_value)[:20]}"
        parts.append(f"{path}: {rule}{limit} (got {got})")
    return "; ".join(parts)


async def next_call_id(run_id: int, fences: tuple[Lease, ...] = ()) -> str:
    """The next Broker call id `call_claude_<run>_<n>`, unique over ALL attempts of the run: n is
    kept on the job, because the CLI turn starts again after a quota wait. A call rejected for its
    arguments uses up its id too."""
    prefix = f"call_claude_{run_id}_"
    async with get_session() as s:
        for lease in fences:
            await check_fence(s, lease)
        job = (await s.execute(select(DeepJobRow).where(DeepJobRow.id == run_id)
                               .with_for_update())).scalar_one_or_none()
        if job is None or job.status != "running":
            raise ClientToolConflict("job is not running")
        meta = dict(job.result_meta or {})
        # the history also covers a run that was parked before the counter existed
        used = [int(item["call_id"].removeprefix(prefix))
                for item in meta.get("client_tool_history") or []
                if item["call_id"].startswith(prefix)]
        number = max([meta.get("client_tool_seq", 0), *used]) + 1
        meta["client_tool_seq"] = number
        job.result_meta = meta
    return f"{prefix}{number}"


async def publish_call(run_id: int, call_id: str, name: str, arguments: Any,
                       fences: tuple[Lease, ...] = ()) -> None:
    """Expose a validated App Server callback only on this running subscription job."""
    if not isinstance(call_id, str) or not 1 <= len(call_id) <= 128:
        raise ClientToolConflict("invalid call id")
    raw = json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))
    if len(raw.encode()) > MAX_ARGUMENT_BYTES:
        raise ClientToolConflict("tool arguments exceed limit")
    async with get_session() as s:
        for lease in fences:
            await check_fence(s, lease)
        job = (await s.execute(select(DeepJobRow).where(DeepJobRow.id == run_id)
                               .with_for_update())).scalar_one_or_none()
        if job is None or job.status != "running" or job.capability not in SUBSCRIPTION_CAPABILITIES:
            raise ClientToolConflict("job is not running")
        run = await s.get(AgentRunRow, run_id)
        if run is None or run.cancel_requested:
            raise ClientToolConflict("job was cancelled")
        client = (job.request or {}).get("client_job") or {}
        tools = client.get("tools") or []
        call = {"id": call_id, "type": "function",
                "function": {"name": name, "arguments": raw}}
        label = validate_result("", {"finish_reason": "tool_calls", "tool_calls": [call]},
                                tools, client.get("tool_choice"))
        if label:
            detail = schema_violation(tools, name, arguments)
            # ids, label and rule only - never argument values
            log.warning("client tool call rejected: run=%d call=%r tool=%r label=%s %s",
                        run_id, call_id[:40], str(name)[:40], label, detail)
            if label != "InvalidToolArguments":
                # a wrong or undeclared tool: "call it again" would only repeat it - fail closed
                raise ClientToolConflict(f"tool call is outside the declared schema [{label}]"
                                         + (f": {detail}" if detail else ""))
            raise ClientToolInvalidArguments(label, detail)
        meta = dict(job.result_meta or {})
        history = list(meta.get("client_tool_history") or [])
        if meta.get("client_tool") or len(history) >= MAX_CALLS or any(
            item["call_id"] == call_id for item in history
        ):
            raise ClientToolConflict("tool call already pending or limit reached")
        meta["client_tool"] = {"call_id": call_id, "name": name, "arguments": raw,
                               "deadline": (_now() + timedelta(seconds=get_settings().AGENT_TOOL_WAIT_S)).isoformat(),
                               "state": "waiting"}
        if client.get("subscription_first"):
            meta["client_tool_published"] = True
        job.result_meta = meta


async def submit_result(run_id: int, project_id: int, call_id: str,
                        success: bool, content: str, *, terminal: bool = False) -> bool:
    """Commit a same-project result once; identical retries return False. `terminal` is
    accepted only for the pending call of a tool the job declared in `terminal_tools`."""
    if len(content.encode()) > MAX_RESULT_BYTES:
        raise ValueError("tool result exceeds limit")
    digest = _digest(success, content, terminal)
    async with get_session() as s:
        job = (await s.execute(select(DeepJobRow).where(
            DeepJobRow.id == run_id, DeepJobRow.project_id == project_id
        ).with_for_update())).scalar_one_or_none()
        if job is None:
            raise LookupError("job not found")
        if job.status != "running" or job.capability not in SUBSCRIPTION_CAPABILITIES:
            raise ClientToolConflict("job is not waiting for a client tool")
        run = await s.get(AgentRunRow, run_id)
        if run is None or run.cancel_requested:
            raise ClientToolConflict("job was cancelled")
        meta = dict(job.result_meta or {})
        if any(item["call_id"] == call_id and item["digest"] == digest for item in
               meta.get("client_tool_history") or []):
            return False
        call = dict(meta.get("client_tool") or {})
        if call.get("call_id") != call_id:
            raise ClientToolConflict("call id does not match the pending tool")
        if call.get("state") == "ready":
            if call.get("digest") == digest:
                return False
            raise ClientToolConflict("a different result was already submitted")
        if call.get("state") != "waiting" or _now() >= datetime.fromisoformat(call["deadline"]):
            raise ClientToolConflict("tool call expired")
        terminal_tools = ((job.request or {}).get("client_job") or {}).get("terminal_tools") or []
        if terminal and not success:
            raise ClientToolConflict("a failed tool result cannot be terminal output")
        if terminal and call.get("name") not in terminal_tools:
            raise ClientToolConflict("terminal is allowed only for a declared terminal output tool")
        call.update(state="ready", success=success, content=content, digest=digest,
                    terminal=terminal)
        meta["client_tool"] = call
        job.result_meta = meta
        return True


async def take_result(run_id: int, call_id: str,
                      fences: tuple[Lease, ...] = ()) -> tuple[bool, str, bool] | None:
    """Worker consumes a committed result -> (success, content, terminal) and retains only its
    digest (and the terminal mark) for replay checks."""
    async with get_session() as s:
        for lease in fences:
            await check_fence(s, lease)
        job = (await s.execute(select(DeepJobRow).where(DeepJobRow.id == run_id)
                               .with_for_update())).scalar_one_or_none()
        if job is None or job.status != "running":
            raise ClientToolConflict("job stopped while waiting for a tool")
        run = await s.get(AgentRunRow, run_id)
        if run is None or run.cancel_requested:
            raise ClientToolCancelled("job was cancelled")
        meta = dict(job.result_meta or {})
        call = dict(meta.get("client_tool") or {})
        if call.get("call_id") != call_id:
            raise ClientToolConflict("pending tool changed")
        if call.get("state") != "ready":
            # The deadline bounds the wait only: a result the client already got a 202 for is
            # delivered even if the worker's ~1s poll lands just after the deadline.
            if _now() >= datetime.fromisoformat(call["deadline"]):
                raise ClientToolConflict("tool call expired")
            return None
        terminal = bool(call.get("terminal"))
        result = bool(call["success"]), str(call["content"]), terminal
        history = list(meta.get("client_tool_history") or [])
        history.append({"call_id": call_id, "digest": call["digest"],
                        **({"terminal": True} if terminal else {})})
        meta["client_tool_history"] = history
        meta.pop("client_tool", None)
        job.result_meta = meta
        return result


async def clear_pending_call(run_id: int) -> None:
    """On lease loss, withdraw a still-waiting call so poll stops advertising it and
    submit_result refuses a result nobody will read. A `ready` call is kept: its result was
    already acknowledged with 202 and an identical retry must stay idempotent. A crash needs
    no call here: the terminal write in runs.py replaces result_meta."""
    async with get_session() as s:
        job = (await s.execute(select(DeepJobRow).where(DeepJobRow.id == run_id)
                               .with_for_update())).scalar_one_or_none()
        if job is None or job.status != "running":
            return
        meta = dict(job.result_meta or {})
        if (meta.get("client_tool") or {}).get("state") == "waiting":
            del meta["client_tool"]
            job.result_meta = meta
