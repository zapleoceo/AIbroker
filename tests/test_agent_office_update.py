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


class _Stream:
    async def start(self, spec: AgentRunSpec) -> AsyncIterator[StreamEvent]:
        yield ev.ToolResult(call_id="mock", ok=True, output=PLAN)
        for text in (PLAN, FINISH):
            if spec.capability == "agent:codex":
                chunk = CodexParser().feed(json.dumps({
                    "type": "item.completed", "item": {"type": "agent_message", "text": text}}))
            else:
                chunk = ClaudeParser().feed(json.dumps({
                    "type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}))
            for item in chunk:
                yield item
        yield ev.RunCompleted(final_text=FINISH)


@pytest.mark.asyncio
@pytest.mark.parametrize("capability", ["agent:codex", "agent:claude"])
@pytest.mark.parametrize("project", [False, True])
async def test_stream(monkeypatch: pytest.MonkeyPatch, capability: str, project: bool) -> None:
    append = AsyncMock()
    monkeypatch.setattr(executor, "append_event", append)
    monkeypatch.setattr(executor, "note_answer", AsyncMock())
    spec = AgentRunSpec(10, capability, "task", ".", "fake", executor_project=project)
    terminal, _ = await executor._stream(10, _Stream(), spec, {}, 10, 10, executor.ExecConfig("."))
    assert isinstance(terminal, ev.RunCompleted)
    proposals = [c.args[1].update for c in append.await_args_list if isinstance(c.args[1], ev.OfficeUpdate)]
    assert proposals == ([json.loads(line[7:]) for line in (PLAN, FINISH)] if project else [])
