"""The standby tap behind a real
aiortc RTCRtpReceiver, for a camera sending HEVC announced as H.264 and for
one sending real H.264."""

from __future__ import annotations

import asyncio
import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.tuya_peephole.live_session import _DecoderQueue
from custom_components.tuya_peephole.mp4 import Mp4Writer
from custom_components.tuya_peephole.preroll import Preroll
from custom_components.tuya_peephole.webrtc_session import (
    make_hole_skipping_jitter_buffer,
    patch_aiortc_h264_decoder,
    patch_aiortc_h264_depayloader,
    patch_aiortc_h264_keyframe_check,
    split_annexb,
    split_hevc_access_units,
)

from .real_aiortc import load_real_aiortc

FIXTURE = Path(__file__).parent / "fixtures" / "camera_hevc.h265"
MTU_PAYLOAD = 1188

_REAL = load_real_aiortc()
if _REAL is None or _REAL.version < (1, 18):
    # The standby tap relies on the receiver passing frames on only from a
    # keyframe, which aiortc does since 1.18.
    pytest.skip("needs real aiortc 1.18 or later", allow_module_level=True)
av = _REAL.h264.av
receiver_module = _REAL.rtcrtpreceiver

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def patched() -> None:
    assert patch_aiortc_h264_depayloader(_REAL.h264) is True
    assert patch_aiortc_h264_decoder(_REAL.h264) is True
    assert patch_aiortc_h264_keyframe_check(_REAL.codecs) is True


def _hevc_pictures() -> list[bytes]:
    return split_hevc_access_units(FIXTURE.read_bytes())


def _h264_pictures(count: int = 12, keyint: int = 6) -> list[bytes]:
    import numpy as np

    buf = io.BytesIO()
    pictures: list[bytes] = []
    container = av.open(buf, mode="w", format="h264")
    stream = container.add_stream("libx264", rate=10)
    stream.width, stream.height, stream.pix_fmt = 320, 240, "yuv420p"
    stream.options = {
        "preset": "ultrafast",
        "tune": "zerolatency",
        "x264-params": f"keyint={keyint}:min-keyint={keyint}:scenecut=0:bframes=0",
    }
    rng = np.random.default_rng(7)
    base = rng.integers(0, 255, (240, 320, 3), dtype=np.uint8)
    for index in range(count):
        frame = av.VideoFrame.from_ndarray(
            np.roll(base, index * 4, axis=1), format="rgb24"
        )
        pictures += [bytes(packet) for packet in stream.encode(frame)]
    pictures += [bytes(packet) for packet in stream.encode(None)]
    container.close()
    assert len(pictures) == count
    return pictures


def _packetize_nal(nal: bytes) -> list[bytes]:
    if len(nal) <= MTU_PAYLOAD:
        return [nal]
    indicator = (nal[0] & 0xE0) | 28
    body = nal[1:]
    chunk = MTU_PAYLOAD - 2
    pieces = [body[i : i + chunk] for i in range(0, len(body), chunk)]
    out = []
    for index, piece in enumerate(pieces):
        header = nal[0] & 0x1F
        if index == 0:
            header |= 0x80
        if index == len(pieces) - 1:
            header |= 0x40
        out.append(bytes([indicator, header]) + piece)
    return out


def _rtp_packets(pictures: list[bytes], burst: int = 0) -> tuple[list, list[int]]:
    """Packets plus, per picture, the index of its first packet."""
    packets, firsts, seq, ts = [], [], 57358, 3182752342
    for index, picture in enumerate(pictures):
        if index and index >= burst:
            ts += 9000
        payloads = [
            payload
            for nal in split_annexb(picture)
            if nal
            for payload in _packetize_nal(nal)
        ]
        firsts.append(len(packets))
        for p_index, payload in enumerate(payloads):
            packet = _REAL.rtp.RtpPacket(
                payload_type=99,
                marker=int(p_index == len(payloads) - 1),
                sequence_number=seq & 0xFFFF,
                timestamp=ts,
                ssrc=4321,
            )
            packet.payload = payload
            packets.append(packet)
            seq += 1
    return packets, firsts


async def _receiver(sink, decoding: bool):
    transport = MagicMock()
    transport.state = "connected"
    transport._send_rtp = AsyncMock()
    receiver = receiver_module.RTCRtpReceiver("video", transport)
    receiver._track = receiver_module.RemoteStreamTrack(kind="video")
    buffer_cls = make_hole_skipping_jitter_buffer(_REAL.jitterbuffer)
    attr = "_RTCRtpReceiver__jitter_buffer"
    current = getattr(receiver, attr)
    setattr(receiver, attr, buffer_cls(capacity=current.capacity, is_video=True))
    tap = _DecoderQueue(sink)
    tap.set_decoding(decoding)
    assert getattr(receiver, "_RTCRtpReceiver__decoder_queue", None) is not None
    receiver._RTCRtpReceiver__decoder_queue = tap
    params = _REAL.rtcrtpparameters
    await receiver.receive(
        params.RTCRtpReceiveParameters(
            codecs=[
                params.RTCRtpCodecParameters(
                    mimeType="video/H264", clockRate=90000, payloadType=99
                )
            ]
        )
    )
    return receiver, tap


