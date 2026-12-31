"""Agent runs C3: fail-closed billing guard, argv builders, parsers (samples written from the
public docs - UNVERIFIED against the real CLIs, phase 4), subprocess plumbing with a
python stand-in process. No real codex/claude is ever started."""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import insert

from aibroker.agent import events as ev
from aibroker.agent import real_cli
from aibroker.agent.adapter import AgentRunSpec
from aibroker.agent.billing import FORBIDDEN_ENV, check_billing_mode, forbidden_env_present
from aibroker.agent.codex_cli import CodexCLI
from aibroker.agent.constants import AGENT_SCOPE
from aibroker.agent.executor import ExecConfig, execute_run
from aibroker.agent.fake import FakeAgentCLI
from aibroker.agent.parsers import (
    ClaudeParser,
    classify_failure,
    parse_claude_auth_status,
    parse_reset,
    parse_reset_at,
    parse_reset_estimate,
)
from aibroker.agent.registry import clear_adapters, register_adapter
from aibroker.agent.runs import create_run, list_events
from aibroker.auth import generate_project_key, hash_project_key
from aibroker.config import get_settings
from aibroker.db import get_session
from aibroker.db.models import AgentRunRow, DeepJobRow, ProjectRow

_PID = [9500]
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _adapters(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGENT_SUBSCRIPTION_CODEX_ENABLED", True)
    monkeypatch.setattr(get_settings(), "AGENT_OPENCODE_RUNS_ENABLED", True)
    clear_adapters()
    yield
    clear_adapters()


def _spec(**kw):
    base = {"run_id": 1, "capability": "agent:codex", "prompt": "SECRET PROMPT",
            "workspace": "/w/run-1", "account_id": "acc"}
    base.update(kw)
    return AgentRunSpec(**base)


async def _run(cap="agent:codex") -> int:
    _PID[0] += 1
    plain = generate_project_key()
    async with get_session() as s:
        await s.execute(insert(ProjectRow).values(
            id=_PID[0], name=f"c3_{_PID[0]}", project_key_hash=hash_project_key(plain),
            project_key_prefix=plain[:12], allowed_scopes=[AGENT_SCOPE], is_active=True, notes=""))
    opencode = cap == "agent:opencode"        # one login, and its model is always named
    rid, _ = await create_run(
        project=SimpleNamespace(id=_PID[0]), capability=cap, prompt="p", task_id="t",
        account_id="owner" if opencode else "acc", session_id=None, idempotency_key=None, wall_timeout_s=30,
        idle_timeout_s=30, allowed_tools=[],
        model="glm-5.3" if opencode else None)
    async with get_session() as s:
        (await s.get(DeepJobRow, rid)).status = "running"
    return rid


def _cfg(tmp_path, env):
    return ExecConfig(workspace_root=str(tmp_path / "ws"), cancel_poll_s=0.05, env=env,
                      paid_continuation_verified_off=True,
                      codex_paid_continuation_verified_off=True)


# --- billing guard --------------------------------------------------------------


@pytest.mark.parametrize(("cap", "var"), [(c, v) for c, vs in FORBIDDEN_ENV.items() for v in vs])
async def test_forbidden_env_var_refuses_and_never_starts_the_cli(tmp_path, cap, var):
    rid = await _run(cap)
    fake = FakeAgentCLI([ev.RunCompleted(final_text="x")])
    register_adapter(cap, lambda: fake)
    assert await execute_run(rid, _cfg(tmp_path, {var: "sk-super-secret-value"})) == "failed"
    assert fake.started is None
    (last,) = (e for e in await list_events(rid) if e.type == "run.failed")
    assert last.payload["error_class"] == "billing_mode_refused"
    assert var in last.payload["message"] and "sk-super-secret-value" not in last.payload["message"]
    async with get_session() as s:
        assert (await s.get(AgentRunRow, rid)).billing_mode == "api"


def test_forbidden_env_sets_match_the_policy():
    assert set(FORBIDDEN_ENV["agent:claude"]) == {
        "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY", "ANTHROPIC_BASE_URL",
        "ANTHROPIC_BEDROCK_BASE_URL", "ANTHROPIC_VERTEX_PROJECT_ID", "AWS_BEARER_TOKEN_BEDROCK",
        "ANTHROPIC_CUSTOM_HEADERS", "CLAUDE_CODE_OAUTH_TOKEN"}
    assert set(FORBIDDEN_ENV["agent:codex"]) == {"OPENAI_API_KEY", "CODEX_API_KEY",
                                                 "CODEX_ACCESS_TOKEN"}
    assert forbidden_env_present("agent:codex", {"ANTHROPIC_API_KEY": "x"}) == []   # other CLI's var
    assert forbidden_env_present("agent:codex", {"OPENAI_API_KEY": ""}) == ["OPENAI_API_KEY"]


def test_no_setting_that_compose_gives_to_opencode_looks_like_an_api_key():
    """One such name in the api container refuses every OpenCode run (706920)."""
    names = [n for f in ROOT.glob("docker-compose*.yml")
             for n in re.findall(r"^ +([A-Z][A-Z0-9_]+):", f.read_text(encoding="utf-8"), re.M)]
    assert "AGENT_OPENCODE_BALANCE_OFF_CONFIRMED" in names
    assert forbidden_env_present("agent:opencode", dict.fromkeys(names, "x")) == []


@pytest.mark.parametrize("mode", ["unknown", "api"])
async def test_non_subscription_or_unknown_mode_refuses(tmp_path, mode):
    rid = await _run()
    fake = FakeAgentCLI([ev.RunCompleted()], mode=mode)
    register_adapter("agent:codex", lambda: fake)
    assert await execute_run(rid, _cfg(tmp_path, {})) == "failed"
    assert fake.started is None
    assert (await list_events(rid))[-1].payload["error_class"] == "billing_mode_refused"


async def test_adapter_that_cannot_report_mode_is_refused(tmp_path):
    class Broken(FakeAgentCLI):
        async def billing_mode(self):
            raise RuntimeError("probe died")

    mode, refusal = await check_billing_mode("agent:codex", Broken([]), {})
    assert mode == "unknown" and refusal.error_class == "billing_mode_refused"


async def test_unknown_capability_has_no_policy_and_is_refused():
    _, refusal = await check_billing_mode("agent:other", FakeAgentCLI([]), {})
    assert refusal is not None


async def test_clean_env_and_subscription_mode_runs_and_records_mode(tmp_path):
    rid = await _run()
    register_adapter("agent:codex", lambda: FakeAgentCLI([ev.RunCompleted(final_text="ok")]))
    assert await execute_run(rid, _cfg(tmp_path, {"PATH": "/bin"})) == "completed"
    async with get_session() as s:
        assert (await s.get(AgentRunRow, rid)).billing_mode == "subscription"


# --- argv ------------------------------------------------------------------------

_BAD = ("dangerously", "bypass", "danger-full-access", "full-auto", "yolo")
_BAD_TOKENS = {"--last", "--continue", "-c", "--resume-last"}


@pytest.mark.parametrize("tools", [[], ["Read(src/**)"], ["Write(out/**)", "Grep(src/**)"]])
@pytest.mark.parametrize("session", [None, "sess-1"])
@pytest.mark.parametrize("model", [None, "m-exact"])
def test_argv_never_disables_safeguards_or_uses_implicit_resume(tools, session, model):
    argv = real_cli.build_claude_argv(_spec(capability="agent:claude", allowed_tools=tools,
                                            session_id=session, model=model))
    flat = " ".join(argv).lower()
    assert not any(b in flat for b in _BAD) and not _BAD_TOKENS & set(argv), argv
    assert "SECRET PROMPT" not in argv                      # prompt travels on stdin
    assert (f"--resume={session}" in argv) == bool(session)
    assert (f"--model={model}" in argv) == bool(model)


def test_claude_argv_shape_and_explicit_tools():
    a = real_cli.build_claude_argv(_spec(capability="agent:claude"), config_dir="/home/app/cs")
    assert a[:6] == ["claude", "-p", "--output-format", "stream-json", "--verbose",
                     "--setting-sources=user"]
    assert not any(x.startswith("--allowedTools") for x in a)
    assert a[-1].startswith("--disallowedTools=") and "Read(//proc/**)" in a[-1]
    assert "Write(//home/app/cs/**)" in a[-1]
    b = real_cli.build_claude_argv(_spec(capability="agent:claude", session_id="S",
                                         allowed_tools=["Read(docs/**)", "Edit(src/**)"], model="m"))
    assert "--resume=S" in b and "--model=m" in b and "--allowedTools=Read(docs/**),Edit(src/**)" in b
    assert "--permission-mode" not in " ".join(b)


@pytest.mark.parametrize("effort", [None, "low", "max"])
def test_claude_argv_carries_the_chosen_effort(effort):
    argv = real_cli.build_claude_argv(_spec(capability="agent:claude", effort=effort))
    assert [a for a in argv if a.startswith("--effort")] == ([f"--effort={effort}"] if effort else [])


# --- parsers (docs-derived samples) -------------------------------------------------


def _feed(parser, lines):
    return [e for line in lines for e in parser.feed(json.dumps(line))]


def test_claude_parser_maps_a_full_conversation():
    p = ClaudeParser("/w/run-1")
    out = _feed(p, [
        {"type": "system", "subtype": "init", "session_id": "C-1", "apiKeySource": "none"},
        {"type": "keep_alive"},                              # Claude Code 2.1.333+, not an event
        {"type": "assistant", "message": {"content": [
            {"type": "text", "text": "writing"},
            {"type": "tool_use", "id": "u1", "name": "Write",
             "input": {"file_path": "/w/run-1/out/a.txt", "content": "x"}}]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "u1", "content": "ok", "is_error": False}]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": "all done",
         "num_turns": 2, "total_cost_usd": 0.5,
         "usage": {"input_tokens": 7, "output_tokens": 3, "cache_read_input_tokens": 1,
                   "cache_creation_input_tokens": 60}},
    ])
    assert [e.type for e in out] == ["session.assigned", "message.delta", "tool.call",
                                     "file.changed", "tool.result", "usage", "run.completed"]
    assert out[3].path == "out/a.txt" and out[3].action == "created"
    assert (out[5].turns, out[5].cache_read_tokens) == (2, 1)
    assert (out[5].input_tokens, out[5].cache_write_tokens, out[5].cache_in_input) == (7, 60, False)
    assert not any("cost" in k for e in out for k in e.model_dump())     # price is dropped
    assert out[-1].final_text == "all done"


