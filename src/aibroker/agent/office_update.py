"""Run-scoped Office messages from either executor CLI. No Office credentials enter the workspace."""
from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from aibroker.agent.events import MessageDelta, OfficeUpdate, RunCompleted

_Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
_MAX_MESSAGE = 32_768
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


class _Step(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: _Text
    done: bool = False


class _Update(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    progress: _Text | None = None
    steps: list[_Text | _Step] | None = Field(None, max_length=100)
    step_done: int | None = Field(None, ge=1, le=100)
    result: _Text | None = None
    submit: Literal["next", "review", "done"] | None = None


def _parse(text: str) -> OfficeUpdate | None:
    if len(text) > _MAX_MESSAGE or not text.startswith("OFFICE "):
        return None
    try:
        update = _Update.model_validate_json(text[7:]).model_dump(exclude_none=True)
    except ValidationError:
        return None
    return OfficeUpdate(update=update) if update else None


def _terminal_next(text: str) -> OfficeUpdate | None:
    """One explicit next submission in the executor's final report, outside code and quotes."""
    if len(text) > _MAX_MESSAGE:
        return None
    fence = ""
    command = None
    for line in text.split("\n"):
        if match := _FENCE.match(line):
            marker, tail = match.groups()
            if fence:
                if marker.startswith(fence) and not tail.strip():
                    fence = ""
            elif marker[0] != "`" or "`" not in tail:
                fence = marker
        elif not fence and line.startswith("OFFICE "):
            if command is not None:
                return None
            command = line.rstrip("\r")
    update = _parse(command) if command is not None else None
    if update and update.update.keys() == {"submit", "result"} and update.update["submit"] == "next":
        return update
    return None


class OfficeMessages:
    """Both CLIs repeat the last assistant message at completion. Emit its intent only once."""

    def __init__(self) -> None:
        self.last: OfficeUpdate | None = None

    def read(self, event: MessageDelta | RunCompleted) -> OfficeUpdate | None:
        if isinstance(event, MessageDelta):
            update = _parse(event.text.strip())
            if update is not None:
                self.last = update
            return update
        final = _parse(event.final_text.strip()) or _terminal_next(event.final_text)
        return final if final != self.last else None
