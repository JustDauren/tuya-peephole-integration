"""Video through the camera's media data channel, over real peer connections.

The camera here is a second real aiortc peer connection on this machine
that behaves the way go2rtc's Tuya source describes: it answers the offer,
answers "codec" and "start" on the channel named fmp4Stream, and after
"complete" sends RTP packets as binary messages.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import traceback
from types import SimpleNamespace

import pytest

from custom_components.tuya_peephole import live_session
from custom_components.tuya_peephole import webrtc_session as ws

from .real_aiortc import load_real_aiortc
from .test_rtp_video import hevc_payloads, hevc_pictures, packets

_REAL = load_real_aiortc()
if _REAL is None or _REAL.version < (1, 18):
    pytest.skip("needs real aiortc 1.18 or later", allow_module_level=True)

pytestmark = pytest.mark.asyncio

VIDEO_SSRC = 0x0BADCAFE  # what test_rtp_video puts into its packets
AUTH = "auth-token-that-must-stay-out-of-the-log"


class _Camera:
    """The camera's side of the call."""

    def __init__(self, codec: str = "hev1.1.6.L123.b0") -> None:
        aiortc = _REAL.aiortc
        self.pc = aiortc.RTCPeerConnection(aiortc.RTCConfiguration(iceServers=[]))
        self.codec = codec
        self.control: list[str] = []
        self.channel = None
        self.ready = asyncio.Event()

        @self.pc.on("datachannel")
        def on_channel(channel) -> None:
            self.channel = channel
            self.label = channel.label

            @channel.on("message")
            def on_message(message) -> None:
                kind = json.loads(message)["type"]
                self.control.append(kind)
                if kind == "codec":
                    channel.send(json.dumps({"type": "codec", "msg": self.codec}))
                elif kind == "start":
                    streams = {
                        "video": {"ssrc": VIDEO_SSRC},
                        "audio": {"ssrc": VIDEO_SSRC + 1},
                    }
                    channel.send(
                        json.dumps({"type": "recv", "msg": json.dumps(streams)})
                    )
                elif kind == "complete":
                    self.ready.set()

    async def answer(self, sdp: str) -> str:
        aiortc = _REAL.aiortc
        await self.pc.setRemoteDescription(
            aiortc.RTCSessionDescription(sdp=sdp, type="offer")
        )
        await self.pc.setLocalDescription(await self.pc.createAnswer())
        return self.pc.localDescription.sdp


class _Mqtt:
    """Carries the signaling between the session and the camera."""

    is_connected = True

    def __init__(self, camera: _Camera, answers: bool = True) -> None:
        self.camera = camera
        self.answers = answers
        self.callback = None
        self.sent: list[str] = []
        self.offer: dict = {}
        self.session_id = ""

    def message_callback_add(self, topic, callback) -> None:
        self.callback = callback

    def message_callback_remove(self, topic, callback) -> None:
        self.callback = None

    def subscribe(self, topic, qos=0) -> None:
        pass

    def unsubscribe(self, topic) -> None:
        pass

    def publish(self, topic, payload, qos=0) -> None:
        data = json.loads(payload)["data"]
        self.sent.append(data["header"]["type"])
        if data["header"]["type"] != "offer":
            return
        self.offer_size = len(payload)
        self.offer = data["msg"]
        self.session_id = data["header"]["sessionid"]
        if self.answers:
            asyncio.get_running_loop().create_task(self._answer())
        else:
            self.deliver("disconnect", {"mode": "webrtc", "close_reason": 93})

    async def _answer(self) -> None:
        sdp = await self.camera.answer(self.offer["sdp"])
        self.deliver("answer", {"mode": "webrtc", "sdp": sdp})

    def deliver(self, kind: str, msg: dict) -> None:
        if self.callback is None:
            return
        payload = json.dumps(
            {
                "protocol": 302,
                "data": {
                    "header": {"type": kind, "sessionid": self.session_id},
                    "msg": msg,
                },
            }
        ).encode()
        self.callback(None, None, SimpleNamespace(payload=payload))


