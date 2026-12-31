"""Real adapter: ClaudeCLI drives the OFFICIAL Claude Code CLI as a subprocess.

UNVERIFIED against the real CLI (phase 4): argv and parser come from the public docs only
(plus `claude --help` / `claude auth status` of the pinned image). Nothing here runs unless
AGENT_WORKER_ENABLED registers it (register_real_adapters). Codex / catalog / multi-account
are later work.

Safety, by construction:
- permission safeguards stay ON: no --dangerously-skip-permissions, no bypass flags; the
  allowed tools are an allow-list (agent.tools), passed as ONE `--allowedTools=A,B` argument,
  plus an always-on `--disallowedTools=` for /proc and the CLI auth dir; every option uses the
  `--opt=value` form, so no caller-controlled value can ever become a separate flag, and there
  are no positional arguments at all (the prompt goes on stdin);
- `--model=<id>` is passed exactly; `--resume=<id>` only with an exact session id;
- the CLI and the auth probe get a MINIMAL environment (cli_env), never the worker's secrets;
- settings files are validated before every run (agent.settings_guard); only the `user`
  setting source is loaded (`--setting-sources=user`);
- the CLI runs in its own process group and cancel kills the whole group (SIGTERM, grace,
  SIGKILL), so tool children cannot outlive a cancelled or timed-out run;
- credentials are never read or handled here: the CLI uses its own subscription login.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Iterable, Mapping
from typing import Any

from aibroker.agent import events as ev
from aibroker.agent.adapter import (
    AgentRunSpec,
    AuthAttestation,
    BillingMode,
    ModelInfo,
    StreamEvent,
)
from aibroker.agent.events import FileRef
from aibroker.agent.hub_proxy import KEY_ENV, SERVER, HubProxy, open_hub
from aibroker.agent.parsers import ClaudeParser, parse_claude_auth_details, parse_claude_auth_status
from aibroker.agent.registry import register_adapter
from aibroker.agent.settings_guard import settings_problem
from aibroker.agent.tool_profile import Tools, tools_of
from aibroker.agent.tools import disallowed_tools, tool_names, validate_tools

log = logging.getLogger(__name__)

Probe = Callable[[list[str], Mapping[str, str]], Awaitable[str]]

ATTACHMENT_READ = "Read(inputs/**)"
CLI_ENV_KEYS = ("PATH", "HOME", "CLAUDE_CONFIG_DIR", "DISABLE_AUTOUPDATER", "LANG", "TMPDIR")


def cli_env(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """The ONLY environment the CLI and its auth probe ever see (no DB URL, no broker secret)."""
    src = os.environ if source is None else source
    env = {k: src[k] for k in CLI_ENV_KEYS if k in src}
    env.setdefault("DISABLE_AUTOUPDATER", "1")
    return env


def claude_hub_config(hub: HubProxy) -> str:
    """The `--mcp-config` value; the CLI itself puts the key in from its environment."""
    return json.dumps({"mcpServers": {SERVER: {"type": "http", "url": hub.url,
                                               "headers": {"Authorization": f"Bearer ${{{KEY_ENV}}}"}}}})


def build_claude_argv(run: AgentRunSpec, binary: str = "claude",
                      config_dir: str | None = None, hub: HubProxy | None = None) -> list[str]:
    """`claude -p --output-format stream-json --verbose` with validated, `=`-joined options.
    ValueError when a requested tool is not acceptable."""
    tools = list(run.allowed_tools)
    validate_tools(tools)
    if run.attachments and ATTACHMENT_READ not in tools:
        tools.append(ATTACHMENT_READ)   # scoped: the CLI may open ONLY the attached files
    argv = [binary, "-p", "--output-format", "stream-json", "--verbose",
            "--setting-sources=user", "--strict-mcp-config"]
    # Restrict the built-in tool set itself to the requested ones (empty = no tools at all).
    argv += [f"--tools={','.join(tool_names(tools))}"] if tools else ["--tools", ""]
    if run.model:
        argv.append(f"--model={run.model}")
    if run.effort:
        argv.append(f"--effort={run.effort}")
    if run.session_id:
        argv.append(f"--resume={run.session_id}")
    if hub is not None:
        argv.append("--mcp-config=" + claude_hub_config(hub))
    if allowed := [*tools, *([f"mcp__{SERVER}"] if hub is not None else [])]:
        argv.append("--allowedTools=" + ",".join(allowed))
    argv.append("--disallowedTools=" + ",".join(disallowed_tools(config_dir)))
    return argv


def build_claude_prompt(run: AgentRunSpec) -> str:
    """The prompt, plus the REAL attached files named by path (read them with Read)."""
    if not run.attachments:
        return run.prompt
    listing = "\n".join(f"- {p}" for p in run.attachments)
    return (f"{run.prompt}\n\nAttached input files (real files in the working directory; "
            f"open them with the Read tool):\n{listing}\n")


async def _run_probe(argv: list[str], env: Mapping[str, str]) -> str:  # pragma: no cover - real CLI
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT, env=dict(env))
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
    except TimeoutError:
        # a probe left running keeps (or abandons) the CLI's OAuth refresh lock
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        raise
    return out.decode(errors="replace")


# Claude Code serialises OAuth token refresh with an mkdir lock in its config dir. A CLI killed in
# the middle of a refresh leaves the empty directory behind and every later run fails with
# "Failed to refresh OAuth token: another Claude Code process is refreshing it" (prod 2026-10-17:
# owner since 09:34:42, claude-2 for 13 h). A refresh takes seconds, so a lock older than this,
# checked when THIS worker starts a run (one claude process per login at a time), is abandoned.
OAUTH_LOCK = ".oauth_refresh.lock"
OAUTH_LOCK_STALE_S = 120.0


def clear_stale_oauth_lock(config_dir: str | None, now: float | None = None) -> bool:
    """Remove the CLI's abandoned refresh lock: only an EMPTY directory older than
    OAUTH_LOCK_STALE_S. Never touches any credential file. True when removed."""
    if not config_dir:
        return False
    lock = os.path.join(config_dir, OAUTH_LOCK)
    try:
        if not os.path.isdir(lock) or os.listdir(lock):
            return False
        age = (time.time() if now is None else now) - os.stat(lock).st_mtime
        if age < OAUTH_LOCK_STALE_S:
            return False
        os.rmdir(lock)
    except OSError:
        return False
    log.warning("removed abandoned Claude OAuth refresh lock (age %.0fs)", age)
    return True


class SubprocessCLI:
    """Shared subprocess plumbing of the real adapters (Claude, Codex): own process group, group
    kill on cancel, stderr tail, JSON-lines parser loop. Subclasses give the argv, the parser,
    the stdin payload, the environment and the billing probe."""
    supports_resume = True

    def __init__(self, binary: str, probe: Probe | None = None, kill_grace_s: float = 5.0,
                 env: Mapping[str, str] | None = None) -> None:
        self.binary = binary
        self._probe = probe or _run_probe
        self.kill_grace_s = kill_grace_s
        self._env = self.make_env(env)
        self._auth: AuthAttestation | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._stderr = bytearray()
        self._hub: HubProxy | None = None      # open only while an executor run is going

    # --- hooks -------------------------------------------------------------------------------
    def make_env(self, source: Mapping[str, str] | None) -> dict[str, str]:
        raise NotImplementedError

    def build_argv(self, run: AgentRunSpec) -> list[str]:
        raise NotImplementedError

    def new_parser(self, run: AgentRunSpec) -> Any:
        raise NotImplementedError

    def stdin_payload(self, run: AgentRunSpec) -> str:
        return run.prompt

    def preflight(self, run: AgentRunSpec) -> tuple[str, str] | None:
        """(error_class, message) when the run must be refused before any process starts."""
        return None

    async def preflight_async(self, run: AgentRunSpec) -> tuple[str, str] | None:
        """Like preflight, for checks that run a process (e.g. the sandbox self-test)."""
        return None

    def process_env(self, run: AgentRunSpec) -> dict[str, str]:
        """The environment of THIS run's process (default: the adapter's minimal env)."""
        return dict(self._env)

    # --- shared ------------------------------------------------------------------------------
    def attestation(self) -> AuthAttestation | None:
        """Method/provider of the last successful subscription probe (None otherwise)."""
        return self._auth

    def export_artifacts(self, run: AgentRunSpec, since: float) -> list[FileRef]:
        del run, since                   # the base adapter exports nothing (Codex overrides)
        return []

    async def list_models(self) -> list[ModelInfo] | None:
        return None   # catalog from the CLI itself is later work

    def _signal_group(self, sig: int) -> None:
        proc = self._proc
        if proc is None:
            return
        with contextlib.suppress(ProcessLookupError, PermissionError):
            if hasattr(os, "killpg"):
                os.killpg(proc.pid, sig)          # the CLI leads its own session/group
            elif sig == signal.SIGTERM:
                proc.terminate()
            else:
                proc.kill()

    async def cancel(self) -> None:
        """SIGTERM to the whole process group, wait `kill_grace_s`, then SIGKILL. Idempotent."""
        proc = self._proc
        if proc is None or proc.returncode is not None:
            return
        self._signal_group(signal.SIGTERM)
        try:
            await asyncio.wait_for(proc.wait(), timeout=self.kill_grace_s)
        except TimeoutError:
            self._signal_group(getattr(signal, "SIGKILL", signal.SIGTERM))
            await proc.wait()

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stderr is not None
        while chunk := await proc.stderr.read(4096):
            self._stderr.extend(chunk)
            del self._stderr[:-8192]

    async def start(self, run: AgentRunSpec) -> AsyncIterator[StreamEvent]:
        problem = self.preflight(run) or await self.preflight_async(run)
        if problem:
            yield ev.RunFailed(error_class=problem[0], message=problem[1][:500])
            return
        async with (open_hub(Tools.OFFICE in tools_of(run)) as self._hub,
                    contextlib.aclosing(self._run_process(run)) as items):
            async for item in items:
                yield item

    async def _run_process(self, run: AgentRunSpec) -> AsyncGenerator[StreamEvent]:
        try:
            argv = self.build_argv(run)
        except ValueError as exc:
            yield ev.RunFailed(error_class="tool_invalid", message=str(exc)[:500])
            return
        proc = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, cwd=run.workspace,
            env={**self.process_env(run), **(self._hub.env if self._hub else {})},
            limit=1 << 24, start_new_session=True)
        self._proc = proc
        stderr_task = asyncio.create_task(self._drain_stderr(proc))
        parser = self.new_parser(run)
        try:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(self.stdin_payload(run).encode())
            await proc.stdin.drain()
            proc.stdin.close()
            async for raw in proc.stdout:
                for item in parser.feed(raw.decode(errors="replace")):
                    yield item
                    if item.type in ev.TERMINAL_TYPES:
                        return
            rc = await proc.wait()
            await stderr_task
            yield parser.finish(rc, self._stderr.decode(errors="replace"))
        finally:
            await self.cancel()
            self._signal_group(getattr(signal, "SIGKILL", signal.SIGTERM))   # stray children
            stderr_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await stderr_task


class ClaudeCLI(SubprocessCLI):
    """Anthropic Claude Code CLI (`claude -p`). UNVERIFIED against the real CLI."""

    def __init__(self, binary: str = "claude", probe: Probe | None = None,
                 kill_grace_s: float = 5.0, env: Mapping[str, str] | None = None) -> None:
        super().__init__(binary, probe, kill_grace_s, env)

    def make_env(self, source: Mapping[str, str] | None) -> dict[str, str]:
        return cli_env(source)

    def build_argv(self, run: AgentRunSpec) -> list[str]:
        return build_claude_argv(run, self.binary, self._env.get("CLAUDE_CONFIG_DIR"), self._hub)

    def new_parser(self, run: AgentRunSpec) -> ClaudeParser:
        return ClaudeParser(run.workspace)

    def stdin_payload(self, run: AgentRunSpec) -> str:
        return build_claude_prompt(run)

    async def start(self, run: AgentRunSpec) -> AsyncIterator[StreamEvent]:
        """Caller-declared tools need the stream-json control channel (claude_tool_turn)."""
        if run.client_tools:
            from aibroker.agent.claude_tool_turn import run_tool_turn
            stream = run_tool_turn(self, run)
        else:
            stream = super().start(run)
        async for item in stream:
            yield item

    def preflight(self, run: AgentRunSpec) -> tuple[str, str] | None:
        problem = settings_problem(self._env.get("CLAUDE_CONFIG_DIR"), run.workspace)
        if problem:
            return ("settings_refused", problem)
        clear_stale_oauth_lock(self._env.get("CLAUDE_CONFIG_DIR"))
        return None

    async def billing_mode(self) -> BillingMode:
        """`claude auth status`; anything but a positive claude.ai login is not subscription."""
        self._auth = None
        try:
            text = await self._probe([self.binary, "auth", "status"], self._env)
            mode = parse_claude_auth_status(text)
            details = parse_claude_auth_details(text)
        except Exception:  # noqa: BLE001 - cannot tell -> unknown -> the guard refuses
            return "unknown"
        if mode == "subscription" and details is not None:
            self._auth = AuthAttestation(*details)
        return mode


def register_real_adapters(capabilities: Iterable[str] = ("agent:claude", "agent:codex")) -> None:
    """Called by the worker lane at startup (only when AGENT_WORKER_ENABLED)."""
    from aibroker.agent.codex_cli import CodexCLI  # local import: codex_cli builds on this module
    caps = set(capabilities)
    if "agent:claude" in caps:
        register_adapter("agent:claude", ClaudeCLI)
    if "agent:codex" in caps:
        register_adapter("agent:codex", CodexCLI)
