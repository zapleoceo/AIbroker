"""Broker-owned GPT-Live WebRTC peer for caller audio and camera frames.

No upstream SDP or API credential is handed to the caller. A lost Broker worker
cannot leave an independently connected browser continuing to consume media.
The existing authenticated project WebSocket owns the peer and its cost hold.
"""
from __future__ import annotations

import asyncio
import base64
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
        self.last_accepted_at = 0.0
        self.last_pts = -1

    def feed(self, payload: str) -> None:
        if self.readyState != "live":
            raise ValueError("camera track has stopped")
        if len(payload) > (MAX_JPEG_BYTES * 4 // 3 + 8):
            raise ValueError("video frame exceeds JPEG size cap")
        raw = base64.b64decode(payload, validate=True)
        if not raw or len(raw) > MAX_JPEG_BYTES:
            raise ValueError("video frame exceeds JPEG size cap")
        now = time.monotonic()
        if now - self.last_accepted_at < VIDEO_INTERVAL:
            return  # do not decode an unbounded frame rate from the project
        # Decode/validate here, not in aiortc sender: a malformed JPEG surfaces
        # a caller error and closes the paid session instead of killing RTP silently.
        with Image.open(io.BytesIO(raw), formats=("JPEG",)) as image:
            if not 0 < image.width * image.height <= MAX_VIDEO_PIXELS:
                raise ValueError("video frame exceeds pixel cap")
            frame = VideoFrame.from_image(image.convert("RGB"))
        self.last_accepted_at = now
        if self.latest.full():
            self.latest.get_nowait()
        self.latest.put_nowait(frame)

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
        if not self.video_enabled:
            self.video = CallerVideoTrack()
            self.video_sender.replaceTrack(self.video)
            self.video_enabled = True
        self.video.feed(payload)
        self.video_seen = True

    async def stop_video(self) -> None:
        if self.video_enabled:
            self.video_sender.replaceTrack(None)
            self.video.stop()
            self.video_enabled = False
            # Wake a sender blocked on the old track and let it enter the
            # replaced-track wait, before a subsequent video_frame resumes.
            await asyncio.wait_for(self.video.stopped.wait(), VIDEO_INTERVAL + 0.5)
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
    sent = False
    start = time.monotonic()
    try:
        async with asyncio.timeout(timeout):
            offer = await peer.createOffer()
            await peer.setLocalDescription(offer)
            assert peer.localDescription is not None
            headers = {"Authorization": f"Bearer {api_key}"}
            async with httpx.AsyncClient(timeout=timeout) as client:
                sent = True
                response = await client.post(CREATE_URL, headers=headers, json=webrtc_setup(
                    voice=voice, system=system, language=language, sdp=peer.localDescription.sdp))
                response.raise_for_status()
                data = response.json()
            session_id = str(data["session"]["id"])
            answer = str(data["transport"]["sdp"])
            ws = await websockets.connect(ATTACH_URL.format(session_id=quote(session_id, safe="")),
                                          additional_headers=headers, open_timeout=timeout, close_timeout=2,
                                          max_size=2**20)
            session = OpenAIWebRTCSession(ws, peer, audio, video, sender, session_id)
            session.started_at = start
            await peer.setRemoteDescription(RTCSessionDescription(sdp=answer, type="answer"))
            while True:
                event = await session._recv()
                session._meter(event)
                if event.get("type") == "session.started":
                    if (event.get("session") or {}).get("model") != MODEL.split("/", 1)[1]:
                        raise RuntimeError("OpenAI Live resolved an unexpected model")
                    session.model_served = MODEL.split("/", 1)[1]
                    return session
                if event.get("type") in ("error", "session.closed"):
                    raise RuntimeError("OpenAI WebRTC startup not confirmed")
    except asyncio.CancelledError as exc:
        if sent:
            exc.may_still_bill = True  # type: ignore[attr-defined]
        if session:
            await session.close()
        else:
            await peer.close()
        raise
    except Exception as exc:
        if session:
            await session.close()
            cost = session.billed_cost()
        else:
            await peer.close()
            # The offer never reached the caller and the Broker peer is closed.
            # If creation returned an ID, try the SAME session's sideband solely
            # to close it, never submit another paid create request.
            if session_id:
                try:
                    async with asyncio.timeout(3):
                        recovery_ws = await websockets.connect(
                            ATTACH_URL.format(session_id=quote(session_id, safe="")),
                            additional_headers={"Authorization": f"Bearer {api_key}"},
                            open_timeout=3, close_timeout=2, max_size=2**20)
                    recovered = OpenAILiveSession(recovery_ws)
                    recovered.started_at = start
                    await recovered.close()
                    if recovered.finalized:
                        raise with_billed_usage(RuntimeError("OpenAI WebRTC startup not confirmed"), {
                            "model": MODEL, "tokens_in": 0, "tokens_out": 0,
                            "cost_usd": recovered.billed_cost(),
                        }) from exc
                except Exception as recovery_error:
                    if getattr(recovery_error, "billed_usage", None) is not None:
                        raise
            if sent:
                failure = RuntimeError("OpenAI WebRTC create outcome or finalization uncertain")
                failure.may_still_bill = True  # type: ignore[attr-defined]
                raise failure from exc
            raise
        if sent:
            raise with_billed_usage(RuntimeError("OpenAI WebRTC startup not confirmed"), {
                "model": MODEL, "tokens_in": 0, "tokens_out": 0, "cost_usd": cost,
            }) from exc
        raise
