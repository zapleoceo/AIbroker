"""Bounded inspection of the media an A1 request references: size, and image dimensions.

The Broker reads each URL once, up to the Vivix size limit, and only from public HTTPS hosts,
so a client URL cannot reach the Broker's own network. Nothing is stored.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import ipaddress
import socket
from typing import Any
from urllib.parse import urlsplit

import httpx
from PIL import Image, UnidentifiedImageError

from aibroker.providers.gemini_video import VideoRejected
from aibroker.providers.vivix_media import MediaEvidence

_LIMIT = 10 * 1024 * 1024
_TIMEOUT = httpx.Timeout(20, connect=5)


def a1_references(inputs: dict[str, Any]) -> list[tuple[str, str]]:
    """(url, kind) pairs that validate_media requires evidence for."""
    refs = [(inputs["first_frame_image"], "image")]
    if inputs.get("audio"):
        refs.append((inputs["audio"], "audio"))
    for segment in inputs.get("segments") or []:
        if segment.get("first_frame_image"):
            refs.append((segment["first_frame_image"], "image"))
        if segment.get("audio_url"):
            refs.append((segment["audio_url"], "audio"))
    return list(dict.fromkeys(refs))


async def _public_host(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise VideoRejected("Vivix media must be a public HTTPS URL")
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(parts.hostname, parts.port or 443,
                                                             type=socket.SOCK_STREAM)
    except OSError as exc:
        raise VideoRejected("Vivix media host does not resolve") from exc
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if not address.is_global:
            raise VideoRejected("Vivix media must be on a public host")


async def fetch(url: str) -> bytes:  # pragma: no cover — thin network I/O, mocked in tests
    await _public_host(url)
    async with (
        httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False, trust_env=False) as client,
        client.stream("GET", url) as response,
    ):
        if response.status_code != 200:
            raise VideoRejected("Vivix media URL did not answer 200")
        raw = bytearray()
        async for chunk in response.aiter_bytes(64 * 1024):
            raw.extend(chunk)
            if len(raw) > _LIMIT:
                raise VideoRejected("Vivix media exceeds 10 MB")
        return bytes(raw)


def _evidence(kind: str, raw: bytes) -> MediaEvidence:
    source = "broker-fetch sha256:" + hashlib.sha256(raw).hexdigest()
    if kind == "image":
        try:
            with Image.open(io.BytesIO(raw)) as image:
                width, height = image.size
        except (UnidentifiedImageError, OSError) as exc:
            raise VideoRejected("Vivix first frame is not a readable image") from exc
        return MediaEvidence("image", len(raw), source, width=width, height=height)
    return MediaEvidence("audio", len(raw), source)


async def inspect_a1(inputs: dict[str, Any]) -> dict[str, MediaEvidence]:
    out: dict[str, MediaEvidence] = {}
    for url, kind in a1_references(inputs):
        raw = await fetch(url)
        if not raw:
            raise VideoRejected("Vivix media is empty")
        out[url] = _evidence(kind, raw)
    return out
