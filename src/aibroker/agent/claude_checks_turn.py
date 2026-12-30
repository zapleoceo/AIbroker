"""Claude Code turn of an executor run with one extra tool, run_checks (docs/quick-checks.md).

As in claude_tool_turn.py the tool is an SDK MCP server on the CLI's own stdin/stdout: the CLI gets no
process, socket or command for it, and this worker answers the calls. The built-in tools stay exactly the
profile's list. Used only while AGENT_QUICK_CHECKS_ENABLED is on; otherwise ClaudeCLI runs as before."""
from __future__ import annotations

import asyncio
import contextlib
import json
import signal
from collections.abc import AsyncIterator
from typing import Any

from aibroker.agent import events as ev
from aibroker.agent.adapter import AgentRunSpec, StreamEvent
from aibroker.agent.checks_runner import CALL_LIMIT_S, MAX_PATHS, PROFILES, RUN_SECONDS
from aibroker.agent.claude_tool_turn import MCP_PROTOCOL, _tool_text, _user
from aibroker.agent.parsers import ClaudeParser
from aibroker.agent.quick_checks import CHECKS, CheckReport
from aibroker.agent.real_cli import build_claude_argv, build_claude_prompt

SERVER = "checks"
TOOL_NAME = "run_checks"
_INIT = "checks-init-1"
_TOOL = {
    "name": TOOL_NAME,
    "description": (
        "Run one quick check on the project as it is now, in a separate copy without network. Profiles: "
        "syntax (compile the files), lint (ruff), unit (pytest on the named test files). At most "
        f"{RUN_SECONDS:.0f} seconds, one check at a time. The full tests run in GitHub CI after the run. "
        "If a check is refused, do not repeat it in a loop: finish the work and leave it to CI."),
    "inputSchema": {
        "type": "object", "additionalProperties": False, "required": ["profile", "changed_paths"],
        "properties": {
            "profile": {"type": "string", "enum": list(PROFILES)},
            "changed_paths": {"type": "array", "items": {"type": "string"}, "minItems": 1,
                              "maxItems": MAX_PATHS,
                              "description": "Python files, relative to the project directory"}}},
}


def build_checks_argv(run: AgentRunSpec, binary: str = "claude", config_dir: str | None = None) -> list[str]:
    """The normal command line of the run, plus the control channel, the server and its one tool."""
    argv = build_claude_argv(run, binary, config_dir)
    name = f"mcp__{SERVER}__{TOOL_NAME}"
    allowed = next((i for i, arg in enumerate(argv) if arg.startswith("--allowedTools=")), None)
    if allowed is None:
        argv.append(f"--allowedTools={name}")
    else:
        argv[allowed] += f",{name}"
    config = json.dumps({"mcpServers": {SERVER: {"type": "sdk", "name": SERVER}}})
    return [argv[0], "-p", "--input-format", "stream-json", *argv[2:], f"--mcp-config={config}"]


def report_text(report: CheckReport) -> str:
    """What the agent reads."""
    done = report.record
    if done.outcome == "refused":
        return (f"The check did not run: {done.reason}. Do not repeat it in a loop. The full tests run in "
                "GitHub CI after this run is published.")
    code = "" if done.exit_code is None else f", exit code {done.exit_code}"
    head = f"{done.profile}: {done.outcome}{code}, base commit {done.base_sha}"
    if done.reason:
        head += f". {done.reason}. The full tests run in GitHub CI"
    return f"{head}\n{report.output}"


async def _call(run: AgentRunSpec, params: dict[str, Any]) -> CheckReport | None:
    """None for a call that is not run_checks with exactly its two arguments."""
    arguments = params.get("arguments")
    if (params.get("name") != TOOL_NAME or not isinstance(arguments, dict)
            or set(arguments) != {"profile", "changed_paths"}):
        return None
    return await CHECKS.run(workspace=run.workspace, run_id=run.run_id, base_sha=str(run.checks_base_sha),
                            profile=arguments["profile"], changed_paths=arguments["changed_paths"])


