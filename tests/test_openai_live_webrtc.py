"""Local media and SDP contract checks; no paid provider call."""
from __future__ import annotations

import asyncio
import base64
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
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
    peer.connectionState = "connected"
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


async def test_actual_local_peer_negotiates_h264_and_opus_and_resumes_camera():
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
    tracks = {}
    ready = asyncio.Event()
    tasks = []

    @b.on("track")
    def track(t):
        tracks[t.kind] = t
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
        session = rtc.OpenAIWebRTCSession(FakeSocket(), a, audio, video, sender, "live_test")
        await session.stop_video()
        img = io.BytesIO()
        Image.new("RGB", (160, 120), "blue").save(img, "JPEG")
        resumed = base64.b64encode(img.getvalue()).decode()

        async def feed_resumed():
            for _ in range(20):
                await session.send_video(resumed)
                await asyncio.sleep(0.25)

        tasks.append(asyncio.create_task(feed_resumed()))
        async with asyncio.timeout(5):
            while True:
                frame = await tracks["video"].recv()
                if (frame.width, frame.height) == (160, 120):
                    break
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


@pytest.fixture
def startup(monkeypatch):
    peer = Mock()
    sender = Mock()
    peer.addTrack.side_effect = [Mock(), sender]
    peer.getTransceivers.return_value = [SimpleNamespace(sender=sender, setCodecPreferences=Mock())]
    peer.createOffer = AsyncMock(return_value="offer")
    peer.setLocalDescription = AsyncMock()
    peer.localDescription = SimpleNamespace(sdp="offer")
    peer.setRemoteDescription = AsyncMock()
    peer.close = AsyncMock()
    peer.connectionState = "connected"
    callbacks = {}
    def on(event):
        def register(callback):
            callbacks[event] = callback
            return callback
        return register
    peer.on.side_effect = on
    monkeypatch.setattr(rtc, "RTCPeerConnection", lambda _config: peer)
    response = Mock()
    response.json.return_value = {"session": {"id": "live_test"}, "transport": {"sdp": "answer"}}
    client = AsyncMock()
    client.post.return_value = response
    context = AsyncMock()
    context.__aenter__.return_value = client
    monkeypatch.setattr(rtc.httpx, "AsyncClient", lambda **_kw: context)
    socket = FakeSocket([{"type": "session.started", "session": {"model": "gpt-live-1.2"}},
                         {"type": "session.closed", "usage": {"seconds": 15}}])
    connect = AsyncMock(return_value=socket)
    monkeypatch.setattr(rtc.websockets, "connect", connect)
    return SimpleNamespace(peer=peer, callbacks=callbacks, response=response, client=client,
                           socket=socket, connect=connect)


async def start_rtc(timeout=0.1):
    return await rtc.connect_openai_webrtc(voice="marin", system="", language=None,
                                           api_key="synthetic-test-token", timeout=timeout)


@pytest.mark.parametrize("status", [400, 401, 429, 408, 500])
async def test_create_http_status_preserves_refusal_or_unknown(startup, status):
    request = httpx.Request("POST", rtc.CREATE_URL)
    startup.client.post.return_value = httpx.Response(status, request=request)
    if status in (400, 401, 429):
        from aibroker.providers.provider_errors import classify_provider_error
        with pytest.raises(httpx.HTTPStatusError) as error:
            await start_rtc()
        assert not getattr(error.value, "may_still_bill", False)
        assert classify_provider_error(error.value) == {400: "error", 401: "auth", 429: "rate_limit"}[status]
    else:
        with pytest.raises(RuntimeError) as error:
            await start_rtc()
        assert error.value.may_still_bill
    startup.client.post.assert_awaited_once()
    startup.connect.assert_not_awaited()
    startup.peer.close.assert_awaited_once()


@pytest.mark.parametrize("exc_type,unknown", [
    (httpx.ConnectError, False), (httpx.ConnectTimeout, False), (httpx.PoolTimeout, False),
    (httpx.ReadTimeout, True), (httpx.WriteTimeout, True), (httpx.ReadError, True),
])
async def test_create_network_failure_distinguishes_before_send(startup, exc_type, unknown):
    startup.client.post.side_effect = exc_type("synthetic")
    with pytest.raises(RuntimeError if unknown else exc_type) as error:
        await start_rtc()
    assert getattr(error.value, "may_still_bill", False) == unknown
    startup.client.post.assert_awaited_once()
    startup.connect.assert_not_awaited()
    startup.peer.close.assert_awaited_once()


async def test_cancel_before_create_releases_hold(startup):
    startup.peer.createOffer.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError) as error:
        await start_rtc()
    assert not getattr(error.value, "may_still_bill", False)
    startup.client.post.assert_not_awaited()
    startup.peer.close.assert_awaited_once()


async def test_cancel_during_create_retains_hold(startup):
    startup.client.post.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError) as error:
        await start_rtc()
    assert error.value.may_still_bill
    startup.client.post.assert_awaited_once()
    startup.connect.assert_not_awaited()
    startup.peer.close.assert_awaited_once()


@pytest.mark.parametrize("final_seconds", [0, 15])
async def test_cancel_after_id_recovers_same_session_and_final_receipt(startup, final_seconds):
    from aibroker.providers.provider_errors import billed_usage_of
    closed = FakeSocket([{"type": "session.closed", "usage": {"seconds": final_seconds}}])
    startup.connect.side_effect = [asyncio.CancelledError, closed]
    with pytest.raises(asyncio.CancelledError) as error:
        await start_rtc()
    assert not getattr(error.value, "may_still_bill", False)
    receipt = billed_usage_of(error.value)
    assert (receipt["cost_usd"] if receipt else 0) == pytest.approx(final_seconds * 0.05 / 60)
    startup.client.post.assert_awaited_once()
    assert startup.connect.await_count == 2
    assert startup.connect.call_args_list[0].args == startup.connect.call_args_list[1].args
    assert closed.sent == [{"type": "session.close"}]
    startup.peer.close.assert_awaited_once()


