"""POST /v1/voice/reply — the text of one spoken reply in a live call, synchronously.

The narrow sync exception to the async chat lane (services/voice_reply.py): paid gemini
keys with `llm:chat`, a hard timeout, fixed error texts (`502 voice reply failed:
<category>`, `503` no paid key for the model now). The provider's own text never reaches
the caller or the logs.
"""
from __future__ import annotations

import asyncio
import contextlib
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from aibroker.auth import ProjectCtx, require_project
from aibroker.config import get_settings
from aibroker.providers.gemini_voice_reply import Turn
from aibroker.routes.proxy import _require_capability_scope, _validate_pin
from aibroker.routing import scope_for
from aibroker.services.request_cap import admit_request
from aibroker.services.voice_reply import (
    CAPABILITY,
    PROVIDER,
    VoiceReplyFailed,
    run_voice_reply,
)

router = APIRouter(tags=["proxy"])

# The running replies: the loop keeps only weak references, and a reply whose caller hung
# up must still finish its attempt (its cost is booked once, by the attempt itself).
_running: set[asyncio.Task[Any]] = set()

MAX_SYSTEM_CHARS = 60_000
MAX_TURNS = 60
MAX_TURN_CHARS = 2_000
MAX_REPLY_TOKENS = 400


class VoiceTurn(BaseModel):
    role: Literal["user", "model"]
    text: str = Field(min_length=1, max_length=MAX_TURN_CHARS)


class VoiceReplyRequest(BaseModel):
    system: str = Field(min_length=1, max_length=MAX_SYSTEM_CHARS)
    turns: list[VoiceTurn] = Field(min_length=1, max_length=MAX_TURNS)
    model: str | None = Field(None, description="a gemini chat model (gemini-3.5-flash-lite "
                                                "by default)")
    max_tokens: int = Field(200, ge=16, le=MAX_REPLY_TOKENS)
    workflow: str | None = None


class VoiceReplyResponse(BaseModel):
    text: str
    model: str
    tokens_in: int
    tokens_out: int
    cost_usd: float
    latency_ms: int
    request_id: int


async def _hang_up(request: Request, gone: asyncio.Event) -> None:
    """Sets `gone` when the client disconnects (the body was already read)."""
    while (await request.receive()).get("type") != "http.disconnect":
        pass
    gone.set()


@router.post("/voice/reply", response_model=VoiceReplyResponse)
async def voice_reply_endpoint(
    body: VoiceReplyRequest,
    ctx: ProjectCtx = Depends(require_project),
    request: Request = None,  # type: ignore[assignment]  # FastAPI injects it
) -> VoiceReplyResponse:
    """One short reply text for a live call, or a fast, fixed failure. Off (404) unless
    `VOICE_REPLY_ENABLED`: nothing is admitted, reserved or asked."""
    if not get_settings().VOICE_REPLY_ENABLED:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "voice reply is not enabled")
    _require_capability_scope(ctx, scope_for(CAPABILITY))
    _validate_pin(body.model, CAPABILITY, [PROVIDER])
    await admit_request(ctx.project)
    gone = asyncio.Event()
    task = asyncio.ensure_future(run_voice_reply(
        project=ctx.project, system=body.system,
        turns=[Turn(t.role, t.text) for t in body.turns], model=body.model,
        max_tokens=body.max_tokens, workflow=body.workflow, gone=gone))
    _running.add(task)
    task.add_done_callback(_running.discard)
    # Under a real server a non-streaming handler is not cancelled when the client goes
    # away: watch for the ASGI http.disconnect after the body (Astra #9303).
    watcher = asyncio.ensure_future(_hang_up(request, gone)) if request is not None else None
    try:
        # Shielded: a cancelled request (the caller hung up, a shutdown) does not cancel the
        # attempt mid-call; it ends on its own deadline and books what Google answered.
        outcome = await asyncio.shield(task)
    except asyncio.CancelledError:
        gone.set()                    # the attempt in flight ends; no other key is tried
        raise
    except VoiceReplyFailed as e:
        raise HTTPException(502, f"voice reply failed: {e.reason}") from None
    finally:
        if watcher is not None:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await watcher
    if outcome is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                            "no paid gemini key carries llm:chat for this model now")
    return VoiceReplyResponse(
        text=outcome.text, model=outcome.model, tokens_in=outcome.tokens_in,
        tokens_out=outcome.tokens_out, cost_usd=outcome.cost_usd,
        latency_ms=outcome.latency_ms, request_id=outcome.request_id)