def test_claude_parser_error_result_and_quota():
    p = ClaudeParser()
    out = _feed(p, [{"type": "result", "subtype": "error_during_execution", "is_error": True,
                     "result": "Claude AI usage limit reached", "num_turns": 1, "usage": {}}])
    assert out[-1].type == "run.failed" and out[-1].error_class == "quota_exhausted"
    assert p.finish(1, "").type == "run.failed"


_WEEKLY = "You've hit your weekly limit \u00b7 resets Oct 15, 8pm (UTC)"


@pytest.mark.parametrize("now,reset_at,estimate", [
    ("2026-10-12T10:00:00", "2026-10-15T20:00:00+00:00", None),
    # "Oct 15" read in December is a stale date: rolled a year on, an estimate, never a pause
    ("2026-12-18T10:00:00", None, "2027-10-15T20:00:00+00:00"),
])
def test_claude_parser_weekly_limit_result_is_quota_with_reset(monkeypatch, now, reset_at,
                                                                estimate):
    from datetime import UTC, datetime

    from aibroker.agent import parsers

    frozen = datetime.fromisoformat(now).replace(tzinfo=UTC)

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return frozen if tz is not None else frozen.replace(tzinfo=None)

    monkeypatch.setattr(parsers, "datetime", _Clock)
    out = _feed(ClaudeParser(), [{"type": "result", "subtype": "success", "is_error": True,
                                  "result": _WEEKLY, "num_turns": 1, "usage": {}}])
    assert out[-1].type == "run.failed" and out[-1].error_class == "quota_exhausted"
    assert (out[-1].reset_at, out[-1].reset_estimate) == (reset_at, estimate)
    fin = ClaudeParser().finish(1, _WEEKLY)
    assert fin.error_class == "quota_exhausted"