async def test_cancel_during_error_cleanup_retains_hold(startup):
    startup.connect.side_effect = [OSError("attach failed"), asyncio.CancelledError()]
    with pytest.raises(asyncio.CancelledError) as error:
        await start_rtc()
    assert error.value.may_still_bill
    startup.client.post.assert_awaited_once()
    assert startup.connect.await_count == 2
    startup.peer.close.assert_awaited_once()


async def test_cancel_after_id_without_receipt_keeps_hold(startup):
    startup.connect.side_effect = [asyncio.CancelledError, OSError("attach unavailable")]
    with pytest.raises(asyncio.CancelledError) as error:
        await start_rtc()
    assert error.value.may_still_bill
    startup.client.post.assert_awaited_once()
    startup.peer.close.assert_awaited_once()


async def test_started_waits_for_real_peer_connection(startup):
    startup.peer.connectionState = "connecting"
    task = asyncio.create_task(start_rtc(timeout=1))
    for _ in range(100):
        await asyncio.sleep(0)
        if len(startup.socket.incoming) == 1:
            break
    assert len(startup.socket.incoming) == 1 and not task.done()
    startup.peer.connectionState = "connected"
    startup.callbacks["connectionstatechange"]()
    session = await task
    assert session.model_served == "gpt-live-1.2"
    await session.close()
    startup.client.post.assert_awaited_once()


@pytest.mark.parametrize("state", ["failed", "closed", "connecting"])
async def test_failed_or_timed_out_peer_cannot_return_ready(startup, state):
    from aibroker.providers.provider_errors import billed_usage_of
    startup.peer.connectionState = state
    with pytest.raises(RuntimeError) as error:
        await start_rtc(timeout=0.02)
    assert billed_usage_of(error.value)["cost_usd"] == pytest.approx(0.0125)
    startup.client.post.assert_awaited_once()
    startup.connect.assert_awaited_once()
    assert startup.socket.sent == [{"type": "session.close"}]
    startup.peer.close.assert_awaited_once()


@pytest.mark.parametrize("peer_state", ["connected", "failed"])
async def test_live_video_entry_point_only_emits_ready_for_connected_peer(startup, monkeypatch, peer_state):
    from aibroker.services import live_service as svc
    from tests.test_live import PROJECT, FakeCaller, _paid_key, _req, _wire

    startup.peer.connectionState = peer_state
    monkeypatch.setattr(svc, "audit", AsyncMock())
    key = _paid_key()
    key.provider = "openai"
    calls = _wire(monkeypatch, picks=[key, _paid_key(2)], opener=AsyncMock())
    caller = FakeCaller(hang=True)
    req = _req(model=live.MODEL, voice="marin", video=True, max_seconds=1)
    if peer_state == "connected":
        result = await svc.run_live(project=PROJECT, req=req, client=caller)
        assert result and result.usage_finalized is True
        assert caller.events[0]["type"] == "ready"
        assert caller.events[0]["input_rate_hz"] == 24000
        assert caller.events[0]["output_rate_hz"] == 24000
        assert caller.events[0]["video_input"] == "jpeg"
    else:
        with pytest.raises(svc.LiveFailed):
            await svc.run_live(project=PROJECT, req=req, client=caller)
        assert caller.events == []
    assert len(calls["pick"]) == 1
    startup.client.post.assert_awaited_once()
    startup.connect.assert_awaited_once()


async def test_live_video_reports_media_cause_even_without_final_usage(monkeypatch):
    from aibroker.services import live_service as svc
    from tests.test_live import PROJECT, E, FakeCaller, FakeSession, _paid_key, _req, _wire

    got_picture = asyncio.Event()

    class Session(FakeSession):
        finalized = False
        model_served = "gpt-live-1.2"

        async def events(self):
            yield E("audio", audio=b"out!")
            await got_picture.wait()
            raise RuntimeError("private provider body")

        async def send_video(self, encoded):
            assert encoded == "synthetic_jpeg"
            got_picture.set()

        def billed_cost(self):
            return 0.02

    session = Session()
    key = _paid_key()
    key.provider = "openai"
    _wire(monkeypatch, picks=[key], opener=AsyncMock())
    monkeypatch.setattr(rtc, "connect_openai_webrtc", AsyncMock(return_value=session))
    audit = AsyncMock()
    monkeypatch.setattr(svc, "audit", audit)
    caller = FakeCaller([b"pcm!", {"type": "video_frame", "jpeg": "synthetic_jpeg"}], hang=True)
    outcome = await svc.run_live(project=PROJECT, req=_req(model=live.MODEL, voice="marin", video=True),
                                 client=caller)
    assert outcome and outcome.end_reason == "upstream_finalization_unconfirmed"
    assert outcome.usage_finalized is False and outcome.cost_usd == pytest.approx(0.02)
    assert caller.audio == [b"out!"] and session.audio == [b"pcm!"]
    assert outcome.media == {"end_reason": "upstream_error", "audio_bytes_in": 4,
                             "audio_bytes_out": 4, "video_frames_in": 1}
    audit.assert_awaited_once_with(actor="project:sim", action="live_video_ended", target="usage:91",
                                   metadata={**outcome.media, "usage_finalized": False})
