"""What the agent-opencode container knows about one task of the OpenCode CLI: reading the CLI's answers,
the limits and the events for the api (docs/opencode-login.md, "Running a task").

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
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from aibroker.agent.opencode_tools import PREFIX, ToolServer

PROVIDER = "opencode-go"
MODEL = re.compile(rf"{PROVIDER}/[A-Za-z0-9][A-Za-z0-9._:-]{{0,100}}")
LIMITS_PATH = "/api/experimental/usage/limits"
MODELS_PATH = "/api/model"
MODELS_TRIES = 20
MODELS_PAUSE_S = 1.0
_MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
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
    space: Path                         # the folder of its process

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


# ─── limits ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Limits:
    windows: list[dict[str, Any]]       # as agent/quota_probe.py returns them
    reset_at: str | None                # set when a window is used up: when all of them are free again
    measured_at: datetime | None = None
    overage_off: bool = False

    @property
    def problem(self) -> str | None:
        return "limit" if self.reset_at else None

    def view(self) -> dict[str, Any]:
        return {"windows": self.windows, "reset_at": self.reset_at,
                "measured_at": self.measured_at.isoformat() if self.measured_at else None}


def _number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value) or value < 0:
        raise ValueError("not a number")
    return float(value)


def read_limits(answer: Any, *, measured_at: datetime | None = None) -> Limits:
    """All three windows of the Go subscription, or Refused."""
    try:
        info = answer["data"]
        windows, resets = [], []
        for name, key in _WINDOWS:
            meter = info["go"][key]
            percent = _number(meter["percent"])
            reset = datetime.fromtimestamp(_number(meter["resetsAt"]) / 1000, UTC)
            limited = meter["limited"] is not False or percent >= 100
            windows.append({"window": name, "percent_used": min(percent, 100.0),
                            "resets_at": reset.isoformat(), "limited": limited})
            if limited:
                resets.append(reset)
    except (KeyError, TypeError, ValueError, OverflowError, OSError) as exc:
        raise Refused("no_limits") from exc
    # Only an explicit universal zero budget is proof; absent/unknown shapes are not.
    budgets = info.get("budgets")
    zero = bool(isinstance(budgets, list) and budgets
                and all(isinstance(b, dict) and type(b.get("limit")) in (int, float) and b["limit"] == 0
                        for b in budgets)
                and any(b.get("coverage") == "all" for b in budgets))
    return Limits(windows, max(resets).isoformat() if resets else None, measured_at, zero)


async def ask_limits(server: Server) -> Limits:
    try:
        started_at = datetime.now(UTC)
        return read_limits(await server.ask("GET", LIMITS_PATH), measured_at=started_at)
    except Refused as exc:
        raise Refused("no_limits") from exc


def read_models(answer: Any) -> list[dict[str, Any]]:
    """The text models of the subscription. The CLI may list models of other providers, which are paid
    apart from it: those are left out."""
    try:
        listed = answer["data"]
        out = {}
        for item in listed:
            name = item["id"]
            if (item["providerID"] != PROVIDER or item.get("enabled") is False or not isinstance(name, str)
                    or _MODEL_NAME.fullmatch(name) is None or "text" not in item["capabilities"]["output"]):
                continue
            context = (item.get("limit") or {}).get("context")
            out[name] = {"id": name, "context_tokens": context if type(context) is int and context > 0 else None}
    except (KeyError, TypeError, AttributeError) as exc:
        raise Refused("no_models") from exc
    return [out[name] for name in sorted(out)]


async def ask_models(server: Server) -> list[dict[str, Any]]:
    """The CLI fills its list in the first seconds after its start."""
    for _ in range(MODELS_TRIES):
        if models := read_models(await server.ask("GET", MODELS_PATH)):
            return models
        await asyncio.sleep(MODELS_PAUSE_S)
    raise Refused("no_models")


def error_code(error: Any) -> str:
    """Our code for an error of the CLI. A budget refusal or a 402 means that the subscription is used up."""
    error = error if isinstance(error, dict) else {}
    kind = error.get("type")
    if (kind in ("provider.budget-limit", "provider.model-budget-limit") or error.get("status") == 402
            or "go_balance" in json.dumps(error)):
        return "limit"
    return {"provider.go-limit": "limit", "provider.quota": "limit", "provider.auth": "needs_auth",
            "provider.go-access": "needs_auth", "provider.no-route": "model"}.get(str(kind), "model_failed")


Session = Callable[[dict[str, Any]], bool]     # is it one of those the question is about


async def answered_models(server: Server, models: set[tuple[str, str]], ours: Session) -> None:
    """Adds (provider, model) of every answer, from the CLI's own record of the run. What was read before a
    failure stays in `models`."""
    try:
        for item in filter(ours, (await server.ask("GET", "/api/session?limit=200"))["data"]):
            path = f"/api/session/{quote(item['id'], safe='')}/message?limit=200"
            page = await server.ask("GET", path)
            while True:
                for message in page["data"]:
                    if model := message.get("model"):
                        models.add((str(model["providerID"]), str(model["id"])))
                if not (cursor := (page.get("cursor") or {}).get("next")):
                    break
                page = await server.ask("GET", f"{path}&cursor={quote(cursor, safe='')}")
    except (KeyError, TypeError, AttributeError) as exc:
        raise Refused("no_answer") from exc


async def forget_sessions(server: Server, which: Session) -> None:
    """The tasks' texts do not stay beside the login."""
    try:
        for item in filter(which, (await server.ask("GET", "/api/session?limit=200"))["data"]):
            await server.ask("DELETE", f"/api/session/{quote(item['id'], safe='')}")
    except (KeyError, TypeError, AttributeError) as exc:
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
    tools: list[dict[str, Any]] = field(default_factory=list, repr=False)
    developer: bool = False
    server: ToolServer | None = field(default=None, repr=False)
    task: asyncio.Task[None] | None = field(default=None, repr=False)
    folder: Path | None = None          # where the task works, while its process is there
    events: list[dict[str, Any]] = field(default_factory=list, repr=False)
    dropped: int = 0                    # events the api has already taken
    over: bool = False
    settling: bool = False
    steps: int = 0
    session: str | None = None
    reset_at: str | None = None
    cancelled: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    polled: float = field(default_factory=time.monotonic)
    started: float = field(default_factory=time.monotonic)

    @property
    def title(self) -> str:
        return f"run {self.id}"

    def owns(self, item: dict[str, Any]) -> bool:
        """Is this session of the CLI this run's? The tasks share one record of sessions."""
        return item["id"] == self.session or item.get("title") == self.title

    def add(self, kind: str, **values: Any) -> None:
        self.events.append({"type": kind, **values})

    def call(self, number: int, name: str, arguments: Any) -> None:
        self.add("call", id=number, name=name, arguments=arguments)

    def end(self, error: str | None) -> None:
        self.prompt, self.server, self.folder = "", None, None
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
            if kind == "error" or code == "limit":
                raise Refused(code)

    def _tool(self, part: dict[str, Any]) -> None:
        if str(part.get("tool")).startswith(PREFIX):        # reported as a call; the result is the client's
            return
        state = part.get("state")
        state = state if isinstance(state, dict) else {}
        ok = state.get("status") == "completed"
        given = state.get("input")
        self.add("tool", id=str(part.get("id"))[:200], name=str(part.get("tool"))[:200], ok=ok,
                 input=_clip(given if isinstance(given, dict) else {}),
                 output=_clip(str(state.get("output" if ok else "error") or "")))

    def _step(self, part: dict[str, Any]) -> None:
        self.steps += 1
        tokens = part.get("tokens")
        if isinstance(tokens, dict):
            self.add("usage", tokens=tokens)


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