@pytest.mark.parametrize("msg", [
    _WEEKLY, "You've hit your session limit · resets 3:45pm",
    "You've hit your Opus limit · resets 3:45pm",
    "You've hit your weekly limit · resets Mon 12:00am", "5-hour limit reached",
    "weekly limit reached"])
def test_classify_claude_code_limit_wordings(msg):
    assert classify_failure(msg) == "quota_exhausted"


@pytest.mark.parametrize("msg", [
    "context limit exceeded by the prompt", "token limit for this file", "output limit of 4k",
    "line limit", "segfault", "You've hit your context limit",
    "The tool exceeded the session limit of 10 MB", "weekly limit", "daily limit exceeded"])
def test_classify_unrelated_limits_stay_cli_error(msg):
    assert classify_failure(msg) == "cli_error"


# Codex wording as stored in prod 2026-12-18 (the only quota form in 1,948 prod events,
# 2026-10..12; Codex prints its local time without a zone).
_CODEX = ("You\u2019ve hit your usage limit. Visit https://chatgpt.com/settings/usage to purchase "
          "more credits or try again at Dec 23rd, 2026 10:40 AM.")

# (message, now UTC, CLI zone or None, parsed reset, confirmed). Confirmed = a pause the broker
# may hold: explicit (or configured) zone, explicit date or still-ahead time, <= 8 days ahead.
_FORMS = [
    (_WEEKLY, "2026-10-12T10:00:00", None, "2026-10-15T20:00:00+00:00", True),
    # stale date rolled a year forward: never a confirmed (multi-month) pause
    ("resets Dec 31, 11:30pm (UTC)", "2027-01-02T00:00:00", None, "2027-12-31T23:30:00+00:00",
     False),
    ("resets Jan 2, 9am (UTC)", "2026-12-30T00:00:00", None, "2027-01-02T09:00:00+00:00", True),
    ("resets 8pm (UTC)", "2026-10-12T10:00:00", None, "2026-10-12T20:00:00+00:00", True),
    # a time-only phrase already past: "tomorrow" is a guess
    ("resets 8pm (UTC)", "2026-10-12T21:00:00", None, "2026-10-13T20:00:00+00:00", False),
    ("resets 12am (UTC)", "2026-10-12T10:00:00", None, "2026-10-13T00:00:00+00:00", False),
    ("resets 3pm (Europe/Kyiv)", "2026-10-12T10:00:00", None, "2026-10-12T12:00:00+00:00", True),
    ("resets Mon 12:00am", "2026-10-12T10:00:00", None, "2026-10-19T00:00:00+00:00", False),
    ("resets Wed 3:45pm (UTC)", "2026-10-12T10:00:00", None, "2026-10-14T15:45:00+00:00", True),
    ("resets Mon 11pm (UTC)", "2026-10-12T10:00:00", None, "2026-10-12T23:00:00+00:00", True),
    ("5-hour limit reached \u2219 resets 3pm (Europe/Kyiv)", "2026-12-18T08:00:00", None,
     "2026-12-18T13:00:00+00:00", True),
    (_CODEX, "2026-12-18T08:00:00", None, "2026-12-23T10:40:00+00:00", False),   # zone unknown
    (_CODEX, "2026-12-18T08:00:00", "UTC", "2026-12-23T10:40:00+00:00", True),
    (_CODEX, "2026-12-18T08:00:00", "Europe/Kyiv", "2026-12-23T08:40:00+00:00", True),
    (_CODEX, "2027-01-03T08:00:00", "UTC", "2026-12-23T10:40:00+00:00", False),  # already past
    ("or try again at 10:40 PM.", "2026-12-18T08:00:00", "UTC", "2026-12-18T22:40:00+00:00",
     False),                                                                     # time only
    ("or try again at 7:05 AM.", "2026-12-18T08:00:00", "UTC", "2026-12-19T07:05:00+00:00",
     False),
    ("or try again at Jan 2nd 9:00 PM.", "2026-12-30T08:00:00", "UTC",
     "2027-01-02T21:00:00+00:00", True),
    ("or try again at Jan 1st, 2027 12:15 AM.", "2026-12-31T23:00:00", "UTC",
     "2027-01-01T00:15:00+00:00", True),
    ("try again in 4 days 3 hours 12 minutes", "2026-12-18T08:00:00", None,
     "2026-12-22T11:12:00+00:00", True),
    ("Rate limit reached, try again in 1h 30m", "2026-12-18T08:00:00", None,
     "2026-12-18T09:30:00+00:00", True),
    ("limit reached; resets at 2026-12-23T10:40:00Z", "2026-12-18T08:00:00", None,
     "2026-12-23T10:40:00+00:00", True),
    ("limit reached; resets at 2026-12-23 12:40:00+02:00", "2026-12-18T08:00:00", None,
     "2026-12-23T10:40:00+00:00", True),
    ("limit reached; resets at 2026-12-23 10:40:00", "2026-12-18T08:00:00", None,
     "2026-12-23T10:40:00+00:00", False),                                        # no offset
]


