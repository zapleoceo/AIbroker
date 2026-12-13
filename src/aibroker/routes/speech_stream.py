"""POST /v1/speech/stream — text → speech, streamed while it is generated.

The body is the /v1/speech `SpeechRequest`. The answer is raw PCM (`audio/l16`, 24 kHz
mono 16-bit little-endian, no header) sent in chunks as Google produces them, so a caller
on a phone line starts playing ~0.4 s after the request. Errors before the first audio
are ordinary HTTP answers (403 scope, 422 body, 400 pin, 503 no paid key, 502 every key
failed); a failure after audio went out cuts the stream short.

The synthesis runs in its own task: a caller that hangs up mid-phrase (barge-in) does not
cancel it, so the phrase Google already generated is still booked at its real cost.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse

from aibroker.auth import ProjectCtx, require_project
from aibroker.providers.gemini_tts_stream import PCM_MIME, PCM_RATE_HZ
from aibroker.routes.proxy import SpeechRequest, _require_capability_scope, _validate_pin
from aibroker.routing import scope_for
from aibroker.services.request_cap import admit_request
from aibroker.services.speech_service import SpeechFailed
from aibroker.services.speech_stream import SpeechStreamOutcome, run_speech_stream

log = logging.getLogger(__name__)

router = APIRouter(tags=["proxy"])

# Strong references to running syntheses: the loop keeps only weak ones, and a caller
# that disconnects stops reading without cancelling the task.
_running: set[asyncio.Task[Any]] = set()


@dataclass
class _End:
    outcome: SpeechStreamOutcome | None = None
    error: Exception | None = None


async def _produce(queue: asyncio.Queue[bytes | _End], **kwargs: Any) -> None:
    async def sink(chunk: bytes) -> None:
        queue.put_nowait(chunk)
    try:
        outcome = await run_speech_stream(sink=sink, **kwargs)
    except Exception as exc:  # noqa: BLE001 — handed to the reader, which answers or cuts
        queue.put_nowait(_End(error=exc))
        return
    queue.put_nowait(_End(outcome=outcome))


def _first_error(end: _End) -> HTTPException:
    if isinstance(end.error, SpeechFailed):
        return HTTPException(502, f"speech failed: {end.error}")
    if end.error is not None:
        return HTTPException(500, "speech stream failed")
    return HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                         "no paid gemini key carries llm:speech")


async def _pcm(first: bytes, queue: asyncio.Queue[bytes | _End]) -> AsyncIterator[bytes]:
    yield first
    while True:
        item = await queue.get()
        if isinstance(item, _End):
            if item.error is not None:
                log.warning("speech stream cut after audio: %s", item.error)
            return
        yield item


@router.post("/speech/stream")
async def speech_stream_endpoint(
    body: SpeechRequest,
    ctx: ProjectCtx = Depends(require_project),
) -> StreamingResponse:
    """Text → raw 24 kHz PCM, streamed. Same lane, keys and caps as /v1/speech."""
    _require_capability_scope(ctx, scope_for("speech"))
    _validate_pin(body.model, "speech")
    await admit_request(ctx.project)
    queue: asyncio.Queue[bytes | _End] = asyncio.Queue()
    task = asyncio.create_task(_produce(
        queue, project=ctx.project, text=body.text, voice=body.voice, style=body.style,
        model=body.model, workflow=body.workflow))
    _running.add(task)
    task.add_done_callback(_running.discard)
    first = await queue.get()
    if isinstance(first, _End):
        raise _first_error(first)
    return StreamingResponse(_pcm(first, queue), media_type=PCM_MIME,
                             headers={"X-Audio-Rate": str(PCM_RATE_HZ)})
