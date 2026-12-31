"""Office proposals are assistant events, never a grant of Office access."""
from __future__ import annotations

import json
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

import pytest

from aibroker.agent import events as ev
from aibroker.agent import executor
from aibroker.agent.adapter import AgentRunSpec, StreamEvent
from aibroker.agent.office_update import OfficeMessages
from aibroker.agent.parsers import ClaudeParser, CodexParser

PLAN = 'OFFICE {"steps":["Docs", {"text":"Check","done":false}],"progress":"Started"}'
FINISH = 'OFFICE {"step_done":1,"submit":"next","result":"Updated documentation."}'
NEXT = 'OFFICE {"submit":"next","result":"Updated documentation."}'


@pytest.mark.parametrize("text", [
    "plain text", "example " + PLAN, PLAN + " extra", "OFFICE {}", "OFFICE {",
    'OFFICE {"steps":[{"text":"x","ref":"fake"}]}', 'OFFICE {"submit":"send"}',
    'OFFICE {"progress":"x","task_id":"other"}', 'OFFICE {"step_done":true}',
    'OFFICE {"step_done":0}', 'OFFICE {"steps":[""]}', 'OFFICE {"progress":" "}',
    pytest.param('OFFICE {"result":"' + "x" * 2001 + '"}', id="large-result"),
    pytest.param("OFFICE " + " " * 33000 + '{"step_done":1}', id="large-message"),
])
def test_refused(text: str) -> None:
    assert OfficeMessages().read(ev.MessageDelta(text=text)) is None


def test_terminal_only_update() -> None:
    proposal = OfficeMessages().read(ev.RunCompleted(final_text=FINISH))
    assert proposal and ev.parse_event(proposal.model_dump()) == proposal


def test_terminal_report_with_next_step() -> None:
    messages = OfficeMessages()
    report = f"Prototype ready.\n\n```sh\ncheck prototype\n```\n\n{NEXT}\n\nProduction work remains."
    assert messages.read(ev.MessageDelta(text=report)) is None
    proposal = messages.read(ev.RunCompleted(final_text=report))
    assert proposal and proposal.update == json.loads(NEXT[7:])


def test_terminal_report_does_not_repeat_an_accepted_update() -> None:
    messages = OfficeMessages()
    assert messages.read(ev.MessageDelta(text=NEXT))
    assert messages.read(ev.MessageDelta(text=PLAN))
    assert messages.read(ev.RunCompleted(final_text=f"Prototype ready.\n\n{NEXT}")) is None


@pytest.mark.parametrize("report", [
    f"Example only:\n> {NEXT}",
    f"> Example only:\n{NEXT}\n",
    f"Example only: <!--\n\n{NEXT}\n\n-->",
    f"<blockquote>\n\n{NEXT}\n\n</blockquote>",
    f"Example only <pre>\n\n{NEXT}\n\n</pre>",
    f"Example only:\n    {NEXT}",
    f"Example only:\n```json\n\n{NEXT}\n\n```",
    f"Example only:\n~~~~json\n~~~\n\n{NEXT}\n\n~~~~",
    f"Two submissions:\n\n{NEXT}\n\n{NEXT}",
    f"Standalone command only:\n\n{FINISH}",
    'Standalone plan only:\n\nOFFICE {"submit":"next","result":"Ready","steps":["Check"]}',
    'Null extra field:\n\nOFFICE {"submit":"next","result":"Ready","progress":null}',
    'Duplicate key:\n\nOFFICE {"submit":"done","result":"Ready","submit":"next"}',
    'Not an object:\n\nOFFICE [["submit","next"],["result","Ready"]]',
    'No result:\n\nOFFICE {"submit":"next"}',
    'No permission to finish:\n\nOFFICE {"submit":"done","result":"Released"}',
    'Wrong card:\n\nOFFICE {"submit":"next","result":"Ready","task_id":"other"}',
])
def test_terminal_report_ignores_examples_and_ambiguous_submissions(report: str) -> None:
    assert OfficeMessages().read(ev.RunCompleted(final_text=report)) is None


class _Stream:
    def __init__(self, terminal_report: bool = False) -> None:
        self.terminal_report = terminal_report

    async def start(self, spec: AgentRunSpec) -> AsyncIterator[StreamEvent]:
        yield ev.ToolResult(call_id="mock", ok=True, output=FINISH)
        final = f"Prototype ready.\n\n{NEXT}\n\nProduction work remains." if self.terminal_report else FINISH
        for text in (PLAN, final):
            if spec.capability == "agent:codex":
                chunk = CodexParser().feed(json.dumps({
                    "type": "item.completed", "item": {"type": "agent_message", "text": text}}))
            else:
                chunk = ClaudeParser().feed(json.dumps({
                    "type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}))
            for item in chunk:
                yield item
        yield ev.RunCompleted(final_text=final)


@pytest.mark.asyncio
@pytest.mark.parametrize("capability", ["agent:codex", "agent:claude"])
@pytest.mark.parametrize("project", [False, True])
@pytest.mark.parametrize("terminal_report", [False, True])
async def test_stream(monkeypatch: pytest.MonkeyPatch, capability: str, project: bool, terminal_report: bool) -> None:
    append = AsyncMock()
    monkeypatch.setattr(executor, "append_event", append)
    monkeypatch.setattr(executor, "note_answer", AsyncMock())
    spec = AgentRunSpec(10, capability, "task", ".", "fake", executor_project=project)
    terminal, _ = await executor._stream(10, _Stream(terminal_report), spec, {}, 10, 10, executor.ExecConfig("."))
    assert isinstance(terminal, ev.RunCompleted)
    proposals = [c.args[1].update for c in append.await_args_list if isinstance(c.args[1], ev.OfficeUpdate)]
    assert proposals == ([json.loads(line[7:]) for line in (PLAN, NEXT if terminal_report else FINISH)] if project else [])