@pytest.mark.parametrize("msg,now,tz,want,confirmed", _FORMS)
def test_parse_reset_forms_and_confirmation(msg, now, tz, want, confirmed):
    from datetime import UTC, datetime
    from zoneinfo import ZoneInfo
    zone = None if tz is None else UTC if tz == "UTC" else ZoneInfo(tz)
    at = datetime.fromisoformat(now).replace(tzinfo=UTC)
    assert parse_reset(msg, at, zone) == (want, confirmed)
    if tz is not None:
        assert parse_reset_at(msg, at, zone) == (want if confirmed else None)
        assert parse_reset_estimate(msg, at, zone) == (None if confirmed else want)


@pytest.mark.parametrize("msg", [
    "resets 3pm (Mars/Base)", "resets 8pm (America)", "resets 8pm (" + "A" * 300 + ")",
    "resets 8pm (a b)", "resets Foo 3pm (UTC)", "resets Feb 30, 3pm (UTC)",
    "or try again at Feb 30th, 2027 1:00 AM.", "no time here"])
def test_unreadable_reset_wording_gives_nothing(msg):
    from datetime import UTC, datetime
    assert parse_reset(msg, datetime(2026, 10, 12, 10, tzinfo=UTC), UTC) == (None, False)


def test_cli_zone_comes_from_the_setting(monkeypatch):
    from datetime import UTC, datetime
    s = get_settings()
    now = datetime(2026, 12, 18, 8, tzinfo=UTC)
    monkeypatch.setattr(s, "AGENT_CLI_TZ", "")
    assert parse_reset_at(_CODEX, now) is None
    assert parse_reset_estimate(_CODEX, now) == "2026-12-23T10:40:00+00:00"
    monkeypatch.setattr(s, "AGENT_CLI_TZ", "UTC")
    assert parse_reset_at(_CODEX, now) == "2026-12-23T10:40:00+00:00"
    monkeypatch.setattr(s, "AGENT_CLI_TZ", "Not/AZone")
    assert parse_reset_at(_CODEX, now) is None