@pytest.fixture
def call(mock_recording_coordinator, monkeypatch):
    """A coordinator whose signaling reaches a real peer connection."""
    aiortc = _REAL.aiortc
    monkeypatch.setattr(ws, "AIORTC_AVAILABLE", True)
    monkeypatch.setattr(ws, "RTCPeerConnection", aiortc.RTCPeerConnection)
    monkeypatch.setattr(ws, "RTCConfiguration", aiortc.RTCConfiguration)
    monkeypatch.setattr(ws, "RTCSessionDescription", aiortc.RTCSessionDescription)
    # The suite's stub of aiortc has no jitter buffer to subclass
    monkeypatch.setattr(ws, "install_hole_skipping_jitter_buffer", lambda *a: False)
    coordinator = mock_recording_coordinator
    config = coordinator.api.async_get_webrtc_config.return_value
    config["auth"] = AUTH
    config["skill"] = json.dumps(
        {"videos": [{"streamType": 2, "codecType": 4, "width": 1920, "height": 1080}]}
    )
    coordinator.wake_note = "confirmed in 0.4 s"
    units: list = []
    seen = SimpleNamespace(packets=0)

    def on_packet() -> None:
        seen.packets += 1

    coordinator.live_stream = SimpleNamespace(on_unit=units.append, on_packet=on_packet)
    camera = _Camera()
    coordinator.mqtt_client = _Mqtt(camera)
    return SimpleNamespace(
        coordinator=coordinator, camera=camera, units=units, seen=seen
    )


async def _until(predicate, seconds: float = 15) -> None:
    async with asyncio.timeout(seconds):
        while not predicate():
            await asyncio.sleep(0.01)


def _report(caplog) -> str:
    lines = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.INFO and " session: " in record.getMessage()
    ]
    assert len(lines) == 1, lines
    return lines[0]


async def test_pictures_arrive_through_the_data_channel(call, caplog):
    caplog.set_level(logging.INFO, logger="custom_components.tuya_peephole")
    camera, mqtt = call.camera, call.coordinator.mqtt_client
    session = live_session.LiveSession(call.coordinator, datachannel=True)
    session.decoding = True
    pictures = hevc_pictures()
    groups = packets(pictures, hevc_payloads)
    sent = sum(len(group) for group in groups)
    try:
        assert await session.async_start() is True
        assert mqtt.offer["datachannel_enable"] is True
        assert mqtt.offer["auth"] == AUTH
        # Audio before video, or a Tuya camera answers with a corrupt SDP
        kinds = re.findall(r"^m=(\w+)", mqtt.offer["sdp"], re.MULTILINE)
        assert kinds == ["audio", "video", "application"]
        assert "a=extmap" not in mqtt.offer["sdp"]
        audio = mqtt.offer["sdp"].split("m=")[1]
        assert "a=recvonly" in audio
        prints = re.findall(r"^a=fingerprint:(\S+)", mqtt.offer["sdp"], re.MULTILINE)
        assert prints == ["sha-256"] * 3
        assert 2000 < mqtt.offer_size < 6000

        # The three media share one transport, and it is not the one the
        # video receiver had before the answer
        router = session._receiver.transport._rtp_router
        assert router.route_rtp(SimpleNamespace(ssrc=77, payload_type=77)) is None
        assert session._unrouted == {77: 1} and session._rtp_seen == [1]
        session._unrouted.clear()
        session._rtp_seen[0] = 0

        await _until(camera.ready.is_set)
        assert camera.label == "fmp4Stream"
        assert camera.control == ["codec", "start", "complete"]
        assert session.channel_codec == "hevc"

        for group in groups:
            for data in group:
                camera.channel.send(data)
            # A packet of the audio stream is not video
            camera.channel.send(data[:8] + (VIDEO_SSRC + 1).to_bytes(4, "big") + b"x")
        await _until(lambda: len(call.units) == len(pictures))
        assert session.channel_packets == sent == call.seen.packets
        assert await session.async_video_packets() == sent
        assert call.units[0].keyframe and call.units[0].codec == "hevc"
        assert not session.ended

        frame = await session.async_next_frame(timeout=10)
        assert frame is not None and frame.width > 0 and frame.height > 0
        await _until(lambda: session.decoded >= len(pictures) - 2)

        # The camera says why it ends the call, and the session ends at once
        mqtt.deliver("disconnect", {"mode": "webrtc", "close_reason": 93})
        assert session.hung_up and session.close_reason == 93 and session.ended
    finally:
        await session.async_stop()
        await camera.pc.close()

    line = _report(caplog)
    print(line)
    assert line.startswith(
        "Live view session: wake confirmed in 0.4 s; "
        "camera declares main hevc 1920x1080; "
        f"offer {mqtt.offer_size / 1000:.1f} kB; answer in "
    )
    assert "data channel" in line.partition("answer in ")[2].partition(")")[0]
    assert "connected in " in line and "(host/host)" in line
    assert f"data channel: codec hevc, {sent} video packets" in line
    assert "0 video packets on the track" in line
    assert re.search(r"; \d+ kB in \d+ datagrams received in all, 0 of them RTP; ", line)
    assert "camera hung up (reason 93, busy)" in line
    for secret in (AUTH, str(VIDEO_SSRC), mqtt.session_id, "hev1", "ufrag"):
        assert secret not in line
    assert not re.search(r"\d+\.\d+\.\d+\.\d+", line)
    assert mqtt.sent == ["offer", "disconnect"]
    assert session._decoder is not None and session._decoder._closed


