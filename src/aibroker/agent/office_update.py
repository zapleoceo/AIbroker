"""Run-scoped Office messages from either executor CLI. No Office credentials enter the workspace."""
from __future__ import annotations

import json
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from aibroker.agent.events import MessageDelta, OfficeUpdate, RunCompleted

_Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
_MAX_MESSAGE = 32_768
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_RAW_HTML = re.compile(r"<(?:/?[A-Za-z]|[!?])")
_PREFIX = "OFFICE "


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
    if len(text) > _MAX_MESSAGE or not text.startswith(_PREFIX):
        return None
    try:
        update = _Update.model_validate_json(text[len(_PREFIX):]).model_dump(exclude_none=True)
    except ValidationError:
        return None
    return OfficeUpdate(update=update) if update else None


def _terminal_next(text: str) -> OfficeUpdate | None:
    """One explicit next submission in the executor's final report, outside code and quotes."""
    if len(text) > _MAX_MESSAGE:
        return None
    # Blank boundaries make this a top-level paragraph, not lazy Markdown quote/list text.
    lines = ["", *text.split("\n"), ""]
    fence = ""
    command = None
    for i, line in enumerate(lines[1:-1], start=1):
        if match := _FENCE.match(line):
            marker, tail = match.groups()
            if fence:
                if marker.startswith(fence) and not tail.strip():
                    fence = ""
            elif marker[0] != "`" or "`" not in tail:
                fence = marker
        elif not fence:
            if _RAW_HTML.search(line):
                return None  # No embedded commands in reports with raw, non-fenced HTML.
            if line.startswith(_PREFIX) and not (lines[i - 1].strip() or lines[i + 1].strip()):
                if command is not None:
                    return None
                command = line.rstrip("\r")
    if command is None:
        return None
    try:
        pairs = json.loads(command[len(_PREFIX):], object_pairs_hook=tuple)
    except (ValueError, RecursionError):
        return None
    # Inspect the raw object before Pydantic drops null fields and collapses duplicate keys.
    if not isinstance(pairs, tuple) or len(pairs) != 2 or dict(pairs).keys() != {"submit", "result"}:
        return None
    update = _parse(command)
    return update if update and update.update.get("submit") == "next" and update.update.get("result") else None


class OfficeMessages:
    """Both CLIs repeat the last assistant message at completion. Emit its intent only once."""

    def __init__(self) -> None:
        self.last: OfficeUpdate | None = None
        self.next_results: set[str] = set()

    def read(self, event: MessageDelta | RunCompleted) -> OfficeUpdate | None:
        if isinstance(event, MessageDelta):
            update = _parse(event.text.strip())
            if update is None:
                return None
            self.last = update
        else:
            update = _parse(event.final_text.strip()) or _terminal_next(event.final_text)
            if update is None or update == self.last:
                return None
            if update.update.get("submit") == "next" and update.update.get("result") in self.next_results:
                return None
        if update.update.get("submit") == "next" and (result := update.update.get("result")):
            self.next_results.add(result)
        return update