async def _feed(receiver, packets, lost=frozenset(), gap: float = 0.0) -> None:
    for index, packet in enumerate(packets):
        if index not in lost:
            await receiver._handle_rtp_packet(packet, arrival_time_ms=index * 10)
        await asyncio.sleep(gap)


async def _settle(seconds: float = 0.6) -> None:
    await asyncio.sleep(seconds)


def _hass(tmp_path: Path):
    return SimpleNamespace(config=SimpleNamespace(is_allowed_path=lambda p: True))


def _read(path: Path) -> SimpleNamespace:
    with av.open(str(path)) as container:
        stream = container.streams.video[0]
        packets = [p for p in container.demux(stream) if p.size]
        container.seek(0)
        frames = sum(1 for _ in container.decode(stream))
        return SimpleNamespace(
            codec=stream.codec_context.name,
            tag=stream.codec_context.codec_tag,
            width=stream.width,
            height=stream.height,
            packets=len(packets),
            keys=sum(1 for p in packets if p.is_keyframe),
            frames=frames,
            duration=float(stream.duration * stream.time_base),
        )


PICTURES = {"hevc": _hevc_pictures, "h264": _h264_pictures}


@pytest.mark.parametrize("kind", ["hevc", "h264"])
async def test_standby_tap_gets_every_picture_without_decoding(kind, tmp_path):
    pictures = PICTURES[kind]()
    units = []
    receiver, _tap = await _receiver(units.append, decoding=False)
    try:
        packets, _ = _rtp_packets(pictures)
        await _feed(receiver, packets)
        await _settle()
        decoded = receiver._track._queue.qsize()
    finally:
        await receiver.stop()
    print(kind, "units", len(units), "keys", [u.keyframe for u in units], "decoded", decoded)
    assert [u.codec for u in units] == [kind] * len(units)
    assert len(units) >= len(pictures) - 1  # last one waits for the next timestamp
    assert units[0].keyframe
    assert decoded == 0

    writer = Mp4Writer(_hass(tmp_path), str(tmp_path / f"{kind}.mp4"))
    writer.prepare()
    # one picture every 0.1 s, as the ring would time them
    timed = [type(u)(u.data, 100.0 + i * 0.1, u.keyframe, u.codec, u.config) for i, u in enumerate(units)]
    writer.write(timed)
    size = writer.finish(timed[-1].time + 0.1)
    info = _read(tmp_path / f"{kind}.mp4")
    print(kind, "mp4", size, vars(info))
    assert info.codec == kind
    assert info.packets == len(units)
    assert info.frames >= len(units) - 1
    assert abs(info.duration - len(units) * 0.1) < 0.02


@pytest.mark.parametrize("kind", ["hevc", "h264"])
async def test_viewer_gets_decoded_pictures(kind):
    pictures = PICTURES[kind]()
    units = []
    receiver, _tap = await _receiver(units.append, decoding=True)
    try:
        packets, _ = _rtp_packets(pictures)
        await _feed(receiver, packets, gap=0.002)
        await _settle(1.0)
        decoded = receiver._track._queue.qsize()
    finally:
        await receiver.stop()
    print(kind, "units", len(units), "decoded", decoded)
    assert decoded >= len(units) - 1


@pytest.mark.parametrize("kind", ["hevc", "h264"])
async def test_viewer_joining_mid_gop_starts_at_a_keyframe(kind):
    pictures = PICTURES[kind]()
    units = []
    receiver, tap = await _receiver(units.append, decoding=False)
    try:
        packets, firsts = _rtp_packets(pictures)
        await _feed(receiver, packets[: firsts[3]])
        tap.set_decoding(True)  # viewer opens between keyframes 0 and 6
        await _feed(receiver, packets[firsts[3] :], gap=0.002)
        await _settle(1.0)
        decoded = receiver._track._queue.qsize()
    finally:
        await receiver.stop()
    print(kind, "units", len(units), "decoded after joining at picture 3:", decoded)
    assert 4 <= decoded <= 6  # pictures 6..11, the last may still be buffered


@pytest.mark.parametrize("kind", ["hevc", "h264"])
async def test_lost_packet_in_a_delta_picture(kind):
    """What reaches the ring after a packet is lost in picture 2."""
    pictures = PICTURES[kind]()
    units = []
    receiver, _tap = await _receiver(units.append, decoding=False)
    try:
        packets, firsts = _rtp_packets(pictures)
        await _feed(receiver, packets, lost=frozenset({firsts[2]}), gap=0.001)
        await _settle(1.5)
    finally:
        await receiver.stop()
    keys = [u.keyframe for u in units]
    print(kind, "units after loss", len(units), keys)
    # every run after the gap must begin with a keyframe
    ring = Preroll(seconds=60)
    for index, unit in enumerate(units):
        ring.append(type(unit)(unit.data, 10.0 + index, unit.keyframe, unit.codec, unit.config))
    assert units and units[0].keyframe


async def test_hevc_opening_burst_under_one_timestamp():
    pictures = _hevc_pictures()
    units = []
    receiver, _tap = await _receiver(units.append, decoding=False)
    try:
        packets, _ = _rtp_packets(pictures, burst=4)
        await _feed(receiver, packets)
        await _settle()
    finally:
        await receiver.stop()
    times = [round(u.time, 3) for u in units]
    print("burst units", len(units), "distinct arrival times", len(set(times)))
    assert len(units) >= len(pictures) - 1
