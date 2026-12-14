"""The API gives a wake call 0.25 s and hangs up; the worker must not log that as a crash."""
from __future__ import annotations

import asyncio

import pytest

from aibroker.agent import rpc

_WAKE = (b"POST /internal/v1/wake HTTP/1.1\r\nContent-Length: 13\r\n\r\n"
         b'{"job_id": 7}')


class _Writer:
    """A peer that has gone away: `fails` names the step that notices it."""

    def __init__(self, fails: str, error: type[OSError]) -> None:
        self.fails, self.error, self.closed = fails, error, False

    def write(self, data: bytes) -> None:
        pass

    async def drain(self) -> None:
        if self.fails == "drain":
            raise self.error("Connection lost")

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        if self.fails in ("drain", "wait_closed"):
            raise self.error("Broken pipe")


@pytest.mark.parametrize("fails, error", [
    ("drain", ConnectionResetError), ("drain", BrokenPipeError),
    ("wait_closed", BrokenPipeError)])
async def test_a_client_that_hangs_up_before_the_reply_is_not_an_error(fails, error):
    reader, wake = asyncio.StreamReader(), asyncio.Event()
    reader.feed_data(_WAKE)
    reader.feed_eof()
    writer = _Writer(fails, error)
    await rpc._handle(reader, writer, "agent:codex", wake)
    assert wake.is_set() and writer.closed


async def test_a_reset_while_reading_is_not_an_error():
    class _Reader:
        async def readuntil(self, _sep):
            raise ConnectionResetError("Connection lost")

    wake, writer = asyncio.Event(), _Writer("", ConnectionResetError)
    await rpc._handle(_Reader(), writer, "agent:codex", wake)
    assert writer.closed and not wake.is_set()
