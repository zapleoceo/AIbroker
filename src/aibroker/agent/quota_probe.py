"""Asks the worker's own CLI how much of its subscription windows is used. No model turn runs.

Codex: `account/rateLimits/read` over `codex app-server`. Claude: the `get_usage` control request
of a `claude -p` stream-json session that never gets a prompt. Both shapes are taken from the
pinned versions' own protocol types (codex 0.171, agent SDK 0.3.354), UNVERIFIED on a real login.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from aibroker.agent.login_probe import _codex_probe, kill_group
from aibroker.agent.real_cli import cli_env
from aibroker.agent.settings_guard import settings_problem

log = logging.getLogger(__name__)
QUOTA_TIMEOUT_S = 40.0
EXIT_GRACE_S = 5.0
MAX_FRAME_BYTES = 4 << 20      # the `initialize` answer lists every command and model
PROBE_CWD = "/tmp"
_CODEX_WINDOWS = {300: "5h", 7 * 24 * 60: "week"}
_CLAUDE_WINDOWS = {"five_hour": "5h", "seven_day": "week"}
_CLAUDE_ARGS = ("-p", "--input-format", "stream-json", "--output-format", "stream-json",
                "--verbose", "--setting-sources=user", "--strict-mcp-config", "--tools", "")


def _window(name: str, used: Any, resets_at: datetime | None) -> dict[str, Any] | None:
    """None without a number or a reset time: a window that has not started has neither."""
    if (isinstance(used, bool) or not isinstance(used, int | float) or not math.isfinite(used)
            or used < 0 or resets_at is None):
        return None
    return {"window": name, "percent_used": min(float(used), 100.0),
            "resets_at": resets_at.astimezone(UTC).isoformat()}


def _epoch(value: Any) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    try:
        return datetime.fromtimestamp(value, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _iso(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    return at if at.tzinfo is not None else None


def parse_codex_limits(result: dict[str, Any]) -> list[dict[str, Any]] | None:
    """The 5-hour and weekly windows of the `codex` limit; other lengths and limits are left out.
    A weekly window next to an explicit null means the plan has no 5-hour window: it is returned as
    `not_applicable`. None when the answer holds no rate limits at all."""
    by_id = result.get("rateLimitsByLimitId")
    limits = by_id.get("codex") if isinstance(by_id, dict) else None
    if not isinstance(limits, dict):
        limits = result.get("rateLimits")
    if not isinstance(limits, dict):
        return None
    found: dict[str, dict[str, Any]] = {}
    for raw in (limits.get("primary"), limits.get("secondary")):
        if not isinstance(raw, dict) or not isinstance(raw.get("windowDurationMins"), int):
            continue
        name = _CODEX_WINDOWS.get(raw["windowDurationMins"])
        window = _window(name, raw.get("usedPercent"), _epoch(raw.get("resetsAt"))) if name else None
        if window:
            found[window["window"]] = window
    pair = [limits.get(key, {}) for key in ("primary", "secondary")]     # a missing key is not null
    if "week" in found and None in pair:
        found["5h"] = {"window": "5h", "not_applicable": True}
    return [found[name] for name in sorted(found)]


def parse_claude_usage(answer: dict[str, Any]) -> list[dict[str, Any]] | None:
    """The two account-wide windows of a `get_usage` answer; one-model windows are left out.
    [] when plan limits do not apply to this login, None when the CLI could not read them now."""
    if answer.get("rate_limits_available") is False:
        return []
    limits = answer.get("rate_limits")
    if not isinstance(limits, dict):
        return None
    windows = []
    for key, name in _CLAUDE_WINDOWS.items():
        raw = limits.get(key)
        if isinstance(raw, dict) and (
                window := _window(name, raw.get("utilization"), _iso(raw.get("resets_at")))):
            windows.append(window)
    return windows


async def _codex_limits(binary: str) -> dict[str, Any] | None:
    async with _codex_probe(binary) as rpc:
        return await rpc.request(2, "account/rateLimits/read",
                                 {"excludeResetCreditDetails": True}) if rpc else None


async def _claude_request(proc: asyncio.subprocess.Process, request_id: str,
                          request: dict[str, Any]) -> dict[str, Any] | None:
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write((json.dumps({"type": "control_request", "request_id": request_id,
                                  "request": request}) + "\n").encode())
    await proc.stdin.drain()
    while raw := await proc.stdout.readline():
        with contextlib.suppress(ValueError):
            message = json.loads(raw)
            if not isinstance(message, dict) or message.get("type") != "control_response":
                continue
            response = message.get("response")
            if isinstance(response, dict) and response.get("request_id") == request_id:
                answer = response.get("response")
                return ((answer if isinstance(answer, dict) else {})
                        if response.get("subtype") == "success" else None)
    return None


@dataclass(frozen=True, slots=True)
class ClaudeSession:
    """A `claude -p` stream-json process that never gets a prompt, so no turn can start."""
    proc: asyncio.subprocess.Process
    initialized: dict[str, Any]


@contextlib.asynccontextmanager
async def claude_session(binary: str) -> AsyncIterator[ClaudeSession | None]:
    """An initialized control session, or None when the CLI refused it."""
    env = cli_env()
    if settings_problem(env.get("CLAUDE_CONFIG_DIR"), PROBE_CWD):
        yield None             # the same refusal as a run: user settings could start a process
        return
    proc = await asyncio.create_subprocess_exec(
        binary, *_CLAUDE_ARGS, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, env=env, cwd=PROBE_CWD, limit=MAX_FRAME_BYTES,
        start_new_session=True)
    try:
        answer = await _claude_request(proc, "probe-init", {"subtype": "initialize",
                                                            "hooks": None})
        yield ClaudeSession(proc, answer) if answer is not None else None
        # Let it exit by itself: a CLI killed during a token refresh leaves its lock behind.
        assert proc.stdin is not None
        proc.stdin.close()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), EXIT_GRACE_S)
    finally:
        await kill_group(proc)


async def _claude_usage(binary: str) -> dict[str, Any] | None:
    async with claude_session(binary) as session:
        return await _claude_request(session.proc, "quota-usage", {
            "subtype": "get_usage", "skip_behaviors": True}) if session else None


async def probe_quota(provider: str) -> list[dict[str, Any]] | None:
    """Used windows as `{window, percent_used, resets_at}`; [] when the provider names none,
    None when the CLI gave no usable answer."""
    claude = provider == "claude-sub"
    try:
        answer = await asyncio.wait_for(
            _claude_usage("claude") if claude else _codex_limits("codex"), QUOTA_TIMEOUT_S)
    except (TimeoutError, OSError, ValueError) as exc:
        log.warning("quota read of %s failed: %s", provider, type(exc).__name__)
        return None
    if answer is None:
        return None
    return parse_claude_usage(answer) if claude else parse_codex_limits(answer)
