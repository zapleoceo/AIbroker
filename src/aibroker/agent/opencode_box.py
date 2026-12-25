"""The only program of ours in the agent-opencode container: sign-in, status and sign-out of the
official OpenCode CLI (docs/opencode-login.md).

Standard library only. The container has no Broker package, database, secret or Docker socket; the api
asks over a private Unix socket. The CLI runs only while a question is answered, so an idle container
is this small server. Answers carry fixed codes: the CLI's own text never leaves this file, because it
could hold a token.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import signal
import stat
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

SOCKET = Path("/run/aibroker-agent-opencode/box.sock")
POLICY_FILE = Path("/etc/opencode/opencode.json")
LINK_WAIT_S = 45.0
LOGIN_MAX_S = 900.0
CLI_WAIT_S = 40.0
HOME_LIMIT = 256 * 1024 * 1024
OUTPUT_KEEP = 16 * 1024
JSON_LIMIT = 256 * 1024

STARTING, AWAITING, READY = "starting", "awaiting", "ready"
DONE, FAILED, EXPIRED, CANCELLED = "done", "failed", "expired", "cancelled"
RUNNING = (STARTING, AWAITING, READY)

# System policy: outranks user, project and Console settings; the last matching statement wins. Only the
# Go subscription can be used. The image writes this value to POLICY_FILE (`--print-policy`).
_ONLY = {"provider.use": ("opencode-go",), "integration.connect": ("opencode",),
         "integration.use": ("opencode", "opencode#*"), "mcp.use": (), "plugin.use": (),
         "skill.use": (), "websearch.use": (), "experimental.server.pair": ()}
POLICY: dict[str, Any] = {
    "$schema": "https://opencode.ai/config.json",
    "autoupdate": False,
    "share": "disabled",
    "policies": [{"action": action, "resource": resource, "effect": effect}
                 for action, allowed in _ONLY.items()
                 for resource, effect in (("*", "deny"), *((name, "allow") for name in allowed))],
}

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_URL = re.compile(r"https://[^\s'\"<>]+")
_CODE = re.compile(r"Enter code:\s*(\S+)")
_CODE_SHAPE = re.compile(r"[A-Za-z0-9-]{4,32}")


class Refused(Exception):
    """The request was not carried out; `args[0]` is a fixed code."""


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
        self.lock = asyncio.Lock()          # one CLI at a time
        # a stop in the middle of install() leaves the old login under `previous`
        if self.previous.exists() and not self.live.exists():
            self.previous.rename(self.live)
        for left in (self.previous, self.staging):
            shutil.rmtree(left, ignore_errors=True)

    # ─── the CLI ────────────────────────────────────────────────────────────

    def _env(self, data: Path) -> dict[str, str]:
        """Everything the CLI sees. Nothing is inherited, so no key can reach it by a variable."""
        s = self.scratch
        return {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "TERM": "dumb", "NO_COLOR": "1",
                "HOME": str(s / "home"), "TMPDIR": str(s / "tmp"), "XDG_DATA_HOME": str(data),
                "XDG_CONFIG_HOME": str(s / "config"), "XDG_STATE_HOME": str(s / "state"),
                "XDG_CACHE_HOME": str(s / "cache"), "OPENCODE_DISABLE_AUTOUPDATE": "1",
                "OPENCODE_DISABLE_MODELS_FETCH": "1", "OPENCODE_DISABLE_FREE_MODELS": "1"}

    def _clear_scratch(self) -> None:
        """The CLI unpacks files here on every start; this is memory. The mount itself stays."""
        for left in self.scratch.iterdir() if self.scratch.exists() else ():
            if left.is_dir() and not left.is_symlink():
                shutil.rmtree(left, ignore_errors=True)
            else:
                left.unlink(missing_ok=True)

    @contextlib.asynccontextmanager
    async def _run(self, data: Path, *args: str) -> AsyncIterator[asyncio.subprocess.Process]:
        if not policy_in_place(self.policy):
            print("policy is missing or changed: the CLI is not started", flush=True)
            raise Refused("policy")
        if data.exists() and _size(data) > HOME_LIMIT:
            raise Refused("disk")
        self._clear_scratch()
        for name in ("home", "tmp", "config", "state", "cache", "run"):
            (self.scratch / name).mkdir(parents=True)
        data.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            proc = await asyncio.create_subprocess_exec(
                *self.cli, "--standalone", "auth", *args, cwd=self.scratch / "run", env=self._env(data),
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, start_new_session=True)
        except OSError as exc:
            raise Refused("cli_failed") from exc
        try:
            yield proc
        finally:
            _kill(proc)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), 5)
            self._clear_scratch()
            shutil.rmtree(data / "opencode" / "log", ignore_errors=True)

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
        async with self.lock:
            if login.state == READY:        # confirmed by the owner, but not wanted any more
                login.end(CANCELLED)
                await self._sign_out(self.staging)
        return login.view()

    # ─── status, sign-out ───────────────────────────────────────────────────

    def _free(self) -> None:
        if self.lock.locked() or (self.login is not None and self.login.state in RUNNING):
            raise Refused("busy")

    async def status(self) -> dict[str, Any]:
        self._free()
        async with self.lock:
            return account_status(await self._accounts(self.live))

    async def logout(self) -> dict[str, Any]:
        self._free()
        async with self.lock:
            await self._sign_out(self.live)
        return {"logged_in": False, "label": None, "reason": "signed_out"}

    # ─── requests ───────────────────────────────────────────────────────────

    async def respond(self, method: str, path: str, body: bytes) -> tuple[int, dict[str, Any]]:
        try:
            if (method, path) == ("GET", "/v1/login"):
                return 200, self.login.view() if self.login else {"id": None, "state": None}
            if (method, path) == ("GET", "/v1/status"):
                return 200, await self.status()
            if (method, path) == ("POST", "/v1/logout"):
                return 200, await self.logout()
            action = {"/v1/login": self.start, "/v1/login/install": self.install,
                      "/v1/login/cancel": self.cancel}.get(path)
            if method != "POST" or action is None:
                return 404, {"error": "not_found"}
            value = json.loads(body)
            login_id = value.get("id") if isinstance(value, dict) else None
            if type(login_id) is not int:
                return 400, {"error": "bad_request"}
            return 200, await action(login_id)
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
                if not 0 <= length <= 256:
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
