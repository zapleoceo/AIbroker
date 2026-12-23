"""HeyGen Video 1: one durable submit, then bounded polling and MP4 download."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit

import httpx

from aibroker.providers.gemini_video import VideoRejected, VideoRequest
from aibroker.providers.provider_specs.heygen import HEYGEN_MODEL

_API = "https://api.heygen.com/v3/models/videos"
_WAITING = frozenset({"pending", "processing"})
_ID = re.compile(r"[A-Za-z0-9_-]{1,255}")
_CDN_SUFFIXES = (".heygen.ai", ".heygen.com")
_MAX_VIDEO_BYTES = 32 * 1024 * 1024
_TIMEOUT_S = 300
_POLL_S = 4
# USD per output second, never below HeyGen's published price (checked 2026-12-23).
# https://help.heygen.com/en/articles/17272995 lists text and image-to-video at 0.02 (480p) and
# 0.035 (768p), reference-to-video at 0.025 and 0.05. HeyGen's blog still says 0.06 for
# reference mode, so the higher reference rates stay.
_RATE = {"480p": 0.02, "768p": 0.035}
_REFERENCE_RATE = {"480p": 0.04, "768p": 0.06}


def estimate_heygen_cost(request: VideoRequest) -> float:
    reference = request.image and request.image_role != "first_frame"
    return (_REFERENCE_RATE if reference else _RATE)[request.resolution] * request.duration_s


def _body(request: VideoRequest) -> dict[str, Any]:
    if request.resolution not in _RATE or not 5 <= request.duration_s <= 15:
        raise VideoRejected("HeyGen requires 5–15 seconds at 480p or 768p")
    data: dict[str, Any] = {
        "model": "heygen-video-1", "mode": "text_to_video", "prompt": request.prompt,
        "duration": request.duration_s, "resolution": request.resolution,
        "aspect_ratio": request.aspect_ratio, "prompt_enhancement": "disabled",
    }
    first_frame = request.image_role == "first_frame"
    if (first_frame and not request.image) or (request.end_on_image and not first_frame):
        raise VideoRejected("HeyGen first/last frame needs an image used as the first frame")
    if request.image:
        image = {
            "type": "base64", "data": base64.b64encode(request.image).decode("ascii"),
            "media_type": request.image_mime or "image/jpeg",
        }
        if first_frame:
            data["mode"] = "image_to_video"
            del data["aspect_ratio"]      # the output follows the image
            data["image"] = image
            if request.end_on_image:
                data["end_image"] = image
        else:
            data["mode"] = "reference_to_video"
            data["prompt"] = "The person in <Picture 1> is the subject. " + request.prompt
            data["reference_images"] = [image]
    return data


Note = Callable[..., Awaitable[None]]


async def _checked(
    client: httpx.AsyncClient, method: str, url: str, *, api_key: str,
    body: dict[str, Any] | None = None, idem: str | None = None, note: Note | None = None,
) -> dict[str, Any]:
    """One HeyGen API call. Every failed or unexpected answer is kept on the job through
    `note` (status + body only; the key and headers never leave this function)."""
    headers = {"x-api-key": api_key}
    if idem:
        headers["Idempotency-Key"] = idem
    path = urlsplit(url).path

    async def keep(status: int | None, text: str) -> None:
        if note is not None:
            await note(method=method, path=path, status=status, body=text, secret=api_key)

    try:
        response = await client.request(method, url, json=body, headers=headers)
    except httpx.HTTPError as exc:
        await keep(None, f"{type(exc).__name__}: no HTTP response; the request may have "
                         "reached the provider")
        raise RuntimeError("HeyGen video API unreachable") from None
    if response.status_code in (400, 402, 404):
        await keep(response.status_code, response.text)
        raise VideoRejected(f"HeyGen video HTTP {response.status_code}; request unavailable or refused")
    if response.status_code not in (200, 202):
        await keep(response.status_code, response.text)
        raise RuntimeError(f"HeyGen video HTTP {response.status_code}")
    try:
        data = response.json()["data"]
    except (ValueError, TypeError, KeyError):
        await keep(response.status_code, response.text)
        raise RuntimeError("HeyGen video response did not contain a data envelope") from None
    if not isinstance(data, dict):
        await keep(response.status_code, response.text)
        raise RuntimeError("HeyGen video response data is not an object")
    return data


async def _download(client: httpx.AsyncClient, url: Any) -> bytes:
    if not isinstance(url, str):
        raise RuntimeError("HeyGen video returned no download URL")
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        valid = (parsed.scheme == "https" and host.endswith(_CDN_SUFFIXES)
                 and parsed.port in (None, 443) and not parsed.username and not parsed.password)
    except ValueError:
        valid = False
    if not valid:
        raise RuntimeError("HeyGen video download host rejected")
    video = bytearray()
    try:
        # The signed CDN URL supplies its own auth: no provider key or redirects.
        async with client.stream("GET", url) as response:
            if response.status_code != 200:
                raise RuntimeError("HeyGen CDN video unavailable")
            async for chunk in response.aiter_bytes(chunk_size=65536):
                video.extend(chunk)
                if len(video) > _MAX_VIDEO_BYTES:
                    raise VideoRejected("HeyGen returned an oversized clip")
    except httpx.HTTPError:
        raise RuntimeError("HeyGen CDN video unavailable") from None
    if len(video) < 12 or video[4:8] != b"ftyp":
        raise VideoRejected("HeyGen did not return an MP4")
    return bytes(video)


class HeyGenVideoTransport:
    """No fallback or automatic POST replay after a durable submit attempt."""

    async def generate_video(
        self, *, model: str, request: VideoRequest, api_key: str, dispatch: Any = None,
    ) -> tuple[bytes, dict[str, Any]]:
        from aibroker.services.media_dispatch import MediaUnknown, note_provider_response

        async def note(**kw: Any) -> None:
            await note_provider_response(dispatch.job_id, claim=getattr(dispatch, "claim", None),
                                         **kw)

        if dispatch is None or model != HEYGEN_MODEL:
            raise MediaUnknown("HeyGen requires its own durable paid-video dispatch")
        started = time.monotonic()
        body = _body(request)
        try:
            async with asyncio.timeout(_TIMEOUT_S), httpx.AsyncClient(
                timeout=25, follow_redirects=False,
            ) as client:
                state = await dispatch.load()
                if state["phase"] == "prepared":
                    # Workspace-safe key; the durable fence independently prevents resubmission.
                    idem = hashlib.sha256(
                        f"broker-heygen:{dispatch.job_id}:{state['fingerprint']}".encode()
                    ).hexdigest()
                    await dispatch.begin()
                    data = await _checked(client, "POST", _API, api_key=api_key,
                                          body=body, idem=idem, note=note)
                    job = data.get("video_id")
                    if not isinstance(job, str) or not _ID.fullmatch(job):
                        await note(method="POST", path=urlsplit(_API).path, status=None,
                                   body=f"2xx answer without a valid video_id: {str(data)[:800]}")
                        raise MediaUnknown("HeyGen receipt missing or malformed; no resubmit")
                    try:
                        await dispatch.receipt(job)
                    except Exception:
                        # HeyGen accepted (and may bill) this video: keep its id on the job, so
                        # it can never be closed as "no submission".
                        await note(method="POST", path=urlsplit(_API).path, status=None,
                                   body=f"accepted video_id={job}; storing the receipt failed")
                        raise
                else:
                    job = state["provider_id"]
                    if state["phase"] not in {"submitted", "settled"} or not (
                        isinstance(job, str) and _ID.fullmatch(job)
                    ):
                        raise MediaUnknown("HeyGen prior submission unknown; no resubmit")
                    data = {"status": "pending"}
                while data.get("status") in _WAITING:
                    await asyncio.sleep(_POLL_S)
                    await dispatch.authorize_http()
                    data = await _checked(client, "GET", f"{_API}/{job}", api_key=api_key,
                                          note=note)
                    if data.get("video_id") != job:
                        raise MediaUnknown("HeyGen returned a receipt for another video")
                if data.get("status") in {"cancelled", "failed"}:
                    raise VideoRejected("HeyGen video generation did not complete")
                if data.get("status") != "completed":
                    raise RuntimeError("HeyGen video returned an unknown status")
                await dispatch.authorize_http()
                video = await _download(client, data.get("video_url"))
        except TimeoutError:
            raise RuntimeError("HeyGen video wait timed out; submission will not be repeated") from None
        duration = data.get("duration")
        if not isinstance(duration, int | float) or not 0 < duration <= request.duration_s:
            duration = request.duration_s
        return video, {
            "model": model, "model_served": model, "mime_type": "video/mp4",
            "tokens_in": 0, "tokens_out": 0, "cost_usd": estimate_heygen_cost(request),
            "video_s": float(duration), "latency_ms": int((time.monotonic() - started) * 1000),
        }