async def test_viewer_leaving_stops_the_decoder_and_the_ring_still_fills(call):
    camera = call.camera
    session = live_session.LiveSession(call.coordinator, datachannel=True)
    pictures = hevc_pictures()
    groups = packets(pictures, hevc_payloads)
    try:
        assert await session.async_start() is True
        await _until(camera.ready.is_set)
        for data in groups[0]:
            camera.channel.send(data)
        await _until(lambda: len(call.units) == 1)
        # Nobody watches: nothing is decoded, no decoder thread exists
        assert session._decoder is None and session.decoded == 0
        assert await session.async_next_frame(timeout=0.2) is None
    finally:
        await session.async_stop()
        await camera.pc.close()


async def test_a_started_session_has_every_real_receiver_guarded(call, monkeypatch):
    """When the camera goes away aiortc stops the decoder threads and closes
    the connection by itself. That must already go through the session's
    stop, which never waits for a decoder on the event loop."""
    thread = "_RTCRtpReceiver__decoder_thread"
    camera = call.camera
    camera.pc.addTrack(_REAL.mediastreams.VideoStreamTrack())
    session = live_session.LiveSession(call.coordinator, datachannel=False)
    detach = ws._detach_decoder
    detached: list = []

    def recorded(receiver):
        found = detach(receiver)
        callers = {frame.name for frame in traceback.extract_stack()}
        detached.append((found[0], "_handle_disconnect" in callers))
        return found

    monkeypatch.setattr(ws, "_detach_decoder", recorded)
    threads: set = set()
    try:
        assert await session.async_start() is True
        receivers = [t.receiver for t in session._pc.getTransceivers()]
        assert receivers
        assert all(ws._STOP_DECODER in vars(receiver) for receiver in receivers)
        await _until(lambda: getattr(session._receiver, thread) is not None)
        threads = {getattr(receiver, thread) for receiver in receivers} - {None}

        await camera.pc.close()  # the camera is gone; nothing here is closed by hand
        await _until(lambda: session._pc.connectionState == "closed")

        # Stopped where aiortc itself stops them, and through the guard
        assert {found for found, by_aiortc in detached if by_aiortc} == threads
        assert all(getattr(receiver, thread) is None for receiver in receivers)
    finally:
        await session.async_stop()
        await camera.pc.close()
    assert threads and not any(found.is_alive() for found in threads)


async def test_camera_that_hangs_up_instead_of_answering(call, caplog):
    caplog.set_level(logging.INFO, logger="custom_components.tuya_peephole")
    call.coordinator.mqtt_client.answers = False
    session = live_session.LiveSession(call.coordinator, datachannel=False)
    try:
        started = asyncio.get_running_loop().time()
        assert await session.async_start() is False
        # It does not sit out the 10 s allowed for an answer
        assert asyncio.get_running_loop().time() - started < 5
        assert session.hung_up and session.close_reason == 93
    finally:
        await session.async_stop()
        await call.camera.pc.close()
    line = _report(caplog)
    print(line)
    assert " kB; no answer; camera hung up (reason 93, busy); " in line
    assert "answer in" not in line


@pytest.mark.parametrize(
    ("reason", "kept"),
    [
        (93, 93),
        ("12", 12),
        (None, None),
        ("abc", None),
        ("\u00b2", None),  # a digit to str.isdigit, not to int()
        (True, None),
        (123456, None),
    ],
)
async def test_only_a_small_number_is_kept_as_the_hang_up_reason(call, reason, kept):
    session = ws.ServerWebRTCSession(call.coordinator)
    session._session_id = "abc123"
    msg = {"mode": "webrtc"}
    if reason is not None:
        msg["close_reason"] = reason
    payload = json.dumps(
        {
            "protocol": 302,
            "data": {"header": {"type": "disconnect", "sessionid": "abc123"}, "msg": msg},
        }
    ).encode()
    session._on_signaling_message(payload)
    assert session.hung_up is True
    assert session.close_reason == kept
    text = session._hang_up_text()
    assert text.startswith("camera hung up (")
    assert "abc" not in text and "123456" not in text


