"""Parser for the Claude Code CLI's JSON-lines output -> our typed events.

UNVERIFIED against the real CLIs (phase 4): the shapes below are written from the
public docs (Claude Code `-p --output-format stream-json`)
and must be re-checked against real output before the route is called ready.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aibroker.agent import events as ev
from aibroker.agent.adapter import BillingMode, StreamEvent
from aibroker.agent.billing import BILLING_REFUSED

log = logging.getLogger(__name__)
_EXEC_EVENT_TYPES = frozenset({"thread.started", "turn.started", "turn.completed", "turn.failed",
                               "item.started", "item.updated", "item.completed", "error"})
# Fixed allowlist of structural key names of `codex exec --json` events (top level and `item`):
# the keys CodexParser reads, plus candidate model fields this diagnostic exists to discover. Any
# other key is logged only as the constant "<key>" with a count - never its own text.
_EXEC_KNOWN_KEYS = frozenset({
    "type", "thread_id", "turn_id", "usage", "error", "message", "item", "id", "status", "text",
    "command", "aggregated_output", "exit_code", "changes", "path", "kind", "server", "tool",
    "arguments", "result", "input_tokens", "output_tokens", "total_tokens", "cached_input_tokens",
    "reasoning_output_tokens", "model", "model_provider", "modelProvider", "model_name", "model_slug",
    "reasoning_effort", "service_tier",
})
_MAX_LOGGED_SHAPES = 20
_QUOTA = re.compile(r"usage limit|quota|limit reached|rate.?limit|too many requests|"
                    r"credit balance|exceeded your|"
                    # Documented Claude Code caps ("You've hit your weekly limit"); a bare
                    # "context limit" / "session limit of 10 MB" is NOT quota.
                    r"hit your (?:weekly|session|5-hour|daily|opus|fable|sonnet) limit|"
                    r"\b(?:weekly|5-hour) limit reached", re.I)
# Model not usable on the subscription account. VERIFIED wordings (Claude Code errors page,
# https://code.claude.com/docs/en/errors.md): "There's an issue with the selected model",
# "Model ... not found", "Model ... is not a recognized model id", "Claude Opus is not available
# with the Claude Pro plan". UNVERIFIED (Codex, no fixture in this repo; recalled wording, keep it
# anchored): "The 'X' model is not supported when using Codex with a ChatGPT account".
# Deliberately NOT matched: bare "not available" / "unavailable" / "limit" text.
_MODEL_UNAVAILABLE = re.compile(
    r"issue with the selected model|"
    r"\bmodel\b[^\n]{0,80}\bis not a recognized model id|"
    # an id-like token must follow "Model": "Model Context Protocol server ... not found" and
    # "model output file not found" are NOT this error.
    r"\bmodel\s+['\"]?[\w.:/\[\]-]+['\"]?\s+not found\b|"
    r"\bnot available with the claude \w+ plan|"
    r"\bmodel is not supported when using codex with a chatgpt account", re.I)
_MAX_SCAN = 2000     # classify/parse only the head of a message: bounded work on hostile text
_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
_WEEKDAYS = {d: i for i, d in enumerate(("mon", "tue", "wed", "thu", "fri", "sat", "sun"))}
_RESETS = re.compile(
    r"resets?\s+(?:(?P<mon>[A-Za-z]{3})[a-z]*\.?\s+(?P<day>\d{1,2}),?\s+|"
    r"(?P<wd>[A-Za-z]{3})[a-z]*,?\s+)?"
    r"(?P<hour>\d{1,2})(?::(?P<min>\d{2}))?\s*(?P<ap>[ap]m)\s*(?:\((?P<tz>[^)]{0,300})\))?", re.I)
_TZ_TOKEN = re.compile(r"[A-Za-z_]+(?:/[A-Za-z_+-]+){0,2}")
# Codex (codex-rs UsageLimitReachedError): "... or try again at Dec 23rd, 2026 10:40 AM." on another
# day, "... or try again at 10:40 AM." the same day; prod 2026-12-18 (deep_jobs of project 21).
_TRY_AGAIN_AT = re.compile(
    r"try again at\s+(?:(?P<mon>[A-Za-z]{3,9})\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s+"
    r"(?:(?P<year>\d{4}),?\s+)?)?(?P<hour>\d{1,2})(?::(?P<min>\d{2}))?\s*(?P<ap>[ap]\.?m\.?)",
    re.I)
_RELATIVE = re.compile(
    r"\bin\s+~?((?:\d+\s*(?:days?|d|hours?|hrs?|h|minutes?|mins?|m)\b[\s,]*(?:and\s+)?){1,4})",
    re.I)
_RELATIVE_PART = re.compile(r"(\d+)\s*(days?|d|hours?|hrs?|h|minutes?|mins?|m)\b", re.I)
_UNIT_STEP = {"d": timedelta(days=1), "h": timedelta(hours=1), "m": timedelta(minutes=1)}
_ISO_STAMP = re.compile(
    r"(?:resets?|try again|retry)\s+(?:at|after)?\s*"
    r"(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)", re.I)


_SANDBOX = re.compile(
    r"bwrap:|landlock|seccomp|no permissions to create a new namespace|user namespace|"
    r"sandbox (?:could not|couldn't|failed|is unavailable|error|denied to start)|"
    r"failed to (?:apply|create|enter|set up) (?:the )?sandbox", re.IGNORECASE)


def sandbox_failure(text: str) -> bool:
    """True when `text` says the Codex sandbox could not be applied (landlock / seccomp / user
    namespace / bwrap). Such a run fails closed as `sandbox_unavailable` - never retried without
    the sandbox. Wording UNVERIFIED beyond the bwrap message seen on the pinned image."""
    return bool(_SANDBOX.search(text or ""))


def classify_failure(message: str) -> str:
    """quota_exhausted for limit/quota wording (checked first), model_unavailable for a model the
    account cannot use, else cli_error. Never triggers a fallback; only quota is ever waited."""
    head = (message or "")[:_MAX_SCAN]
    if _QUOTA.search(head):
        return "quota_exhausted"
    return "model_unavailable" if _MODEL_UNAVAILABLE.search(head) else "cli_error"


_KILLED = (-9, -15)     # SIGKILL (also the kernel out of memory), SIGTERM


def exit_failure(message: str, returncode: int) -> str:
    """classify_failure of a process that ended without its own result. Killed from outside with nothing
    better known: cli_killed. Not worker_lost: a caller resumes that one at once, and a task that has used up
    the memory would do it again. A crash of the CLI stays cli_error."""
    found = classify_failure(message)
    return "cli_killed" if found == "cli_error" and returncode in _KILLED else found


# The longest subscription limit is weekly: a reset further ahead than this is a stale or
# misread date (e.g. a past "Dec 31" pushed a year forward), never a confirmed pause.
_MAX_CONFIRMED_AHEAD = timedelta(days=8)


def parse_reset(message: str, now: datetime | None = None,
                local_tz: tzinfo | None = None) -> tuple[str | None, bool]:
    """(ISO UTC reset, confirmed) from a quota message, or (None, False).

    Confirmed = the message pins the instant without guessing: `|<epoch>`, an ISO stamp with an
    offset, a relative 'in N days/hours/minutes', or a clock time with an explicit zone (or the
    configured CLI zone `local_tz`) that lies ahead without rolling a past time forward, at most
    8 days ahead. Everything else (no zone, a time-only phrase already past, a far-rolled date)
    is only an ESTIMATE: callers keep the short backoff and show the estimate.
    Forms: Codex 'try again at Dec 23rd, 2026 10:40 AM' / 'try again at 10:40 AM' (the only form
    seen in prod, 2026-10..12, Codex prints its local time without a zone) and Claude
    'resets Oct 15, 8pm (Europe/Kyiv)' / 'resets Mon 12:00am' / 'resets 8pm (UTC)'."""
    now = now or datetime.now(UTC)
    message = (message or "")[:_MAX_SCAN]
    m = re.search(r"\|\s*(\d{10})\b", message)
    if m:
        return datetime.fromtimestamp(int(m.group(1)), UTC).isoformat(), True
    m = _ISO_STAMP.search(message)
    if m:
        with contextlib.suppress(ValueError):
            at = datetime.fromisoformat(m.group(1).replace("Z", "+00:00"))
            if at.tzinfo is None:
                return at.replace(tzinfo=UTC).isoformat(), False
            return _checked(at, now, True)
    found = _parse_try_again_at(message, now, local_tz)
    if found is not None:
        return found
    delta = _parse_relative(message)
    if delta is not None:
        return (now + delta).isoformat(), True
    return _parse_resets_clock(message, now) or (None, False)


def parse_reset_at(message: str, now: datetime | None = None,
                   local_tz: tzinfo | None = None) -> str | None:
    """The CONFIRMED reset time of a quota message (ISO UTC), else None (see parse_reset)."""
    at, confirmed = parse_reset(message, now, local_tz or cli_tz())
    return at if confirmed else None


def parse_reset_estimate(message: str, now: datetime | None = None,
                         local_tz: tzinfo | None = None) -> str | None:
    """A reset time read from the message but NOT confirmed (no zone, past time rolled forward,
    stale date): shown for visibility, never used as a pause."""
    at, confirmed = parse_reset(message, now, local_tz or cli_tz())
    return None if confirmed else at


def cli_tz() -> tzinfo | None:
    """The zone the subscription CLIs print local times in (AGENT_CLI_TZ, an IANA name set by the
    operator for the worker containers), or None when unknown."""
    from aibroker.config import get_settings

    name = (get_settings().AGENT_CLI_TZ or "").strip()
    if not name:
        return None
    if name.upper() in ("UTC", "GMT", "Z"):
        return UTC
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        log.error("AGENT_CLI_TZ=%r is not a known zone: CLI reset times stay estimates", name)
        return None


def _checked(at: datetime, now: datetime, confirmed: bool) -> tuple[str, bool]:
    """Confirmed only when ahead of `now` and at most _MAX_CONFIRMED_AHEAD away."""
    ok = confirmed and now <= at <= now + _MAX_CONFIRMED_AHEAD
    return at.astimezone(UTC).isoformat(), ok


def _parse_relative(message: str) -> timedelta | None:
    """'in 30 minutes' / 'in 2 hours' / 'in 4 days 3 hours 12 minutes' / 'in 1h 30m' -> delta."""
    m = _RELATIVE.search(message)
    if not m:
        return None
    total = timedelta()
    for amount, unit in _RELATIVE_PART.findall(m.group(1)):
        total += int(amount) * _UNIT_STEP[unit.lower()[0]]
    return total or None


def _parse_try_again_at(message: str, now: datetime,
                        tz: tzinfo | None) -> tuple[str, bool] | None:
    """Codex 'try again at Dec 23rd, 2026 10:40 AM' / 'try again at 10:40 AM' in the CLI's local
    zone `tz`. Confirmed only with a known zone and an explicit date ahead (at most 8 days); a
    time-only phrase or an unknown zone (read as UTC) is an estimate. A yearless past date rolls
    into next year: Dec 30 -> 'Jan 2nd' stays near, a stale date lands far ahead (unconfirmed)."""
    m = _TRY_AGAIN_AT.search(message)
    if not m or not 1 <= int(m["hour"]) <= 12:
        return None
    hour = int(m["hour"]) % 12 + (12 if m["ap"][0].lower() == "p" else 0)
    minute = int(m["min"] or 0)
    zone = tz or UTC
    local_now = now.astimezone(zone)
    rolled = False
    try:
        if m["mon"]:
            mon = _MONTHS.get(m["mon"][:3].lower())
            if mon is None:
                return None
            year = int(m["year"]) if m["year"] else local_now.year
            at = datetime(year, mon, int(m["day"]), hour, minute, tzinfo=zone)
            if not m["year"] and at < local_now:   # Dec -> Jan; a stale date lands far ahead
                at = at.replace(year=at.year + 1)
        else:
            at = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if at < local_now:
                at, rolled = at + timedelta(days=1), True
    except ValueError:
        return None
    return _checked(at, now, tz is not None and bool(m["mon"]) and not rolled)


def _parse_resets_clock(message: str, now: datetime) -> tuple[str, bool] | None:
    """'resets Oct 15, 8pm (UTC)' / 'resets Mon 12:00am' / 'resets 8:30am (UTC)' -> ISO UTC.
    No date: today if still ahead, else tomorrow (an estimate). Weekday: next such day at that
    time. A past date means next year (an estimate). No zone -> UTC as an estimate; a
    malformed/unknown zone -> None. Confirmed needs the explicit zone and no roll-forward."""
    m = _RESETS.search(message)
    if not m or not 1 <= int(m["hour"]) <= 12:
        return None
    tzname = (m["tz"] or "UTC").strip()
    if len(tzname) > 64 or not _TZ_TOKEN.fullmatch(tzname):
        return None
    try:
        tz = UTC if tzname.upper() in ("UTC", "GMT", "Z") else ZoneInfo(tzname)
    except (ZoneInfoNotFoundError, ValueError, OSError):   # OSError: "America" is a directory
        return None
    hour = int(m["hour"]) % 12 + (12 if m["ap"].lower() == "pm" else 0)
    minute = int(m["min"] or 0)
    local_now = now.astimezone(tz)
    rolled = False
    try:
        if m["mon"]:
            mon = _MONTHS.get(m["mon"].lower())
            if mon is None:
                return None
            at = datetime(local_now.year, mon, int(m["day"]), hour, minute, tzinfo=tz)
            if at < local_now:   # Dec -> Jan; a stale date lands far ahead and stays unconfirmed
                at = at.replace(year=at.year + 1)
        else:
            at = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if m["wd"]:
                wd = _WEEKDAYS.get(m["wd"].lower())
                if wd is None:
                    return None
                at += timedelta(days=(wd - local_now.weekday()) % 7)
            if at < local_now:
                at += timedelta(days=7 if m["wd"] else 1)
                rolled = not m["wd"]   # a weekday reset is always "the next one"
    except ValueError:
        return None
    return _checked(at, now, m["tz"] is not None and not rolled)


def _json(line: str) -> dict[str, Any] | None:
    line = line.strip()
    if not line.startswith("{"):
        return None
    try:
        data = json.loads(line)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


_FILE_TOOLS = {"Write": "created", "Edit": "modified", "MultiEdit": "modified",
               "NotebookEdit": "modified"}


class ClaudeParser:
    """`claude -p --output-format stream-json --verbose` messages: system/init, assistant,
    user (tool_result), result."""

    def __init__(self, workspace: str = "") -> None:
        self.workspace = workspace

    def _rel(self, path: str) -> str:
        if self.workspace and os.path.isabs(path):
            try:
                return os.path.relpath(path, self.workspace).replace("\\", "/")
            except ValueError:
                return path
        return path

    def feed(self, line: str) -> list[StreamEvent]:
        data = _json(line)
        if data is None:
            return []
        kind = data.get("type")
        if kind == "system" and data.get("subtype") == "init":
            src = data.get("apiKeySource")
            if src not in (None, "none"):   # runtime double-check of the billing route
                return [ev.RunFailed(error_class=BILLING_REFUSED,
                                     message=f"CLI reports apiKeySource={src!r}, not subscription")]
            out: list[StreamEvent] = []
            if data.get("session_id"):
                out.append(ev.SessionAssigned(session_id=str(data["session_id"])))
            observed = _observed(data.get("model"), "session_init", "claude.system.init")
            if observed:
                out.append(observed)
            return out
        if kind == "assistant":
            out = []
            observed = _observed((data.get("message") or {}).get("model"), "response",
                                 "claude.assistant.message")
            if observed:
                out.append(observed)
            for block in (data.get("message") or {}).get("content") or []:
                if block.get("type") == "text" and block.get("text"):
                    out.append(ev.MessageDelta(text=str(block["text"])))
                elif block.get("type") == "tool_use":
                    inp = block.get("input") or {}
                    out.append(ev.ToolCall(call_id=str(block.get("id")), name=str(block.get("name")),
                                           input=inp))
                    if block.get("name") in _FILE_TOOLS and inp.get("file_path"):
                        out.append(ev.FileChanged(path=self._rel(str(inp["file_path"])),
                                                  action=_FILE_TOOLS[block["name"]]))
            return out
        if kind == "user":
            content = (data.get("message") or {}).get("content")
            return [ev.ToolResult(call_id=str(b.get("tool_use_id")), ok=not b.get("is_error"),
                                  output=_text(b.get("content")))
                    for b in content or [] if isinstance(b, dict) and b.get("type") == "tool_result"]
        if kind == "result":
            u = data.get("usage") or {}
            out = [ev.Usage(input_tokens=u.get("input_tokens"), output_tokens=u.get("output_tokens"),
                            cache_read_tokens=u.get("cache_read_input_tokens"),
                            cache_write_tokens=u.get("cache_creation_input_tokens"),
                            cache_in_input=False,
                            turns=data.get("num_turns"))]
            text = str(data.get("result") or "")
            if data.get("is_error") or str(data.get("subtype", "success")).startswith("error"):
                msg = text or str(data.get("subtype"))
                out.append(ev.RunFailed(error_class=classify_failure(msg), message=msg[:2000],
                                        reset_at=parse_reset_at(msg),
                                        reset_estimate=parse_reset_estimate(msg)))
            else:
                out.append(ev.RunCompleted(final_text=text))
            return out
        return []

    def finish(self, returncode: int, stderr_tail: str = "") -> StreamEvent:
        msg = stderr_tail.strip() or f"claude exited {returncode} without a result"
        return ev.RunFailed(error_class=exit_failure(msg, returncode), message=msg[:2000],
                            reset_at=parse_reset_at(msg),
                            reset_estimate=parse_reset_estimate(msg))


def _observed(model: Any, kind: Any, source: str) -> ev.ModelObserved | None:
    """A ModelObserved only for a real, non-empty string model; never fabricated."""
    if not isinstance(model, str) or not model.strip():
        return None
    if model.strip() == "<synthetic>":   # Claude Code's locally generated message, not an API one
        return None
    return ev.ModelObserved(model=model.strip()[:200], kind=kind, source=source)


def _text(content: Any) -> str:
    if isinstance(content, list):
        return "".join(str(b.get("text", "")) for b in content if isinstance(b, dict))
    return str(content or "")


def parse_claude_auth_details(text: str) -> tuple[str, str] | None:
    """(authMethod, apiProvider) from `claude auth status` JSON of a logged-in CLI, else None.
    Only these two non-secret fields are read."""
    data = _json(text)
    if data is None or not data.get("loggedIn") or not data.get("authMethod"):
        return None
    return str(data["authMethod"]), str(data.get("apiProvider") or "firstParty")


def parse_claude_auth_status(text: str) -> BillingMode:
    """`claude auth status` JSON -> subscription only for a claude.ai login on first party."""
    data = _json(text)
    if data is None or not data.get("loggedIn"):
        return "unknown"
    method, provider = data.get("authMethod"), data.get("apiProvider") or "firstParty"
    if method == "claude.ai" and provider == "firstParty":
        return "subscription"
    return "api" if method in ("api_key", "console", "oauth_token") or provider != "firstParty" \
        else "unknown"


class CodexParser:
    """`codex exec --json` JSONL: thread.started, item.completed (agent_message, command_execution,
    file_change, mcp_tool_call), turn.completed(usage), turn.failed, error. Shapes from the public
    docs (UNVERIFIED against a real run); quota wording is classified by `classify_failure`."""

    def __init__(self) -> None:
        self.final_text = ""
        self.turn_done = False
        self.error: str | None = None
        self._calls = 0
        self._shapes: set[str] = set()
        self._shapes_dropped = 0

    @staticmethod
    def _safe_keys(names: Any) -> list[str]:
        """Allowlisted key names (sorted); every other key is only counted as "<key>"."""
        keys = sorted({k for k in names if isinstance(k, str) and k in _EXEC_KNOWN_KEYS})
        other = sum(1 for k in names if not (isinstance(k, str) and k in _EXEC_KNOWN_KEYS))
        return keys + [f"<key>x{other}"] if other else keys

    def _log_shape(self, data: dict[str, Any]) -> None:
        """Diagnostics: log each distinct event shape once, KEY NAMES only (never values)."""
        raw = data.get("type")
        kind = raw if isinstance(raw, str) and raw in _EXEC_EVENT_TYPES else "<other>"
        keys = self._safe_keys(list(data))
        item = data.get("item")
        if kind.startswith("item.") and isinstance(item, dict):
            keys.append("item=" + ",".join(self._safe_keys(list(item))))
        shape = f"{kind}|{keys}"
        if shape in self._shapes:
            return
        if len(self._shapes) >= _MAX_LOGGED_SHAPES:
            self._shapes_dropped += 1      # reported once by finish(); nothing else is logged
            return
        self._shapes.add(shape)
        log.info("codex exec event keys type=%s keys=%s", kind, keys)

    def feed(self, line: str) -> list[StreamEvent]:
        data = _json(line)
        if data is None:
            return []
        self._log_shape(data)
        kind = data.get("type")
        if kind == "thread.started" and data.get("thread_id"):
            return [ev.SessionAssigned(session_id=str(data["thread_id"]))]
        if kind == "turn.completed":
            self.turn_done = True
            u = data.get("usage") or {}
            return [ev.Usage(input_tokens=u.get("input_tokens"), output_tokens=u.get("output_tokens"),
                             total_tokens=u.get("total_tokens"),
                             cache_read_tokens=u.get("cached_input_tokens"), cache_in_input=True,
                             reasoning_tokens=u.get("reasoning_output_tokens"), turns=1)]
        if kind == "turn.failed":
            self.error = str((data.get("error") or {}).get("message") or "turn failed")
            return []
        if kind == "error":
            self.error = str(data.get("message") or "error")
            return []
        if kind == "item.completed":
            return self._item(data.get("item") or {})
        return []

    def _item(self, item: dict[str, Any]) -> list[StreamEvent]:
        t = item.get("type")
        if t == "error":
            # Codex exec serializes the app-server ModelRerouted notification as an error item,
            # not a top-level error. Do not accept a subsequent answer from a different model.
            message = item.get("message")
            model_id = r"[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,127}"
            if isinstance(message, str) and re.match(
                rf"model rerouted: {model_id} -> {model_id} \(", message
            ):
                return [ev.RunFailed(error_class="model_rerouted",
                                     message="Codex reported a model reroute")]
        if t == "agent_message":
            self.final_text = str(item.get("text") or "")
            return [ev.MessageDelta(text=self.final_text)]
        if t in ("command_execution", "mcp_tool_call"):
            self._calls += 1
            cid = str(item.get("id") or f"call-{self._calls}")
            name = "shell" if t == "command_execution" else str(item.get("tool") or "mcp")
            inp = {"command": item.get("command")} if t == "command_execution" else \
                {"arguments": item.get("arguments")}
            ok = item.get("exit_code", 0) in (0, None) and item.get("status") != "failed"
            out = str(item.get("aggregated_output") or item.get("result") or "")
            events: list[StreamEvent] = [ev.ToolCall(call_id=cid, name=name, input=inp),
                                         ev.ToolResult(call_id=cid, ok=bool(ok), output=out)]
            if not ok and sandbox_failure(out):      # the sandbox could not be applied: stop, fail closed
                events.append(ev.RunFailed(error_class="sandbox_unavailable", message=out[:500]))
            return events
        if t == "file_change":
            kinds = {"add": "created", "update": "modified", "delete": "deleted"}
            return [ev.FileChanged(path=str(c.get("path")), action=kinds.get(c.get("kind"), "modified"))
                    for c in item.get("changes") or [] if c.get("path")]
        return []

    def finish(self, returncode: int, stderr_tail: str = "") -> StreamEvent:
        if self._shapes_dropped:
            log.info("codex exec event shapes capped at %d (dropped %d)",
                     _MAX_LOGGED_SHAPES, self._shapes_dropped)
        if self.turn_done and returncode == 0 and self.error is None:
            return ev.RunCompleted(final_text=self.final_text)
        msg = self.error or stderr_tail.strip() or f"codex exited {returncode} without a finished turn"
        if sandbox_failure(msg) or sandbox_failure(stderr_tail):
            return ev.RunFailed(error_class="sandbox_unavailable", message=msg[:2000])
        found = classify_failure(msg) if self.error else exit_failure(msg, returncode)
        return ev.RunFailed(error_class=found, message=msg[:2000],
                            reset_at=parse_reset_at(msg),
                            reset_estimate=parse_reset_estimate(msg))


def parse_codex_login_status(text: str) -> BillingMode:
    """`codex login status` text -> "subscription" only when it states a ChatGPT login (exact
    wording UNVERIFIED, so anything else is "unknown"); an API-key login is "api"."""
    low = text.lower()
    if "api key" in low or "apikey" in low:
        return "api"
    return "subscription" if "chatgpt" in low and "not logged in" not in low else "unknown"
