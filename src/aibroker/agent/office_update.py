"""Run-scoped Office messages from either executor CLI. No Office credentials enter the workspace."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from aibroker.agent.events import MessageDelta, OfficeUpdate, RunCompleted

_Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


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
    if len(text) > 32_768 or not text.startswith("OFFICE "):
        return None
    try:
        update = _Update.model_validate_json(text[7:]).model_dump(exclude_none=True)
    except ValidationError:
        return None
    return OfficeUpdate(update=update) if update else None


class OfficeMessages:
    """Both CLIs repeat the last assistant message at completion. Emit its intent only once."""

    def __init__(self) -> None:
        self.last: OfficeUpdate | None = None

    def read(self, event: MessageDelta | RunCompleted) -> OfficeUpdate | None:
        if isinstance(event, MessageDelta):
            self.last = _parse(event.text.strip())
            return self.last
        final = _parse(event.final_text.strip())
        return final if final != self.last else None