async def _answer(run: AgentRunSpec, message: dict[str, Any]) -> tuple[dict[str, Any], CheckReport | None]:
    """The reply to one MCP message, and the record of the check when it asked for one."""
    method, params, report = message.get("method"), message.get("params") or {}, None
    reply: dict[str, Any] = {"jsonrpc": "2.0", "result": {}}
    if message.get("id") is None:
        return reply, None                                  # a notification
    reply["id"] = message["id"]
    if method == "initialize":
        version = params.get("protocolVersion")
        reply["result"] = {"protocolVersion": version if isinstance(version, str) else MCP_PROTOCOL,
                           "capabilities": {"tools": {}}, "serverInfo": {"name": SERVER, "version": "1"}}
    elif method == "tools/list":
        reply["result"] = {"tools": [_TOOL]}
    elif method == "tools/call":
        report = await _call(run, params)
        reply["result"] = (_tool_text(f"Call {TOOL_NAME} with exactly profile and changed_paths.", True)
                           if report is None else
                           _tool_text(report_text(report), report.record.outcome != "finished"))
    elif method != "ping":
        reply.pop("result")
        reply["error"] = {"code": -32601, "message": "method not found"}
    return reply, report


async def run_checks_turn(adapter: Any, run: AgentRunSpec) -> AsyncIterator[StreamEvent]:
    problem = adapter.preflight(run) or await adapter.preflight_async(run)
    if problem:
        yield ev.RunFailed(error_class=problem[0], message=problem[1][:500])
        return
    try:
        argv = build_checks_argv(run, adapter.binary, adapter._env.get("CLAUDE_CONFIG_DIR"))
    except ValueError as exc:
        yield ev.RunFailed(error_class="tool_invalid", message=str(exc)[:500])
        return
    env = adapter.process_env(run)
    env["MCP_TOOL_TIMEOUT"] = str(int(CALL_LIMIT_S * 1000))
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, cwd=run.workspace, env=env,
        limit=1 << 24, start_new_session=True)
    adapter._proc = proc
    stderr_task = asyncio.create_task(adapter._drain_stderr(proc))
    assert proc.stdin is not None and proc.stdout is not None
    parser = ClaudeParser(run.workspace)

    async def send(message: dict[str, Any]) -> None:
        proc.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode())
        await proc.stdin.drain()

    try:
        await send({"type": "control_request", "request_id": _INIT,
                    "request": {"subtype": "initialize", "hooks": None}})
        await send(_user(build_claude_prompt(run)))
        while raw := await proc.stdout.readline():
            line = raw.decode(errors="replace").strip()
            try:
                data = json.loads(line) if line.startswith("{") else {}
            except ValueError:
                data = {}                                   # not a control line; the parser skips it too
            kind = data.get("type")
            if kind == "control_response":
                response = data.get("response") or {}
                if response.get("request_id") != _INIT or response.get("subtype") != "success":
                    raise ValueError("Claude refused the control initialize")
                continue
            if kind == "control_cancel_request":
                continue                                    # calls are answered one by one: it is over
            if kind == "control_request":
                request = data.get("request") or {}
                message = request.get("message")
                if (request.get("subtype") != "mcp_message" or request.get("server_name") != SERVER
                        or not isinstance(message, dict)):
                    raise ValueError("Claude requested an unapproved operation")
                reply, report = await _answer(run, message)
                if report is not None:
                    yield report.record
                await send({"type": "control_response", "response": {
                    "subtype": "success", "request_id": data.get("request_id"),
                    "response": {"mcp_response": reply}}})
                continue
            for item in parser.feed(line):
                yield item
                if item.type in ev.TERMINAL_TYPES:
                    return
        code = await proc.wait()
        await stderr_task
        yield parser.finish(code, adapter._stderr.decode(errors="replace"))
    except (ValueError, OSError) as exc:
        yield ev.RunFailed(error_class="client_tool_protocol", message=str(exc)[:500])
    finally:
        await adapter.cancel()
        adapter._signal_group(getattr(signal, "SIGKILL", signal.SIGTERM))
        stderr_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await stderr_task
