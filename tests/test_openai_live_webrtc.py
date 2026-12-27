"""Local media and SDP contract checks; no paid provider call."""
from __future__ import annotations

import base64
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image

from aibroker.providers import openai_live as live
from aibroker.providers import openai_live_webrtc as rtc
from aibroker.providers.catalog import input_modalities, output_modalities
from aibroker.providers.registry import model_spec
from aibroker.routes.live import LiveStart
from tests.test_openai_live import FakeSocket


def test_webrtc_setup_uses_server_owned_audio_video_session():
    payload = rtc.webrtc_setup(voice="marin", system="", language=None, sdp="synthetic SDP")
    assert payload["transport"] == {"type": "webrtc", "sdp": "synthetic SDP"}
    assert payload["session"]["model"] == "gpt-live-1.2"
    assert "format" not in payload["session"]["audio"]
    assert payload["session"]["store"] is False
    assert payload["session"]["client"]["data_channel"]["allowed_client_events"] == []
    assert live.reserve_cost(60, 15, video=True) > live.reserve_cost(60, 15)
    spec = model_spec(live.MODEL)
    assert spec and input_modalities(spec) == ["audio", "video"] and output_modalities(spec) == ["audio"]
    assert LiveStart(type="start", model=live.MODEL, video=True).video
    with pytest.raises(ValueError, match="video input requires"):
        LiveStart(type="start", video=True)


async def test_broker_owned_pcm_and_jpeg_tracks_are_bounded():
    track = rtc.CallerAudioTrack()
    data = bytes(range(256)) * 2 + bytes(448)
    assert len(data) == rtc.AUDIO_BYTES
    track.feed(data)
    frame = await track.recv()
    assert frame.sample_rate == 24000 and frame.samples == 480
    assert bytes(frame.planes[0])[:rtc.AUDIO_BYTES] == data
    silent = await track.recv()
    assert not any(bytes(silent.planes[0]))
    track.feed(bytes(96000))
    assert len(track.pending) <= 48000
    track.stop()
    cam = rtc.CallerVideoTrack()
    image = io.BytesIO()
    Image.new("RGB", (320, 240), "red").save(image, format="JPEG")
    encoded = base64.b64encode(image.getvalue()).decode("ascii")
    cam.feed(encoded)
    cam.feed(encoded)
    assert cam.latest.qsize() == 1
    video = await cam.recv()
    assert (video.width, video.height) == (320, 240)
    with pytest.raises(ValueError):
        cam.feed("A" * (rtc.MAX_JPEG_BYTES * 2))
    cam.stop()


async def test_video_billing_adds_only_video_surcharge_and_closes_owned_peer():
    sock = FakeSocket([{"type": "session.closed", "usage": {"seconds": 60, "paused_seconds": 10,
                                                           "video_seconds": 30}}])
    peer = SimpleNamespace(close=AsyncMock())
    sender = SimpleNamespace(replaceTrack=Mock())
    session = rtc.OpenAIWebRTCSession(sock, peer, rtc.CallerAudioTrack(), rtc.CallerVideoTrack(), sender, "live_test")
    await session.stop_video()
    sender.replaceTrack.assert_called_once_with(None)
    await session.close()
    peer.close.assert_awaited_once()
    assert sock.closed and session.finalized
    assert session.billed_cost() == pytest.approx((50*0.05 + 10*0.02 + 30*0.02)/60)


async def test_offer_and_sideband_never_expose_credentials_or_sdp_to_caller(monkeypatch):
    sock = FakeSocket([{"type": "session.started", "session": {"model": "gpt-live-1.2"}},
                       {"type": "session.closed", "usage": {"seconds": 15, "video_seconds": 0}}])
    sender = Mock()
    peer = Mock()
    peer.addTrack.side_effect = [Mock(), sender]
    peer.getTransceivers.return_value = [SimpleNamespace(sender=sender, setCodecPreferences=Mock())]
    peer.createOffer = AsyncMock(return_value="offer")
    peer.setLocalDescription = AsyncMock()
    peer.localDescription = SimpleNamespace(sdp="v=0\r\nm=audio 9 RTP/SAVPF 111\r\nm=video 9 RTP/SAVPF 96")
    peer.setRemoteDescription = AsyncMock()
    peer.close = AsyncMock()
    peer.on.side_effect = lambda _event: lambda callback: callback
    monkeypatch.setattr(rtc, "RTCPeerConnection", lambda _config: peer)
    response = Mock()
    response.json.return_value = {"session": {"id": "live_test"}, "transport": {"sdp": "answer"}}
    client = AsyncMock()
    client.post.return_value = response
    context = AsyncMock()
    context.__aenter__.return_value = client
    monkeypatch.setattr(rtc.httpx, "AsyncClient", lambda **_kw: context)
    connect = AsyncMock(return_value=sock)
    monkeypatch.setattr(rtc.websockets, "connect", connect)
    session = await rtc.connect_openai_webrtc(voice="marin", system="", language=None,
                                             api_key="synthetic-test-token", timeout=1)
    assert client.post.call_args.args == (rtc.CREATE_URL,)
    assert client.post.call_args.kwargs["json"]["transport"]["type"] == "webrtc"
    assert connect.call_args.args == (rtc.ATTACH_URL.format(session_id="live_test"),)
    assert session.model_served == "gpt-live-1.2"
    assert not sock.sent  # HTTP creation starts session; don't send session.start again
    await session.close()
    assert sock.sent == [{"type": "session.close"}]
    peer.close.assert_awaited_once()


