"""Broker-owned GPT-Live WebRTC peer for caller audio and camera frames.

No upstream SDP or API credential is handed to the caller. A lost Broker worker
cannot leave an independently connected browser continuing to consume media.
The existing authenticated project WebSocket owns the peer and its cost hold.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import io
import math
import time
from fractions import Fraction
from typing import Any
from urllib.parse import quote

import httpx
import websockets
from aiortc import (
    MediaStreamTrack,
    RTCConfiguration,
    RTCPeerConnection,
    RTCRtpSender,
    RTCSessionDescription,
)
from aiortc.mediastreams import MediaStreamError
from av import AudioFrame, VideoFrame
from PIL import Image

from aibroker.providers.live_camera import CameraInputError
from aibroker.providers.openai_live import (
    MODEL,
    RATE_HZ,
    VOICES,
    OpenAILiveSession,
    setup_message,
)
from aibroker.providers.provider_errors import with_billed_usage

CREATE_URL = "https://api.openai.com/v1/live/sessions"
ATTACH_URL = "wss://api.openai.com/v1/live/sessions/{session_id}/attach"
AUDIO_SAMPLES = 480  # 20 ms of mono PCM24k
AUDIO_BYTES = 2 * AUDIO_SAMPLES
MAX_JPEG_BYTES = 256 * 1024
MAX_VIDEO_PIXELS = 1280 * 720
VIDEO_INTERVAL = 0.2  # camera input at up to 5 fps, no accumulating image queue
# Explicit provider refusal, not a timeout or an ambiguous server failure.
_CREATE_REFUSED = frozenset({400, 401, 402, 403, 404, 405, 413, 415, 422, 429})


class CallerAudioTrack(MediaStreamTrack):
    kind = "audio"

    def __init__(self) -> None:
        super().__init__()
        self.pending = bytearray()
        self.samples = 0
        self.origin: float | None = None

    def feed(self, data: bytes) -> None:
        if len(data) > RATE_HZ * 4:
            raise ValueError("audio frame exceeds two seconds")
        self.pending.extend(data)
        overflow = len(self.pending) - RATE_HZ * 2
        if overflow > 0:
            del self.pending[:overflow + overflow % 2]  # keep an aligned, bounded one-second tail

    async def recv(self) -> AudioFrame:
        if self.origin is None:
            self.origin = time.monotonic()
        await asyncio.sleep(max(0.0, self.origin + self.samples / RATE_HZ - time.monotonic()))
        complete = min(AUDIO_BYTES, len(self.pending) // 2 * 2)
        data = bytes(self.pending[:complete]).ljust(AUDIO_BYTES, b"\0")
        del self.pending[:complete]
        frame = AudioFrame(format="s16", layout="mono", samples=AUDIO_SAMPLES)
        frame.planes[0].update(data)
        frame.sample_rate = RATE_HZ
        frame.pts = self.samples
        frame.time_base = Fraction(1, RATE_HZ)
        self.samples += AUDIO_SAMPLES
        return frame


class CallerVideoTrack(MediaStreamTrack):
    kind = "video"

    def __init__(self) -> None:
        super().__init__()
        self.latest: asyncio.Queue[VideoFrame | None] = asyncio.Queue(maxsize=1)
        self.receiving = False
        self.stopped = asyncio.Event()
        self.started_at = time.monotonic()
        self.last_frame_at = 0.0
        self.last_decode_at = -math.inf
        self.last_pts = -1

    def feed(self, payload: str) -> bool:
        if self.readyState != "live":
            raise CameraInputError("camera_track_stopped")
        if len(payload) > (MAX_JPEG_BYTES * 4 // 3 + 8):
            raise CameraInputError("jpeg_size")
        now = time.monotonic()
        if now - self.last_decode_at < VIDEO_INTERVAL:
            return False
        self.last_decode_at = now
        try:
            raw = base64.b64decode(payload, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise CameraInputError("invalid_base64") from exc
        if not raw or len(raw) > MAX_JPEG_BYTES:
            raise CameraInputError("jpeg_size")

        try:
            with Image.open(io.BytesIO(raw), formats=("JPEG",)) as image:
                width, height = image.size
                if min(width, height) < 2 or width * height > MAX_VIDEO_PIXELS:
                    raise CameraInputError("jpeg_dimensions")
                rgb = image.convert("RGB")
        except Image.DecompressionBombError as exc:
            raise CameraInputError("jpeg_dimensions") from exc
        except OSError as exc:
            raise CameraInputError("invalid_jpeg") from exc
        if width % 2 or height % 2:
            # libx264 cannot encode odd dimensions in the negotiated YUV420 format.
            rgb = rgb.crop((0, 0, width - width % 2, height - height % 2))
        frame = VideoFrame.from_image(rgb)
        if self.latest.full():
            self.latest.get_nowait()
        self.latest.put_nowait(frame)
        return True

    async def recv(self) -> VideoFrame:
        self.receiving = True
        try:
            if self.readyState != "live":
                raise MediaStreamError
            await asyncio.sleep(max(0.0, self.last_frame_at + VIDEO_INTERVAL - time.monotonic()))
            frame = await self.latest.get()
            if frame is None or self.readyState != "live":
                raise MediaStreamError
            self.last_frame_at = time.monotonic()
            self.last_pts = max(self.last_pts + 1, int((self.last_frame_at - self.started_at) * 90_000))
            frame.pts = self.last_pts
            frame.time_base = Fraction(1, 90_000)
            return frame
        finally:
            self.receiving = False
            if self.readyState != "live":
                self.stopped.set()

    def stop(self) -> None:
        if self.readyState != "live":
            return
        super().stop()
        if self.latest.full():
            self.latest.get_nowait()
        self.latest.put_nowait(None)
        if not self.receiving:
            self.stopped.set()


def webrtc_setup(*, voice: str, system: str, language: str | None, sdp: str) -> dict[str, Any]:
    config = setup_message(voice=voice, system=system, language=language)["session"]
    del config["audio"]["format"]  # WebRTC negotiates audio format
    config["idle_timeout_s"] = 5
    config["client"] = {"data_channel": {"allowed_client_events": [], "allowed_server_events": []}}
    return {"session": config, "transport": {"type": "webrtc", "sdp": sdp}}


class OpenAIWebRTCSession(OpenAILiveSession):
    def __init__(self, ws: Any, peer: RTCPeerConnection, audio: CallerAudioTrack,
                 video: CallerVideoTrack, sender: Any, session_id: str) -> None:
        super().__init__(ws)
        self.peer = peer
        self.audio = audio
        self.video = video
        self.video_sender = sender
        self.session_id = session_id
        self.video_enabled = True
        self.video_seen = False

    async def send_audio(self, pcm: bytes) -> None:
        self.audio.feed(pcm)

    async def send_video(self, payload: str) -> None:
        if not self.video.feed(payload):
            return
        if not self.video_enabled:
            self.video_sender.replaceTrack(self.video)
            self.video_enabled = True
        self.video_seen = True

    async def stop_video(self) -> None:
        if self.video_enabled:
            self.video_sender.replaceTrack(None)
            old = self.video
            old.stop()
            self.video_enabled = False
            self.video = CallerVideoTrack()
            self.video.last_decode_at = old.last_decode_at
            self.video.started_at = old.started_at
            self.video.last_pts = old.last_pts
            # Wake a sender blocked on the old track and let it enter the
            # replaced-track wait, before a subsequent video_frame resumes.
            try:
                await asyncio.wait_for(old.stopped.wait(), VIDEO_INTERVAL + 0.5)
            except TimeoutError as exc:
                raise CameraInputError("video_stop_timeout") from exc
            await asyncio.sleep(0)

    def billed_cost(self) -> float:
        # Video duration overlaps billable seconds; the surcharge is $0.02/min.
        # Missing final usage is conservative: charge the tail as video too.
        seconds = max(float(self.usage.get("seconds", 0)), 0)
        reported = self.usage.get("video_seconds")
        video_seconds = (seconds if self.video_seen and not self.finalized else 0) if reported is None else min(max(float(reported), 0), seconds)
        if self.video_seen and not self.finalized:
            video_seconds += max(0, math.ceil(time.monotonic() - self.started_at) + 15 - seconds)
        return super().billed_cost() + video_seconds * 0.02 / 60

    async def close(self) -> None:
        try:
            await super().close()
        finally:
            self.audio.stop()
            self.video.stop()
            await self.peer.close()


async def connect_openai_webrtc(*, voice: str, system: str, language: str | None, api_key: str,
                                timeout: float) -> OpenAIWebRTCSession:
    """Create a peer under Broker control; never expose or reuse its SDP/key."""
    if voice not in VOICES:
        raise ValueError("unknown OpenAI voice")
    # The public Broker initiates ICE to the provider, without an implicit third-party STUN service.
    peer = RTCPeerConnection(RTCConfiguration(iceServers=[]))
    audio, video = CallerAudioTrack(), CallerVideoTrack()
    peer.addTrack(audio)
    sender = peer.addTrack(video)
    transceiver = next(t for t in peer.getTransceivers() if t.sender is sender)
    transceiver.setCodecPreferences([c for c in RTCRtpSender.getCapabilities("video").codecs
                                    if c.mimeType.lower() == "video/h264"])
    peer.createDataChannel("oai-events")
    # Consume the actual WebRTC output track so it cannot buffer unboundedly;
    # sideband also reflects the same audio at PCM24k for the existing relay.
    drains: set[asyncio.Task[Any]] = set()

    async def drain(track: Any) -> None:
        # Sideband audio is the source used by the Broker. Consume RTP without
        # storing the captured media or producing duplicate client audio.
        try:
            while True:
                await track.recv()
        except Exception:  # noqa: BLE001 - remote track ended
            return

    @peer.on("track")
    def on_track(track: Any) -> None:
        task = asyncio.create_task(drain(track))
        drains.add(task)
        task.add_done_callback(drains.discard)

    session: OpenAIWebRTCSession | None = None
    session_id: str | None = None
    # Unknown once POST may have left the broker; known pre-send failures and
    # explicit refusals clear it immediately, preserving the original status.
    may_bill = False
    start = time.monotonic()
    peer_changed = asyncio.Event()

    @peer.on("connectionstatechange")
    def on_connection_state_change() -> None:
        peer_changed.set()

    async def confirm_peer() -> None:
        while True:
            peer_changed.clear()
            state = peer.connectionState
            if state == "connected":
                return
            if state in ("failed", "closed"):
                raise RuntimeError("OpenAI WebRTC peer connection failed")
            await peer_changed.wait()

    async def confirm_started(opened: OpenAIWebRTCSession) -> None:
        while True:
            event = await opened._recv()
            opened._meter(event)
            if event.get("type") == "session.started":
                if (event.get("session") or {}).get("model") != MODEL.split("/", 1)[1]:
                    raise RuntimeError("OpenAI Live resolved an unexpected model")
                opened.model_served = MODEL.split("/", 1)[1]
                return
            if event.get("type") in ("error", "session.closed"):
                raise RuntimeError("OpenAI WebRTC startup not confirmed")

    recovered: OpenAILiveSession | None = None

    async def cleanup() -> None:
        nonlocal recovered
        # Stop the owned tracks and peer even if the sideband is unavailable.
        if session is not None:
            await session.close()
            return
        audio.stop()
        video.stop()
        try:
            await peer.close()
        finally:
            # Never create again. The real ID is enough to attempt finalization
            # even if cancellation interrupted the original attach.
            if session_id:
                with contextlib.suppress(Exception):
                    async with asyncio.timeout(3):
                        recovery_ws = await websockets.connect(
                            ATTACH_URL.format(session_id=quote(session_id, safe="")),
                            additional_headers={"Authorization": f"Bearer {api_key}"},
                            open_timeout=3, close_timeout=2, max_size=2**20)
                        recovered = OpenAILiveSession(recovery_ws)
                        recovered.started_at = start
                        await recovered.close()

    def final_receipt() -> OpenAILiveSession | None:
        closed = session or recovered
        return closed if closed is not None and closed.finalized else None

    def mark_cancelled(exc: asyncio.CancelledError) -> None:
        receipt = final_receipt()
        if receipt is not None:
            cost = receipt.billed_cost()
            if cost:
                exc.billed_usage = {"model": MODEL, "tokens_in": 0, "tokens_out": 0,
                                    "cost_usd": cost}  # type: ignore[attr-defined]
        elif may_bill:
            exc.may_still_bill = True  # type: ignore[attr-defined]

    try:
        async with asyncio.timeout(timeout):
            offer = await peer.createOffer()
            await peer.setLocalDescription(offer)
            assert peer.localDescription is not None
            headers = {"Authorization": f"Bearer {api_key}"}
            payload = webrtc_setup(voice=voice, system=system, language=language,
                                   sdp=peer.localDescription.sdp)
            async with httpx.AsyncClient(timeout=timeout) as client:
                may_bill = True
                try:
                    response = await client.post(CREATE_URL, headers=headers, json=payload)
                    response.raise_for_status()
                except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
                    may_bill = False
                    raise
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code in _CREATE_REFUSED:
                        may_bill = False
                    raise
                data = response.json()
                identifier = data["session"]["id"]
                if not isinstance(identifier, str) or not identifier:
                    raise ValueError("OpenAI WebRTC create returned no session ID")
                session_id = identifier
                answer = str(data["transport"]["sdp"])
            ws = await websockets.connect(ATTACH_URL.format(session_id=quote(session_id, safe="")),
                                          additional_headers=headers, open_timeout=timeout, close_timeout=2,
                                          max_size=2**20)
            session = OpenAIWebRTCSession(ws, peer, audio, video, sender, session_id)
            session.started_at = start
            await peer.setRemoteDescription(RTCSessionDescription(sdp=answer, type="answer"))
            # Both the trusted sideband and ICE/DTLS must be ready. The outer
            # startup deadline bounds the pair; cancel both readers before cleanup.
            checks = [asyncio.create_task(confirm_started(session)), asyncio.create_task(confirm_peer())]
            try:
                await asyncio.gather(*checks)
            finally:
                for check in checks:
                    check.cancel()
                await asyncio.gather(*checks, return_exceptions=True)
            if peer.connectionState != "connected":
                raise RuntimeError("OpenAI WebRTC peer connection failed")
            return session
    except (Exception, asyncio.CancelledError) as exc:
        try:
            await cleanup()
        except asyncio.CancelledError as cancelled:
            mark_cancelled(cancelled)
            raise
        except Exception:
            # A cleanup failure cannot replace the original refusal or erase
            # a conservative hold; receipt validity determines settlement.
            pass
        if isinstance(exc, asyncio.CancelledError):
            mark_cancelled(exc)
            raise
        receipt = final_receipt()
        if receipt is not None:
            raise with_billed_usage(RuntimeError("OpenAI WebRTC startup not confirmed"), {
                "model": MODEL, "tokens_in": 0, "tokens_out": 0,
                "cost_usd": receipt.billed_cost(),
            }) from exc
        if may_bill:
            failure = RuntimeError("OpenAI WebRTC create outcome or finalization uncertain")
            failure.may_still_bill = True  # type: ignore[attr-defined]
            raise failure from exc
        raise
