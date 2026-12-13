"""POST /v1/speech/stream — text → speech, streamed while it is generated.

The body is the /v1/speech `SpeechRequest`. The answer is raw PCM (`audio/l16`, 24 kHz
mono 16-bit little-endian, no header) sent in chunks as Google produces them, so a caller
on a phone line starts playing ~0.4 s after the request. Errors before the first audio
are ordinary HTTP answers with a fixed text (403 scope, 422 body, 400 pin, 503 no paid
key for the model, 502 `speech failed: <category>` — `rate_limited`, `budget` or
`provider_error`); a failure after audio went out cuts the stream short. The provider's
own error text never reaches the caller.

A caller that hangs up stops the synthesis: before the first chunk the route itself watches
for the ASGI `http.disconnect`, after it the streaming response's disconnect closes the
reader. Either way the next part raises `StopStream` in the provider, which closes
Google's stream, and the attempt is booked once with what Google already produced. Between the synthesis and the caller at
most `QUEUE_PARTS` chunks wait (back-pressure on a slow reader, never unbounded memory).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import Response, StreamingResponse

from aibroker.auth import ProjectCtx, require_project
from aibroker.providers.gemini_tts_stream import PCM_MIME, PCM_RATE_HZ, StopStream
from aibroker.routes.proxy import SpeechRequest, _require_capability_scope, _validate_pin
from aibroker.routing import scope_for
from aibroker.services.request_cap import admit_request
from aibroker.services.speech_stream import (
    FAILED,
    SpeechStreamFailed,
    SpeechStreamOutcome,
    run_speech_stream,
)

log = logging.getLogger(__name__)

router = APIRouter(tags=["proxy"])

QUEUE_PARTS = 256           # ~18 s of audio in ~70 ms parts; then the synthesis waits
CLIENT_GONE = 499           # nobody reads this answer: the client left before audio

# Strong references to running syntheses: the loop keeps only weak ones.
_running: set[asyncio.Task[Any]] = set()


@dataclass
class _End:
    outcome: SpeechStreamOutcome | None = None
    error: Exception | None = None


class Relay:
    """Parts from the synthesis to the caller, bounded; `leave()` when the caller is gone.

    The end of the synthesis is a flag of its own (`finish`), not an item of the bounded
    queue, so a full buffer can never swallow it: a slow reader gets every part and then
    the end."""

    def __init__(self, size: int = QUEUE_PARTS) -> None:
        self.queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=size)
        self.gone = False
        self.result: _End | None = None
        self.ended = asyncio.Event()

    async def sink(self, chunk: bytes) -> None:
        if self.gone:
            raise StopStream
        await self.queue.put(chunk)
        if self.gone:                 # left while we waited for room
            raise StopStream

    def finish(self, end: _End) -> None:
        self.result = end
        self.ended.set()

    async def next(self) -> bytes | _End:
        """The next part, or the end once every part was taken. Cancelled while waiting,
        it cancels and awaits both of its own waits: no task is left behind."""
        while True:
            if not self.queue.empty():
                return self.queue.get_nowait()
            if self.result is not None:
                return self.result
            part = asyncio.ensure_future(self.queue.get())
            ended = asyncio.ensure_future(self.ended.wait())
            try:
                await asyncio.wait({part, ended}, return_when=asyncio.FIRST_COMPLETED)
                if part.done() and not part.cancelled():
                    return part.result()
            finally:
                await _drop(part, ended)

    def leave(self) -> None:
        """The caller is gone: free a synthesis waiting for room; its next part stops it."""
        self.gone = True
        with contextlib.suppress(asyncio.QueueEmpty):
            while True:
                self.queue.get_nowait()


async def _produce(relay: Relay, **kwargs: Any) -> None:
    try:
        outcome = await run_speech_stream(sink=relay.sink, **kwargs)
    except Exception as exc:  # noqa: BLE001 — handed to the reader, which answers or cuts
        relay.finish(_End(error=exc))
        return
    relay.finish(_End(outcome=outcome))


async def _drop(*tasks: asyncio.Future[Any]) -> None:
    """Cancel and await: a cancelled wait never outlives the one who waited."""
    for task in tasks:
        task.cancel()
    for task in tasks:
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task                # its outcome was read (or does not matter) already


async def first_part(relay: Relay, hang_up: Awaitable[None]) -> bytes | _End | None:
    """The first part (or the end) — or None when the client left. A hang-up wins every
    race, also one that ended at the same moment as the first part: the synthesis is
    stopped (`leave`) and nothing is sent."""
    first = asyncio.ensure_future(relay.next())
    gone = asyncio.ensure_future(hang_up)
    try:
        await asyncio.wait({first, gone}, return_when=asyncio.FIRST_COMPLETED)
    except asyncio.CancelledError:
        relay.leave()
        raise
    finally:
        left = gone.done() and not gone.cancelled() and gone.exception() is None
        item = first.result() if first.done() and not first.cancelled() else None
        await _drop(first, gone)
    if left or item is None:
        relay.leave()
        return None
    return item


async def _hang_up(request: Request) -> None:
    """Returns when the client disconnects (the body was already read by the route)."""
    while (await request.receive()).get("type") != "http.disconnect":
        pass


def _first_error(end: _End) -> HTTPException:
    if isinstance(end.error, SpeechStreamFailed):
        return HTTPException(502, f"speech failed: {end.error.reason}")
    if end.error is not None:
        log.warning("speech stream failed (%s)", type(end.error).__name__)
        return HTTPException(502, f"speech failed: {FAILED}")
    return HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                         "no paid gemini key carries llm:speech for this model now")


async def _pcm(first: bytes, relay: Relay) -> AsyncIterator[bytes]:
    try:
        yield first
        while True:
            item = await relay.next()
            if isinstance(item, _End):
                if item.error is not None:
                    reason = getattr(item.error, "reason", type(item.error).__name__)
                    log.warning("speech stream cut after audio (%s)", reason)
                return
            yield item
    finally:
        relay.leave()                 # finished, failed or the caller hung up


@router.post("/speech/stream")
async def speech_stream_endpoint(
    body: SpeechRequest,
    request: Request,
    ctx: ProjectCtx = Depends(require_project),
) -> Response:
    """Text → raw 24 kHz PCM, streamed. Same lane, keys and caps as /v1/speech."""
    _require_capability_scope(ctx, scope_for("speech"))
    _validate_pin(body.model, "speech")
    await admit_request(ctx.project)
    relay = Relay()
    task = asyncio.create_task(_produce(
        relay, project=ctx.project, text=body.text, voice=body.voice, style=body.style,
        model=body.model, workflow=body.workflow))
    _running.add(task)
    task.add_done_callback(_running.discard)
    item = await first_part(relay, _hang_up(request))
    if item is None:                  # hung up before the first chunk: the synthesis stopped
        return Response(status_code=CLIENT_GONE)
    if isinstance(item, _End):
        raise _first_error(item)
    return StreamingResponse(_pcm(item, relay), media_type=PCM_MIME,
                             headers={"X-Audio-Rate": str(PCM_RATE_HZ)})
