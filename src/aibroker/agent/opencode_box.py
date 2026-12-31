"""The program of the agent-opencode container: sign-in, status and sign-out of the official OpenCode
CLI, and up to RUNS_MAX tasks at a time through it (docs/opencode-login.md).

Standard library only. The container has no Broker package, database, secret or Docker socket; the api
asks over a private Unix socket. The CLI runs only while a question is answered, so an idle container
is this small server. Answers carry fixed codes: the CLI's own text never leaves the container, because it
could hold a token. Only what the model wrote in a task does (opencode_runner.py).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import secrets
import shutil
import signal
import stat
import sys
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from aibroker.agent import opencode_runner as runner
from aibroker.agent.opencode_runner import Refused, Run, Server
from aibroker.agent.opencode_tools import PREFIX, SERVER, ToolServer, clean_tools

SOCKET = Path("/run/aibroker-agent-opencode/box.sock")
POLICY_FILE = Path("/etc/opencode/opencode.json")
LINK_WAIT_S = 45.0
LOGIN_MAX_S = 900.0
CLI_WAIT_S = 40.0
HOME_LIMIT = 256 * 1024 * 1024
OUTPUT_KEEP = 16 * 1024
JSON_LIMIT = 256 * 1024
WORK_LIMIT = 32 * 1024 * 1024       # a task's folder; it is memory
LINE_LIMIT = 8 * 1024 * 1024
TASK_LIMIT = 2 * 1024 * 1024        # the request with the prompt
STOP_S = 5.0                        # for the CLI to cancel its session after SIGTERM
SETTLE_S = 30.0
RUN_MAX_S = 11100.0                 # the API wall limit plus time to stop the CLI
LOST_S = 60.0                       # nobody asked for that long: the api is gone, stop
WATCH_S = 1.0
RUNS_MAX = 3                        # the memory in docker-compose.opencode.yml is sized for it
RUNS_KEPT = 8                       # finished ones: a repeated request never runs one again

STARTING, AWAITING, READY = "starting", "awaiting", "ready"
DONE, FAILED, EXPIRED, CANCELLED = "done", "failed", "expired", "cancelled"
RUNNING = (STARTING, AWAITING, READY)

# System policy: outranks user, project and Console settings; the last matching statement wins. Only the
# Go subscription can be used. The image writes this value to POLICY_FILE (`--print-policy`).
_ONLY = {"provider.use": ("opencode-go",), "integration.connect": ("opencode",),
         "integration.use": ("opencode", "opencode#*"), "mcp.use": (SERVER,), "plugin.use": (),
         "skill.use": (), "websearch.use": (), "experimental.server.pair": ()}
# Tools of a task: its own folder, and what the client declared (opencode_tools.py). No shell,
# subagent, web or path outside its folder: any of them could read the login.
_TOOLS = ("read", "edit", "glob", "grep", f"{PREFIX}*")
POLICY: dict[str, Any] = {
    "$schema": "https://opencode.ai/config.json",
    "autoupdate": False,
    "share": "disabled",
    "snapshots": False,             # copies of the task's files would go to the login volume
    "permissions": [{"action": action, "resource": "*", "effect": effect}
                    for action, effect in (("*", "deny"), *((name, "allow") for name in _TOOLS),
                                           ("external_directory", "deny"))],
    "policies": [{"action": action, "resource": resource, "effect": effect}
                 for action, allowed in _ONLY.items()
                 for resource, effect in (("*", "deny"), *((name, "allow") for name in allowed))],
}

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_URL = re.compile(r"https://[^\s'\"<>]+")
_CODE = re.compile(r"Enter code:\s*(\S+)")
_CODE_SHAPE = re.compile(r"[A-Za-z0-9-]{4,32}")


def clean_link(url: object) -> str | None:
    """The sign-in link, only when it is a page of the OpenCode Console itself."""
    if not isinstance(url, str) or len(url) > 500 or _URL.fullmatch(url) is None:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    return url if parts.netloc == "opencode.ai" and parts.path.startswith("/console/") else None


def clean_code(code: object) -> str | None:
    return code if isinstance(code, str) and _CODE_SHAPE.fullmatch(code) else None


def parse_prompt(output: str) -> tuple[str, str] | None:
    """(link, code) from the whole lines printed so far."""
    text = _ANSI.sub("", output).replace("\r", "\n")
    text = text[:text.rfind("\n") + 1]
    code = next(filter(None, map(clean_code, _CODE.findall(text))), None)
    link = next(filter(None, map(clean_link, _URL.findall(text))), None)
    return (link, code) if link and code else None


def parse_accounts(output: str) -> list[dict[str, Any]]:
    """Connections of the `opencode` integration in `auth list --format json`."""
    text = _ANSI.sub("", output)
    try:
        data = json.loads(text[text.index("["):text.rindex("]") + 1])
        return [c for item in data if item["id"] == "opencode" for c in item["connections"]
                if isinstance(c, dict)]
    except (ValueError, KeyError, TypeError) as exc:
        raise Refused("no_answer") from exc


def account_status(connections: list[dict[str, Any]]) -> dict[str, Any]:
    """Only a browser sign-in counts. A stored API key or a key variable does not."""
    logins = [c for c in connections if c.get("type") == "credential" and c.get("method") == "oauth"]
    if not logins:
        return {"logged_in": False, "label": None,
                "reason": "api_key" if connections else "signed_out"}
    problem = logins[0].get("status")
    if isinstance(problem, dict) and problem.get("status") == "needs_auth":
        return {"logged_in": False, "label": None, "reason": "needs_auth"}
    label = logins[0].get("label")
    label = "".join(ch for ch in label if ch.isprintable()).strip()[:64] if isinstance(label, str) else ""
    return {"logged_in": True, "label": label or None, "reason": None}


def _root_only(info: os.stat_result) -> bool:
    return info.st_uid == 0 and not info.st_mode & 0o022


def policy_in_place(path: Path) -> bool:
    """The policy is exactly ours, nobody but root can change it, and no other file is merged with it."""
    try:
        info = path.lstat()
        return (stat.S_ISREG(info.st_mode) and _root_only(info) and _root_only(path.parent.lstat())
                and [p.name for p in path.parent.iterdir()] == [path.name]
                and json.loads(path.read_text(encoding="utf-8")) == POLICY)
    except (OSError, ValueError):
        return False


def _size(root: Path) -> int:
    total = 0
    for folder, _, names in os.walk(root):
        for name in names:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(folder, name)).st_size
    return total


async def _discard(stream: asyncio.StreamReader) -> None:
    while await stream.read(65536):
        pass


def _kill(proc: asyncio.subprocess.Process) -> None:
    """End the CLI with every helper it started: they share its process group."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()


