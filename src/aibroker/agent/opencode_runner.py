"""What the agent-opencode container knows about one task of the OpenCode CLI: reading the CLI's answers,
the spend checks and the events for the api (docs/opencode-login.md, "Running a task").

Standard library only, like opencode_box.py, which starts the processes. The text the model wrote and its
tool calls leave this file; the CLI's own errors do not, only fixed codes.
"""
from __future__ import annotations

import asyncio
import base64
import json
import math
import os
import re
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

PROVIDER = "opencode-go"
MODEL = re.compile(rf"{PROVIDER}/[A-Za-z0-9][A-Za-z0-9._:-]{{0,100}}")
LIMITS_PATH = "/api/experimental/usage/limits"
ANSWER_LIMIT = 8 * 1024 * 1024
OUTPUT_LIMIT = 16 * 1024            # characters of one tool output or argument
POLL_LIMIT = 1024 * 1024            # characters of events in one answer
# The same caps as the executor's for the files of a run (AGENT_FILE*): more would be dropped there.
FILES_MAX, FILE_LIMIT, FILES_LIMIT = 20, 256 * 1024, 1024 * 1024
_WINDOWS = (("5h", "rolling"), ("week", "weekly"), ("month", "monthly"))


class Refused(Exception):
    """The request was not carried out; `args[0]` is a fixed code."""


# ─── the CLI's own server ────────────────────────────────────────────────────


@dataclass(frozen=True)
class Server:
    """The CLI's server of one run: on the loopback, behind a password made for this run."""
    url: str
    password: str

    async def ask(self, method: str, path: str) -> Any:
        return await asyncio.to_thread(self._ask, method, path)

    def _ask(self, method: str, path: str) -> Any:
        token = base64.b64encode(f"opencode:{self.password}".encode()).decode()
        request = urllib.request.Request(self.url + path, method=method,
                                         headers={"Authorization": f"Basic {token}"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=20) as reply:
                body = reply.read(ANSWER_LIMIT + 1)
            return json.loads(body) if body else None
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise Refused("no_answer") from exc


def server_url(line: bytes) -> str:
    """The address in the first line `opencode serve --stdio` prints."""
    try:
        url = json.loads(line)["url"]
        parts = urlsplit(url)
        if parts.scheme != "http" or parts.hostname != "127.0.0.1" or not parts.port:
            raise ValueError("not on the loopback")
    except (ValueError, KeyError, TypeError) as exc:
        raise Refused("cli_failed") from exc
    return f"http://127.0.0.1:{parts.port}"


# ─── limits and spend ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Limits:
    windows: list[dict[str, Any]]       # as agent/quota_probe.py returns them
    reset_at: str | None                # set when a window is used up: when all of them are free again
    paid_budget: bool                   # a budget above $0: the workspace allows paid usage

    @property
    def problem(self) -> str | None:
        if self.paid_budget:
            return "balance_open"
        return "limit" if self.reset_at else None

    def view(self) -> dict[str, Any]:
        return {"windows": self.windows, "reset_at": self.reset_at}


def _number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value) or value < 0:
        raise ValueError("not a number")
    return float(value)


def read_limits(answer: Any) -> Limits:
    """All three windows of the Go subscription, or Refused: a run needs to know every one of them."""
    try:
        info = answer["data"]
        windows, resets = [], []
        for name, key in _WINDOWS:
            meter = info["go"][key]
            percent = _number(meter["percent"])
            reset = datetime.fromtimestamp(_number(meter["resetsAt"]) / 1000, UTC)
            windows.append({"window": name, "percent_used": min(percent, 100.0),
                            "resets_at": reset.isoformat()})
            if meter["limited"] is not False or percent >= 100:
                resets.append(reset)
        # No budget at all is accepted: the CLI does not report "Use balance", the owner confirmed it is off.
        paid = any([_number(b["limit"]) > 0 for b in info["budgets"]])
    except (KeyError, TypeError, ValueError, OverflowError, OSError) as exc:
        raise Refused("no_limits") from exc
    return Limits(windows, max(resets).isoformat() if resets else None, paid)


async def ask_limits(server: Server) -> Limits:
    try:
        return read_limits(await server.ask("GET", LIMITS_PATH))
    except Refused as exc:
        raise Refused("no_limits") from exc


def error_code(error: Any) -> str:
    """Our code for an error of the CLI. A budget refusal means that the request was about to be paid."""
    error = error if isinstance(error, dict) else {}
    kind = error.get("type")
    if (kind in ("provider.budget-limit", "provider.model-budget-limit") or error.get("status") == 402
            or "go_balance" in json.dumps(error)):
        return "balance"
    return {"provider.go-limit": "limit", "provider.quota": "limit", "provider.auth": "needs_auth",
            "provider.go-access": "needs_auth", "provider.no-route": "model"}.get(str(kind), "model_failed")


async def audit(server: Server, session: str | None) -> tuple[str | None, set[str]]:
    """(what is wrong with the spend, models that answered) from the CLI's own record of the run. Every
    session is this run's: they are deleted before and after it."""
    models: set[str] = set()
    try:
        sessions = (await server.ask("GET", "/api/session?limit=200"))["data"]
        if session is not None and session not in [s["id"] for s in sessions]:
            return "unverified", models
        for item in sessions:
            if _number(item["cost"]) > 0:
                return "balance", models
            path = f"/api/session/{quote(item['id'], safe='')}/message?limit=200"
            page = await server.ask("GET", path)
            while True:
                for message in page["data"]:
                    if message["type"] == "assistant" or message.get("model"):
                        model = message["model"]
                        if model["providerID"] != PROVIDER:
                            return "provider", models
                        models.add(str(model["id"]))
                if not (cursor := (page.get("cursor") or {}).get("next")):
                    break
                page = await server.ask("GET", f"{path}&cursor={quote(cursor, safe='')}")
    except (Refused, KeyError, TypeError, ValueError, AttributeError):
        return "unverified", models
    return None, models