async def test_video_stop_unblocks_pending_track_and_can_resume():
    import asyncio

    from aiortc.mediastreams import MediaStreamError

    sock = FakeSocket()
    peer = SimpleNamespace(close=AsyncMock())
    sender = SimpleNamespace(replaceTrack=Mock())
    session = rtc.OpenAIWebRTCSession(sock, peer, rtc.CallerAudioTrack(), rtc.CallerVideoTrack(), sender, "live_test")
    old = session.video
    waiting = asyncio.create_task(old.recv())
    await asyncio.sleep(0)
    await session.stop_video()
    with pytest.raises(MediaStreamError):
        await waiting
    image = io.BytesIO()
    Image.new("RGB", (160, 120), "green").save(image, format="JPEG")
    await session.send_video(base64.b64encode(image.getvalue()).decode())
    assert session.video is not old
    assert sender.replaceTrack.call_count == 2
    assert (await session.video.recv()).width == 160
    session.video.stop()


async def test_actual_local_peer_negotiates_h264_and_opus():
    """Real aiortc media path, loopback only; CI must not silently skip it."""
    import asyncio
    import os

    from aiortc import RTCConfiguration, RTCPeerConnection, RTCRtpSender

    conf = RTCConfiguration(iceServers=[])
    a, b = RTCPeerConnection(conf), RTCPeerConnection(conf)
    audio, video = rtc.CallerAudioTrack(), rtc.CallerVideoTrack()
    a.addTrack(audio)
    sender = a.addTrack(video)
    transceiver = next(t for t in a.getTransceivers() if t.sender is sender)
    transceiver.setCodecPreferences([c for c in RTCRtpSender.getCapabilities("video").codecs
                                    if c.mimeType.lower() == "video/h264"])
    frames = {}
    ready = asyncio.Event()
    tasks = []

    @b.on("track")
    def track(t):
        async def recv():
            f = await t.recv()
            frames[t.kind] = (getattr(f, "sample_rate", None), getattr(f, "width", None), getattr(f, "height", None))
            if len(frames) == 2:
                ready.set()
        tasks.append(asyncio.create_task(recv()))

    try:
        try:
            await a.setLocalDescription(await a.createOffer())
            await b.setRemoteDescription(a.localDescription)
            await b.setLocalDescription(await b.createAnswer())
            await a.setRemoteDescription(b.localDescription)
        except PermissionError:
            if os.environ.get("CI"):
                raise
            pytest.skip("local sandbox prohibits ICE network interface enumeration")
        img = io.BytesIO()
        Image.new("RGB", (320, 240), "red").save(img, "JPEG")
        jpeg = base64.b64encode(img.getvalue()).decode()
        for _ in range(40):
            video.feed(jpeg)
            audio.feed(b"\0\0" * 480)
            if ready.is_set():
                break
            await asyncio.sleep(0.15)
        await asyncio.wait_for(ready.wait(), timeout=5)
        assert frames["audio"][0] == 48000  # Opus decoded RTP clock
        assert frames["video"][1:] == (320, 240)
    finally:
        await a.close()
        await b.close()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_invalid_jpeg_is_refused_before_sender_receives_frame():
    from PIL import UnidentifiedImageError

    video = rtc.CallerVideoTrack()
    with pytest.raises(UnidentifiedImageError):
        video.feed(base64.b64encode(b"not a JPEG").decode())
    assert video.latest.empty()
    video.stop()


async def test_fractional_usage_receipt_does_not_silently_fall_back():
    sock = FakeSocket([{"type": "session.closed", "usage": {"seconds": 30.5, "paused_seconds": 10.5}}])
    session = live.OpenAILiveSession(sock)
    await session.close()
    assert session.finalized
    assert session.billed_cost() == pytest.approx((20 * 0.05 + 10.5 * 0.02)/60)


async def test_attach_failure_only_reattaches_same_session_to_close(monkeypatch):
    from aibroker.providers.provider_errors import billed_usage_of

    peer = Mock()
    sender = Mock()
    peer.addTrack.side_effect = [Mock(), sender]
    peer.getTransceivers.return_value = [SimpleNamespace(sender=sender, setCodecPreferences=Mock())]
    peer.createOffer = AsyncMock(return_value="offer")
    peer.setLocalDescription = AsyncMock()
    peer.localDescription = SimpleNamespace(sdp="offer")
    peer.close = AsyncMock()
    peer.on.side_effect = lambda _event: lambda callback: callback
    monkeypatch.setattr(rtc, "RTCPeerConnection", lambda _config: peer)
    response = Mock()
    response.json.return_value = {"session": {"id": "live_test"}, "transport": {"sdp": "answer"}}
    client = AsyncMock()
    client.post.return_value = response
    context = AsyncMock()
    context.__aenter__.return_value = client
    monkeypatch.setattr(rtc.httpx, "AsyncClient", lambda **_kw: context)
    closed = FakeSocket([{"type": "session.closed", "usage": {"seconds": 15}}])
    connect = AsyncMock(side_effect=[OSError("attach unavailable"), closed])
    monkeypatch.setattr(rtc.websockets, "connect", connect)
    with pytest.raises(RuntimeError) as error:
        await rtc.connect_openai_webrtc(voice="marin", system="", language=None,
                                        api_key="synthetic-test-token", timeout=1)
    assert client.post.await_count == 1
    assert connect.await_count == 2
    assert connect.call_args_list[0].args == connect.call_args_list[1].args
    assert closed.sent == [{"type": "session.close"}]
    assert billed_usage_of(error.value)["cost_usd"] == pytest.approx(0.0125)
    peer.close.assert_awaited_once()