@dataclass
class Login:
    id: int
    state: str = STARTING
    error: str | None = None
    link: str | None = None
    code: str | None = None
    label: str | None = None

    def end(self, state: str, error: str | None = None) -> None:
        self.state, self.error, self.link, self.code = state, error, None, None
        print(f"sign-in {state} {error or ''}".rstrip(), flush=True)

    def view(self) -> dict[str, Any]:
        return {"id": self.id, "state": self.state, "error": self.error, "url": self.link,
                "code": self.code, "label": self.label}


class Box:
    def __init__(self, home: Path, scratch: Path, cli: tuple[str, ...] = ("opencode",),
                 policy: Path = POLICY_FILE) -> None:
        self.live, self.previous, self.staging = home / "live", home / "previous", home / "staging"
        self.scratch, self.cli, self.policy = scratch, cli, policy
        self.login: Login | None = None
        self.task: asyncio.Task[None] | None = None
        self.runs: dict[int, Run] = {}      # the oldest first
        self.account: dict[str, Any] | None = None      # while a run uses it
        self.limits: runner.Limits | None = None        # the last ones a run read, while one goes
        self.lock = asyncio.Lock()          # one question about the login, or change of it, at a time
        self.spaces = 0                     # folders in use under `scratch`
        # a stop in the middle of install() leaves the old login under `previous`
        if self.previous.exists() and not self.live.exists():
            self.previous.rename(self.live)
        for left in (self.previous, self.staging):
            shutil.rmtree(left, ignore_errors=True)

    # ─── the CLI ────────────────────────────────────────────────────────────

    def _env(self, data: Path, s: Path) -> dict[str, str]:
        """Everything the CLI sees. Nothing is inherited, so no key can reach it by a variable. `s` is the
        process's own folder. The state is shared: the CLI keeps the lock there that lets only one process
        renew the sign-in."""
        return {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "TERM": "dumb", "NO_COLOR": "1",
                "HOME": str(s / "home"), "TMPDIR": str(s / "tmp"), "XDG_DATA_HOME": str(data),
                "XDG_CONFIG_HOME": str(s / "config"), "XDG_STATE_HOME": str(self.scratch / "state"),
                "XDG_CACHE_HOME": str(s / "cache"), "OPENCODE_DISABLE_AUTOUPDATE": "1",
                "OPENCODE_DISABLE_MODELS_FETCH": "1", "OPENCODE_DISABLE_FREE_MODELS": "1",
                "OPENCODE_DISABLE_PROJECT_CONFIG": "1"}

    def _clear_scratch(self) -> None:
        """The CLI unpacks files here on every start; this is memory. The mount itself stays."""
        for left in self.scratch.iterdir() if self.scratch.exists() else ():
            if left.is_dir() and not left.is_symlink():
                shutil.rmtree(left, ignore_errors=True)
            else:
                left.unlink(missing_ok=True)

    @contextlib.asynccontextmanager
    async def _space(self, data: Path) -> AsyncIterator[Path]:
        """A new folder for the CLI, after the checks that come before every start."""
        if not policy_in_place(self.policy):
            print("policy is missing or changed: the CLI is not started", flush=True)
            raise Refused("policy")
        if data.exists() and _size(data) > HOME_LIMIT:
            raise Refused("disk")
        if not self.spaces:
            self._clear_scratch()
        space = self.scratch / secrets.token_hex(8)
        self.spaces += 1
        try:
            (self.scratch / "state").mkdir(parents=True, exist_ok=True)
            for name in ("home", "tmp", "config", "cache", "run"):
                (space / name).mkdir(parents=True)
            data.mkdir(mode=0o700, parents=True, exist_ok=True)
            yield space
        finally:
            self.spaces -= 1
            shutil.rmtree(space, ignore_errors=True)
            if not self.spaces:
                self._clear_scratch()
                shutil.rmtree(data / "opencode" / "log", ignore_errors=True)

    @contextlib.asynccontextmanager
    async def _process(self, data: Path, space: Path, *args: str, stdin: int = asyncio.subprocess.DEVNULL,
                       **env: str) -> AsyncIterator[asyncio.subprocess.Process]:
        try:
            proc = await asyncio.create_subprocess_exec(
                *self.cli, *args, cwd=space / "run", env=self._env(data, space) | env, stdin=stdin,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, start_new_session=True,
                limit=LINE_LIMIT)
        except OSError as exc:
            raise Refused("cli_failed") from exc
        with contextlib.suppress(OSError):      # out of memory: the CLI goes first, not this program
            Path(f"/proc/{proc.pid}/oom_score_adj").write_text("1000")
        try:
            yield proc
        finally:
            _kill(proc)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), 5)

    @contextlib.asynccontextmanager
    async def _run(self, data: Path, *args: str) -> AsyncIterator[asyncio.subprocess.Process]:
        async with self._space(data) as space, self._process(data, space, "--standalone", "auth", *args) as proc:
            yield proc

    async def _answer(self, data: Path, *args: str) -> tuple[int, str]:
        """(exit code, stdout) of a short command."""
        output = b""
        async with self._run(data, *args) as proc:
            assert proc.stdout is not None
            try:
                async with asyncio.timeout(CLI_WAIT_S):
                    while chunk := await proc.stdout.read(65536):
                        output += chunk
                        if len(output) > JSON_LIMIT:
                            raise Refused("no_answer")
                    return await proc.wait(), output.decode("utf-8", "replace")
            except TimeoutError as exc:
                raise Refused("no_answer") from exc

    async def _accounts(self, data: Path) -> list[dict[str, Any]]:
        if not data.exists() or not any(data.iterdir()):
            return []                       # never signed in: no need to start the CLI
        code, output = await self._answer(data, "list", "--format", "json")
        if code != 0:
            raise Refused("no_answer")
        return parse_accounts(output)

    async def _sign_out(self, data: Path) -> None:
        """Ask the CLI to revoke the token at the Console, then delete it here in any case."""
        try:
            for account in await self._accounts(data):
                if account.get("type") == "credential" and isinstance(account.get("id"), str):
                    await self._answer(data, "logout", "opencode", account["id"])
        except Refused:
            print("sign-out: the token was deleted here, the CLI did not confirm", flush=True)
        finally:
            shutil.rmtree(data, ignore_errors=True)

    # ─── sign-in ────────────────────────────────────────────────────────────

    async def _read(self, proc: asyncio.subprocess.Process, login: Login, limit: asyncio.Timeout) -> str:
        assert proc.stdout is not None
        text = ""
        while chunk := await proc.stdout.read(4096):
            text = (text + chunk.decode("utf-8", "replace"))[-OUTPUT_KEEP:]
            if login.state == STARTING and (found := parse_prompt(text)):
                login.link, login.code = found
                login.state = AWAITING
                limit.reschedule(asyncio.get_running_loop().time() + LOGIN_MAX_S)
        return text

    async def _sign_in(self, login: Login) -> None:
        async with self.lock:
            try:
                await self._attempt(login)
            except TimeoutError:
                login.end(*((FAILED, "no_link") if login.state == STARTING else (EXPIRED, None)))
            except Refused as exc:
                login.end(FAILED, str(exc))
            except asyncio.CancelledError:
                login.end(CANCELLED)
                raise
            except Exception as exc:  # noqa: BLE001 - its text may quote the CLI: only the type is logged
                print(f"sign-in error {type(exc).__name__}", flush=True)
                login.end(FAILED, "cli_failed")
            finally:
                if login.state != READY:
                    shutil.rmtree(self.staging, ignore_errors=True)

    async def _attempt(self, login: Login) -> None:
        """The CLI signs in to an empty home. The working login is not touched before install()."""
        shutil.rmtree(self.staging, ignore_errors=True)
        async with (asyncio.timeout(LINK_WAIT_S) as limit,
                    self._run(self.staging, "login", "opencode", "--method", "device") as proc):
            reader = asyncio.create_task(self._read(proc, login, limit))
            try:
                # wait() also waits for the pipe, which a helper of the CLI may keep open
                while proc.returncode is None:
                    await asyncio.sleep(0.1)
                _kill(proc)
                text = (await reader).lower()
            finally:
                reader.cancel()
        if proc.returncode != 0:
            if "expired" in text:
                login.end(EXPIRED)
            else:
                login.end(FAILED, "denied" if "denied" in text else "cli_failed")
            return
        status = account_status(await self._accounts(self.staging))
        if not status["logged_in"]:
            raise Refused("not_connected")
        login.label = status["label"]
        login.state, login.link, login.code = READY, None, None

    async def start(self, login_id: int) -> dict[str, Any]:
        if self._running():
            raise Refused("task_running")
        if self.login is None or self.login.id != login_id:
            await self.cancel(None)
            self.login = Login(login_id)
            self.task = asyncio.create_task(self._sign_in(self.login))
        return self.login.view()

    def _named(self, login_id: int) -> Login:
        if self.login is None or self.login.id != login_id:
            raise Refused("unknown_login")
        return self.login

    async def install(self, login_id: int) -> dict[str, Any]:
        """Put the finished sign-in in place of the working one. Repeating it changes nothing."""
        async with self.lock:
            login = self._named(login_id)
            if login.state == READY:
                shutil.rmtree(self.previous, ignore_errors=True)
                if self.live.exists():
                    self.live.rename(self.previous)
                self.staging.rename(self.live)
                shutil.rmtree(self.previous, ignore_errors=True)
                login.end(DONE)
            if login.state != DONE:
                raise Refused("not_ready")
            return login.view()

    async def cancel(self, login_id: int | None) -> dict[str, Any]:
        """Stop the sign-in with this id (None: whichever runs). The working login stays."""
        login = self.login
        if login is None or (login_id is not None and login.id != login_id):
            return {"state": None}
        if self.task is not None and not self.task.done():
            self.task.cancel()
            await asyncio.wait({self.task})
            if login.state in RUNNING:      # cancelled before its first step
                login.end(CANCELLED)
        if login.state == READY:            # confirmed by the owner, but not wanted any more
            async with self.lock:
                if login.state == READY:    # install() may have been first
                    login.end(CANCELLED)
                    await self._sign_out(self.staging)
        return login.view()

    # ─── status, sign-out ───────────────────────────────────────────────────

    def _free(self) -> None:
        self._no_sign_in()
        if self.lock.locked() or self._running():
            raise Refused("busy")

    async def status(self) -> dict[str, Any]:
        if self.account is not None:        # a run found it signed in and still uses it
            return self.account
        self._free()
        async with self.lock:
            return account_status(await self._accounts(self.live))

    async def logout(self) -> dict[str, Any]:
        self._free()
        async with self.lock:
            await self._sign_out(self.live)
        return {"logged_in": False, "label": None, "reason": "signed_out"}

    # ─── tasks ──────────────────────────────────────────────────────────────

    def _running(self) -> list[Run]:
        return [run for run in self.runs.values() if not run.over]

    def _no_sign_in(self) -> None:
        if self.login is not None and self.login.state in RUNNING:
            raise Refused("busy")

    async def _subscription(self) -> dict[str, Any]:
        """The account's status; Refused unless a browser sign-in is all there is to pay with."""
        accounts = await self._accounts(self.live)
        status = account_status(accounts)
        if not status["logged_in"]:
            raise Refused(status["reason"])
        if any(a.get("type") != "credential" or a.get("method") != "oauth" for a in accounts):
            raise Refused("api_key")
        return status

    @contextlib.asynccontextmanager
    async def _server(self, config: dict[str, Any] | None = None) -> AsyncIterator[Server]:
        password = secrets.token_urlsafe(32)
        more = {"OPENCODE_CONFIG_CONTENT": json.dumps(config)} if config else {}
        async with (self._space(self.live) as space,
                    self._process(self.live, space, "serve", "--stdio", "--port", "0", OPENCODE_PASSWORD=password,
                                  stdin=asyncio.subprocess.PIPE, **more) as proc):
            assert proc.stdout is not None
            try:
                line = await asyncio.wait_for(proc.stdout.readline(), CLI_WAIT_S)
            except (TimeoutError, ValueError) as exc:
                raise Refused("cli_failed") from exc
            drain = asyncio.create_task(_discard(proc.stdout))
            try:
                yield Server(runner.server_url(line), password, space)
            finally:
                drain.cancel()

    async def check(self, *, developer: bool = False) -> dict[str, Any]:
        """May a task start now: signed in and no limit used up. No model is called."""
        self._no_sign_in()
        if self._running() and self.limits is not None and not developer:  # just read by a run
            return {"problem": self.limits.problem, **self.limits.view()}
        async with self.lock:
            await self._subscription()
            async with self._server() as server:
                limits = await self._limits(server)
        answer = {"problem": limits.problem, **limits.view()}
        if developer:
            answer["overage_off"] = limits.overage_off
        return answer

    async def models(self) -> dict[str, Any]:
        """The models the subscription offers. No model is called."""
        self._no_sign_in()
        async with self.lock:
            await self._subscription()
            async with self._server() as server:
                return {"models": await runner.ask_models(server)}

    @staticmethod
    async def _limits(server: Server) -> runner.Limits:
        """Limits the CLI does not report do not hold a task back: it ends by itself at a used-up one."""
        try:
            return await runner.ask_limits(server)
        except Refused:
            return runner.Limits([], None)

    async def start_run(self, run_id: int, model: object, prompt: object, tools: object = None, *,
                        developer: bool = False) -> dict[str, Any]:
        if run_id in self.runs:
            return {"id": run_id}
        self._no_sign_in()
        if len(self._running()) >= RUNS_MAX:
            raise Refused("busy")
        if not isinstance(model, str) or runner.MODEL.fullmatch(model) is None:
            raise Refused("provider")
        if developer:
            if model != "opencode-go/kimi-k3.1-pro":
                raise Refused("model")
            if any(r.developer for r in self._running()):
                raise Refused("busy")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("no prompt")
        run = self.runs[run_id] = Run(run_id, model, prompt, clean_tools(tools), developer=developer)
        for old in [r.id for r in self.runs.values() if r.over][:-RUNS_KEPT]:
            del self.runs[old]
        run.task = asyncio.create_task(self._supervise(run))
        return {"id": run_id}

    def _named_run(self, run_id: int) -> Run:
        if (run := self.runs.get(run_id)) is None:
            raise Refused("unknown_run")
        return run

    def answer_run(self, run_id: int, call: object, text: object, error: object) -> dict[str, Any]:
        """The client's result of the tool call the run waits for."""
        run = self._named_run(run_id)
        if type(call) is not int or not isinstance(text, str) or type(error) is not bool:
            raise ValueError("answer")
        if run.server is None or not run.server.answer(call, text, error):
            raise Refused("no_call")
        return {"id": run_id}

    async def cancel_run(self, run_id: int) -> dict[str, Any]:
        """Stop it and wait until its sessions are deleted."""
        run = self._named_run(run_id)
        run.cancelled.set()
        if run.task is not None:
            await asyncio.wait({run.task})
        return {"id": run_id}

    async def _supervise(self, run: Run) -> None:
        work = asyncio.create_task(self._work(run))
        watch = asyncio.create_task(self._watch(run))
        await asyncio.wait({work, watch}, return_when=asyncio.FIRST_COMPLETED)
        error: str | None = None
        if watch.done():
            error = "internal" if watch.exception() else watch.result()
            if not run.settling:            # that ends by itself, within SETTLE_S
                work.cancel()
        watch.cancel()
        try:
            await work
        except asyncio.CancelledError:
            pass
        except Refused as exc:
            error = error or str(exc)
        except Exception as exc:  # noqa: BLE001 - its text may quote the CLI: only the type is logged
            print(f"run error {type(exc).__name__}", flush=True)
            error = error or "internal"
        run.end(error)
        if not self._running():
            self.account = self.limits = None

    async def _watch(self, run: Run) -> str:
        """Returns why the run has to stop now."""
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(run.cancelled.wait(), WATCH_S)
                return "cancelled"
            now = time.monotonic()
            if now - run.polled > LOST_S:
                return "abandoned"
            if now - run.started > RUN_MAX_S:
                return "timeout"
            if await asyncio.to_thread(_size, self.live) > HOME_LIMIT:
                return "disk"
            if run.folder is not None and await asyncio.to_thread(_size, run.folder) > WORK_LIMIT:
                return "workspace"

    async def _work(self, run: Run) -> None:
        async with self.lock:
            self.account = await self._subscription()
        if not run.tools:
            await self._serve_task(run, None)
            return
        async with ToolServer(run.tools, run.call) as run.server:
            await self._serve_task(run, run.server.config())

    async def _serve_task(self, run: Run, config: dict[str, Any] | None) -> None:
        async with self._server(config) as server:
            run.folder = server.space / "run"
            self.limits = await self._limits(server)
            run.set_limits(self.limits)
            if run.developer and not self.limits.overage_off:
                raise Refused("overage_unconfirmed")
            if self.limits.problem:
                raise Refused(self.limits.problem)
            # of a run that was killed with the container
            await runner.forget_sessions(server, lambda item: not any(r.owns(item) for r in self._running()))
            try:
                await self._cli_task(run, server)
            finally:                                    # also after a cancel
                await self._settle(run, server)
            runner.add_files(run, run.folder)

    async def _cli_task(self, run: Run, server: Server) -> None:
        async with self._process(self.live, server.space, "--server", server.url, "run", "--format", "json",
                                 "--model", run.model, "--title", run.title, OPENCODE_PASSWORD=server.password,
                                 stdin=asyncio.subprocess.PIPE) as proc:
            assert proc.stdin is not None and proc.stdout is not None
            try:
                with contextlib.suppress(ConnectionError):
                    proc.stdin.write(run.prompt.encode())
                    await proc.stdin.drain()
                proc.stdin.close()
                while line := await proc.stdout.readline():
                    run.feed(line)
                if await proc.wait() != 0 or not run.steps:
                    raise Refused("cli_failed")
            except ValueError as exc:                       # a line over LINE_LIMIT
                raise Refused("cli_failed") from exc
            finally:
                if proc.returncode is None:                 # let it cancel the session at the provider
                    with contextlib.suppress(ProcessLookupError):
                        proc.terminate()
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(proc.wait(), STOP_S)

    async def _settle(self, run: Run, server: Server) -> None:
        """The models that answered, the limits after the run, and nothing left behind. An answer of another
        provider than the subscription fails the run."""
        run.settling = True
        models: set[tuple[str, str]] = set()
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(SETTLE_S):
                with contextlib.suppress(Refused):
                    await runner.answered_models(server, models, run.owns)
                with contextlib.suppress(Refused):
                    self.limits = await runner.ask_limits(server)
                    run.set_limits(self.limits)
                with contextlib.suppress(Refused):
                    await runner.forget_sessions(server, run.owns)
        if any(provider != runner.PROVIDER for provider, _ in models):
            raise Refused("provider")
        for _, model in sorted(models):
            run.add("model", model=model)

    # ─── requests ───────────────────────────────────────────────────────────

    async def respond(self, method: str, path: str, body: bytes) -> tuple[int, dict[str, Any]]:
        try:
            if (method, path) == ("GET", "/v1/login"):
                return 200, self.login.view() if self.login else {"id": None, "state": None}
            if (method, path) == ("GET", "/v1/status"):
                return 200, await self.status()
            if (method, path) == ("POST", "/v1/logout"):
                return 200, await self.logout()
            if (method, path) == ("GET", "/v1/run/check"):
                return 200, await self.check()
            if (method, path) == ("GET", "/v1/developer/check"):
                return 200, await self.check(developer=True)
            if (method, path) == ("GET", "/v1/models"):
                return 200, await self.models()
            action = {"/v1/login": self.start, "/v1/login/install": self.install,
                      "/v1/login/cancel": self.cancel, "/v1/run/cancel": self.cancel_run}.get(path)
            if method != "POST" or (action is None and path not in ("/v1/run", "/v1/developer/run", "/v1/run/poll", "/v1/run/answer")):
                return 404, {"error": "not_found"}
            value = json.loads(body)
            ident = value.get("id") if isinstance(value, dict) else None
            if type(ident) is not int:
                return 400, {"error": "bad_request"}
            if path in ("/v1/run", "/v1/developer/run"):
                return 200, await self.start_run(ident, value.get("model"), value.get("prompt"),
                                                 value.get("tools"), developer=path == "/v1/developer/run")
            if path == "/v1/run/answer":
                return 200, self.answer_run(ident, value.get("call"), value.get("text"), value.get("error"))
            if path == "/v1/run/poll":
                after = value.get("after")
                return 200, self._named_run(ident).poll(after if type(after) is int else 0)
            assert action is not None
            return 200, await action(ident)
        except Refused as exc:
            return 409, {"error": str(exc)}
        except ValueError:
            return 400, {"error": "bad_request"}
        except Exception as exc:  # noqa: BLE001 - its text may quote the CLI: only the type is logged
            print(f"{path} error {type(exc).__name__}", flush=True)
            return 500, {"error": "internal"}

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            async with asyncio.timeout(2):
                lines = (await reader.readuntil(b"\r\n\r\n")).decode("ascii").split("\r\n")
                method, path, _ = lines[0].split(" ")
                length = next((int(line.split(":", 1)[1]) for line in lines[1:]
                               if line.lower().startswith("content-length:")), 0)
                if not 0 <= length <= (TASK_LIMIT if path in ("/v1/run", "/v1/developer/run", "/v1/run/answer") else 256):
                    raise ValueError("body length")
                body = await reader.readexactly(length)
            code, payload = await self.respond(method, path, body)
        except (ValueError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            code, payload = 400, {"error": "bad_request"}
        except ConnectionError:
            return
        data = json.dumps(payload).encode()
        with contextlib.suppress(ConnectionError):
            writer.write(f"HTTP/1.1 {code} {HTTPStatus(code).phrase}\r\nContent-Type: application/json\r\n"
                         f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode() + data)
            await writer.drain()
        writer.close()


async def main() -> None:
    box = Box(Path("/var/lib/opencode"), Path("/scratch"))
    SOCKET.unlink(missing_ok=True)
    os.umask(0o077)
    server = await asyncio.start_unix_server(box.serve, SOCKET, limit=4096)
    SOCKET.chmod(0o660)                      # the api is in this container's group
    print(f"ready, policy {'ok' if policy_in_place(POLICY_FILE) else 'MISSING'}", flush=True)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    if sys.argv[1:] == ["--print-policy"]:
        print(json.dumps(POLICY, indent=2))
    else:
        asyncio.run(main())
