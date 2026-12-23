"""Recognized model families for following a subscription version."""
from __future__ import annotations

import re

_CODEX = re.compile(r"codex-sub/gpt-([0-9]{1,3})(?:\.([0-9]{1,3}))?-(astra|sol|terra|luna)")
_CLAUDE = re.compile(r"claude-sub/claude-(opus|sonnet|haiku|fable)-([0-9]{1,3})-([0-9]{1,3})")


def subscription_family(model_id: str) -> tuple[str, tuple[int, int]] | None:
    """Return an exact project grant token and the numeric version of a known family."""
    if m := _CODEX.fullmatch(model_id):
        return f"family:codex-sub/{m[3]}", (int(m[1]), int(m[2] or 0))
    if m := _CLAUDE.fullmatch(model_id):
        return f"family:claude-sub/{m[1]}", (int(m[2]), int(m[3]))
    return None


def served_as(requested: str, served: str) -> bool:
    """The exact model, or its dated release (`claude-x-1-20270101` for `claude-x-1`)."""
    return served == requested or re.fullmatch(re.escape(requested) + r"-\d{8}", served) is not None