def test_codex_usage_limit_is_quota_with_reset():
    assert classify_failure(_CODEX) == "quota_exhausted"


def test_classify_and_parse_are_fast_on_hostile_input():
    import time
    from datetime import UTC, datetime
    big = ("hit your " * 12000) + "resets " * 5000 + "limit" * 20000
    t0 = time.perf_counter()
    classify_failure(big)
    parse_reset_at(big, datetime(2026, 10, 12, tzinfo=UTC))
    assert time.perf_counter() - t0 < 0.2


def test_claude_parser_refuses_api_key_source_at_runtime():
    out = _feed(ClaudeParser(), [{"type": "system", "subtype": "init", "session_id": "C",
                                  "apiKeySource": "ANTHROPIC_API_KEY"}])
    assert out[0].type == "run.failed" and out[0].error_class == "billing_mode_refused"


def test_classify_failure_words():
    assert classify_failure("rate limit exceeded") == "quota_exhausted"
    assert classify_failure("segfault") == "cli_error"


def test_login_status_parsers_need_positive_subscription_signal():
    ok = json.dumps({"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"})
    assert parse_claude_auth_status(ok) == "subscription"
    assert parse_claude_auth_status(json.dumps({"loggedIn": True, "authMethod": "api_key"})) == "api"
    assert parse_claude_auth_status(json.dumps(
        {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "bedrock"})) == "api"
    assert parse_claude_auth_status(json.dumps({"loggedIn": False})) == "unknown"
    assert parse_claude_auth_status("garbage") == "unknown"


# --- adapter plumbing with a python stand-in process (NOT a real CLI) ----------------


class _Stand(real_cli.ClaudeCLI):
    """ClaudeCLI whose argv launches `python -c <script>` instead of the claude binary."""
    def __init__(self, script, cfg, **kw):
        super().__init__(env={"CLAUDE_CONFIG_DIR": str(cfg), "PATH": os.environ.get("PATH", "")}, **kw)
        self.script = script

    def build_argv(self, run):
        return [sys.executable, "-c", self.script]


_OK_SCRIPT = (
    "import sys,json\n"
    "p=sys.stdin.read()\n"
    "print(json.dumps({'type':'system','subtype':'init','session_id':'C9','apiKeySource':'none'}))\n"
    "print(json.dumps({'type':'result','subtype':'success','is_error':False,'result':'got:'+p,"
    "'num_turns':1,'usage':{'input_tokens':1,'output_tokens':1}}))\n"
)