async def forget_sessions(server: Server) -> None:
    """The tasks' texts do not stay beside the login."""
    try:
        for item in (await server.ask("GET", "/api/session?limit=200"))["data"]:
            await server.ask("DELETE", f"/api/session/{quote(item['id'], safe='')}")
    except (KeyError, TypeError) as exc:
        raise Refused("no_answer") from exc


# ─── one run ─────────────────────────────────────────────────────────────────


def _clip(value: Any) -> Any:
    if isinstance(value, str):
        return value if len(value) <= OUTPUT_LIMIT else value[:OUTPUT_LIMIT] + "…"
    if isinstance(value, dict | list) and len(text := json.dumps(value)) > OUTPUT_LIMIT:
        return {"clipped": text[:OUTPUT_LIMIT]} if isinstance(value, dict) else text[:OUTPUT_LIMIT]
    return value


@dataclass
class Run:
    id: int
    model: str
    prompt: str = field(repr=False)
    events: list[dict[str, Any]] = field(default_factory=list, repr=False)
    dropped: int = 0                    # events the api has already taken
    over: bool = False
    settling: bool = False
    steps: int = 0
    session: str | None = None
    spend: str | None = None            # balance | provider | unverified: outranks any other end
    reset_at: str | None = None
    cancelled: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    polled: float = field(default_factory=time.monotonic)
    started: float = field(default_factory=time.monotonic)

    def add(self, kind: str, **values: Any) -> None:
        self.events.append({"type": kind, **values})

    def end(self, error: str | None) -> None:
        self.prompt = ""
        self.add("end", error=error, reset_at=self.reset_at)
        self.over = True
        print(f"run {self.id} ended {error or 'ok'}", flush=True)

    def poll(self, after: int) -> dict[str, Any]:
        """The events behind number `after`; the ones before it are forgotten."""
        self.polled = time.monotonic()
        done = min(max(after - self.dropped, 0), len(self.events))
        del self.events[:done]
        self.dropped += done
        out: list[dict[str, Any]] = []
        size = 0
        for event in self.events:
            size += len(json.dumps(event))
            if out and size > POLL_LIMIT:
                break
            out.append(event)
        return {"events": out, "next": self.dropped + len(out)}

    def set_limits(self, limits: Limits) -> None:
        self.reset_at = limits.reset_at
        self.add("limits", windows=limits.windows)

    def feed(self, line: bytes) -> None:
        """One line of `opencode run --format json`. Refused ends the run."""
        try:
            item = json.loads(line)
        except ValueError:
            return
        if not isinstance(item, dict):
            return
        if self.session is None and isinstance(item.get("sessionID"), str) and item["sessionID"]:
            self.session = item["sessionID"]
            self.add("session", id=self.session[:128])
        kind, part = item.get("type"), item.get("part")
        part = part if isinstance(part, dict) else {}
        if kind == "text" and isinstance(part.get("text"), str):
            self.add("text", text=part["text"])
        elif kind == "tool_use":
            self._tool(part)
        elif kind == "step_finish":
            self._step(part)
        elif kind in ("error", "retry"):
            code = error_code(item.get("error"))
            if code == "balance":
                self.spend = code
            if kind == "error" or code in ("balance", "limit"):
                raise Refused(code)

    def _tool(self, part: dict[str, Any]) -> None:
        state = part.get("state")
        state = state if isinstance(state, dict) else {}
        ok = state.get("status") == "completed"
        given = state.get("input")
        self.add("tool", id=str(part.get("id"))[:200], name=str(part.get("tool"))[:200], ok=ok,
                 input=_clip(given if isinstance(given, dict) else {}),
                 output=_clip(str(state.get("output" if ok else "error") or "")))

    def _step(self, part: dict[str, Any]) -> None:
        """`cost` is what OpenCode charged: 0 for usage inside the subscription."""
        self.steps += 1
        tokens = part.get("tokens")
        if isinstance(tokens, dict):
            self.add("usage", tokens=tokens)
        try:
            self.spend = "balance" if _number(part.get("cost")) > 0 else None
        except ValueError:
            self.spend = "unverified"
        if self.spend:
            raise Refused(self.spend)


def work_files(root: Path) -> Iterator[tuple[str, Path]]:
    for folder, _, names in os.walk(root):
        for name in sorted(names):
            path = Path(folder, name)
            if path.is_file() and not path.is_symlink():
                yield path.relative_to(root).as_posix(), path


def add_files(run: Run, root: Path) -> None:
    """The files the task left, as events; `data` is None for one over a cap."""
    left = FILES_LIMIT
    for number, (name, path) in enumerate(work_files(root)):
        if number >= 5 * FILES_MAX:
            break
        size, data = path.stat().st_size, None
        if number < FILES_MAX and size <= min(FILE_LIMIT, left):
            data = base64.b64encode(path.read_bytes()).decode()
            left -= size
        run.add("file", path=name, data=data)