async def test_codec_text_from_the_camera_never_reaches_the_report(call):
    session = ws.ServerWebRTCSession(call.coordinator, datachannel=True)
    assert session._channel_text() == "data channel: not opened"
    session._channel_stage = "opened"
    assert session._channel_text() == "data channel: opened, the camera did not reply"
    for text, kind in (
        ("hev1.1.6.L123.b0", "hevc"),
        ("avc1.42e01f", "h264"),
        ("192.0.2.77 something else", "other"),
        (None, "other"),
    ):
        session._on_control(json.dumps({"type": "codec", "msg": text}))
        assert session.channel_codec == kind
        assert "192.0.2" not in session._channel_text()
    assert session._channel_text() == (
        "data channel: codec other, the camera did not describe its streams"
    )
    for broken in ("not json", "[]", '{"type":"recv","msg":"{}"}', '{"type":"recv"}'):
        session._on_control(broken)
    assert session._video_ssrc is None
    session._on_control(json.dumps({"type": "recv", "msg": {"video": {"ssrc": 5}}}))
    assert session._video_ssrc == 5
    session.channel_closed = True
    assert session._channel_text() == (
        "data channel: codec other, 0 video packets, closed by the camera"
    )


async def test_packets_nothing_claims_are_counted_by_payload_type():
    aiortc = _REAL.aiortc
    viewer = aiortc.RTCPeerConnection(aiortc.RTCConfiguration(iceServers=[]))
    try:
        transceiver = viewer.addTransceiver("video", direction="recvonly")
        session = ws.ServerWebRTCSession(SimpleNamespace())
        session._receiver = transceiver.receiver
        session._count_unrouted()
        router = transceiver.receiver.transport._rtp_router
        for kind in (96, 96, 111):
            assert router.route_rtp(SimpleNamespace(ssrc=1, payload_type=kind)) is None
        assert session._unrouted == {96: 2, 111: 1}
        text = await session._async_traffic_text()
        assert text.endswith("3 packets not accepted (payload type 96, 111)")
        assert "0 kB in 0 datagrams received in all, 3 of them RTP" in text
    finally:
        await viewer.close()


async def test_standby_over_the_data_channel_saves_a_clip_with_the_seconds_before(
    call, tmp_path, monkeypatch
):
    """The whole chain on real parts: stream manager, session, ring, MP4."""
    av = pytest.importorskip("av")
    from custom_components.tuya_peephole import live_stream as ls
    from custom_components.tuya_peephole.const import EVENT_RECORDING_SAVED

    coordinator, camera = call.coordinator, call.camera
    coordinator.hass.async_create_background_task = lambda coro, name: (
        asyncio.create_task(coro, name=name)
    )
    coordinator.hass.async_add_executor_job = asyncio.to_thread
    live = coordinator.live_stream = ls.LiveStream(coordinator)
    pictures = hevc_pictures()
    rounds = 6
    groups = packets(pictures * rounds, hevc_payloads)
    path = tmp_path / "door.mp4"
    try:
        live.configure(True, 15, "data_channel")
        await _until(camera.ready.is_set)

        async def stream(chosen) -> None:
            for group in chosen:
                for data in group:
                    camera.channel.send(data)
                await asyncio.sleep(0.03)

        half = len(groups) // 2
        await stream(groups[:half])
        await _until(lambda: live.video_arriving)
        assert live.video_transport is None  # told when the connection ends
        # Somebody comes to the door: the clip starts before this moment
        live.record_clip(str(path), 1, 10)
        await stream(groups[half:])
        await _until(lambda: live._recording is None)
        event, data = coordinator.hass.bus.async_fire.call_args.args
        assert event == EVENT_RECORDING_SAVED, data
        print("clip:", {k: v for k, v in data.items() if k != "path"})
        assert data["cold"] is False
        assert data["lookback"] > 0.5
        with av.open(str(path)) as clip:
            video = clip.streams.video[0]
            assert video.codec_context.name == "hevc"
            assert video.codec_context.codec_tag == "hvc1"
            frames = list(clip.decode(video=0))
        assert frames[0].key_frame
        assert all(not frame.is_corrupt for frame in frames)
        # History from before the call and pictures from after it
        assert half < len(frames) <= len(groups)
    finally:
        await live.async_shutdown()
        await camera.pc.close()
    assert live.video_transport == "data_channel"
    assert live.last_result == "video"


async def test_decoder_thread_ends_even_if_the_viewer_leaves_after_the_stop():
    from custom_components.tuya_peephole.preroll import AccessUnitParser

    frames: list = []
    decoder = live_session._PictureDecoder(frames.append)
    unit = AccessUnitParser().feed(hevc_pictures()[0], 0.0)[0]
    decoder.feed(unit)
    thread = decoder._thread
    assert thread is not None and thread.is_alive()
    decoder.close()
    decoder.reset()  # the last viewer leaving must not take the stop word away
    decoder.feed(unit)  # and nothing is accepted any more
    await asyncio.to_thread(thread.join, 10)
    assert not thread.is_alive()
    assert decoder._units.empty()