async def test_subprocess_adapter_streams_events_and_prompt_on_stdin(tmp_path):
    cli = _Stand(_OK_SCRIPT, tmp_path / 'cfg')
    got = [e async for e in cli.start(_spec(workspace=str(tmp_path)))]
    assert [e.type for e in got] == ["session.assigned", "usage", "run.completed"]
    assert got[-1].final_text == "got:SECRET PROMPT"


async def test_subprocess_adapter_nonzero_exit_without_turn_is_failed(tmp_path):
    cli = _Stand("import sys; sys.stderr.write('usage limit reached'); sys.exit(3)",
                 tmp_path / 'cfg')
    (last,) = [e async for e in cli.start(_spec(workspace=str(tmp_path)))]
    assert last.type == "run.failed" and last.error_class == "quota_exhausted"


async def test_cancel_terminates_a_hung_process(tmp_path):
    cli = _Stand("import time,sys; sys.stdin.read(); time.sleep(60)", tmp_path / "cfg",
                 kill_grace_s=2.0)

    async def drain():
        return [e async for e in cli.start(_spec(workspace=str(tmp_path)))]

    task = asyncio.create_task(drain())
    for _ in range(50):
        await asyncio.sleep(0.1)
        if cli._proc is not None:
            break
    await asyncio.sleep(0.3)
    await cli.cancel()
    got = await asyncio.wait_for(task, 10)
    assert cli._proc.returncode is not None and got[-1].type == "run.failed"
    await cli.cancel()                                         # idempotent


async def test_billing_mode_uses_injected_probe_and_unknown_on_error():
    async def claude(argv, env):
        assert argv == ["claude", "auth", "status"]
        assert "ADMIN_KEY" not in env
        return json.dumps({"loggedIn": True, "authMethod": "claude.ai"})

    assert await real_cli.ClaudeCLI(probe=claude).billing_mode() == "subscription"
    assert await real_cli.ClaudeCLI(probe=claude).list_models() is None


def test_register_real_adapters_registers_both_without_spawning():
    from aibroker.agent.registry import make_adapter
    real_cli.register_real_adapters()
    assert isinstance(make_adapter("agent:claude"), real_cli.ClaudeCLI)
    assert isinstance(make_adapter("agent:codex"), CodexCLI)


_MODEL_WORDINGS = [   # VERIFIED: code.claude.com/docs/en/errors.md
    "There's an issue with the selected model (claude-opus-x). It may not exist or you may not "
    "have access to it.",
    "Model claude-foo not found", "Model claude-foo is not a recognized model id",
    "Claude Opus is not available with the Claude Pro plan"]


@pytest.mark.parametrize("msg", _MODEL_WORDINGS)
def test_classify_claude_model_unavailable_wordings(msg):
    assert classify_failure(msg) == "model_unavailable"


def test_classify_codex_model_unavailable_wording_unverified():
    msg = "The 'gpt-x' model is not supported when using Codex with a ChatGPT account."
    assert classify_failure(msg) == "model_unavailable"


@pytest.mark.parametrize("msg", [
    _WEEKLY, "You've hit your Opus limit · resets 3:45pm", "You've hit your Sonnet limit",
    "Context limit reached · /compact or /clear to continue", "context limit exceeded",
    "Credit balance is too low", "rate limit exceeded", "Request rejected (429)",
    "The service is not available right now", "model overloaded", "Opus is experiencing high load",
    "file not found: a.txt", "command not found", "segfault",
    'MCP server failed: Model Context Protocol server "github" not found',
    "Error: model output file not found"])
def test_model_unavailable_does_not_swallow_quota_or_unrelated(msg):
    assert classify_failure(msg) != "model_unavailable"


def test_quota_wins_when_both_wordings_appear():
    assert classify_failure("Model x not found; you've hit your weekly limit") == "quota_exhausted"


def test_claude_parser_result_and_stderr_paths_classify_model_unavailable():
    from aibroker.agent.parsers import ClaudeParser
    p = ClaudeParser()
    out = p.feed(json.dumps({"type": "result", "is_error": True,
                             "result": "There's an issue with the selected model (x)"}))
    assert out[-1].error_class == "model_unavailable" and out[-1].reset_at is None
    assert ClaudeParser().finish(1, "Model x not found").error_class == "model_unavailable"


def test_model_unavailable_is_not_a_quota_pause():
    from aibroker.agent.accounts import _reset_of
    assert _reset_of("run.failed", {"error_class": "model_unavailable",
                                    "reset_at": "2099-01-01T00:00:00"}) is None
