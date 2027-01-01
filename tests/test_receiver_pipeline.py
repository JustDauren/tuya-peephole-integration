"""The camera's stream through aiortc's real RTP receiver.

test_hevc_stream.py drives aiortc's depayloader, jitter buffer and decoder
by hand. These tests push RTP packets through a real RTCRtpReceiver, so they
also cover what the receiver does between those parts: since aiortc 1.18 it
passes frames on only from a keyframe onwards, and waits for the next
keyframe after a lost packet.

Two kinds of camera are covered: one that sends H.265/HEVC announced as
H.264 (the fixture), and one that sends real H.264.
"""

from __future__ import annotations

import asyncio
import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from .real_aiortc import load_real_aiortc

from custom_components.tuya_peephole.const import RECORDING_SETTLE_TIME
from custom_components.tuya_peephole.recorder import (
    EncodedVideoMp4Writer,
    keyframe_is_whole,
)
from custom_components.tuya_peephole.webrtc_session import (
    install_encoded_frame_tap,
    install_hole_skipping_jitter_buffer,
    patch_aiortc_h264_decoder,
    patch_aiortc_h264_depayloader,
    patch_aiortc_keyframe_check,
    split_annexb,
    split_hevc_access_units,
)

FIXTURE = Path(__file__).parent / "fixtures" / "camera_hevc.h265"
MTU_PAYLOAD = 1188
START_CODE = b"\x00\x00\x00\x01"

_REAL = load_real_aiortc()
if _REAL is None:
    pytest.skip("real aiortc not installed", allow_module_level=True)
av = _REAL.h264.av
receiver_module = _REAL.rtcrtpreceiver

# aiortc 1.18+ waits for a keyframe before it passes frames on
HAS_KEYFRAME_GATE = hasattr(receiver_module, "is_keyframe")


@pytest.fixture(autouse=True)
def patched() -> None:
    assert patch_aiortc_h264_depayloader(_REAL.h264) is True
    assert patch_aiortc_h264_decoder(_REAL.h264) is True
    assert patch_aiortc_keyframe_check(receiver_module) is HAS_KEYFRAME_GATE


# ---------------------------------------------------------------------------
# Streams
# ---------------------------------------------------------------------------


def _hevc_pictures() -> list[bytes]:
    """The fixture: 12 HEVC pictures, keyframes at 0 and 6."""
    return split_hevc_access_units(FIXTURE.read_bytes())


def _h264_pictures() -> list[bytes]:
    """12 real H.264 pictures (320x240, keyframes at 0 and 6, three slices
    each), every keyframe with its SPS and PPS, as cameras send them."""
    try:
        import numpy as np
    except ImportError:
        pytest.skip("numpy not installed")
    buf = io.BytesIO()
    pictures: list[bytes] = []
    try:
        container = av.open(buf, mode="w", format="h264")
        stream = container.add_stream("libx264", rate=10)
    except Exception:  # noqa: BLE001 - PyAV built without libx264
        pytest.skip("libx264 not available")
    stream.width, stream.height, stream.pix_fmt = 320, 240, "yuv420p"
    stream.options = {
        "preset": "ultrafast",
        "tune": "zerolatency",
        "x264-params": "keyint=6:min-keyint=6:scenecut=0:bframes=0",
    }
    rng = np.random.default_rng(7)
    base = rng.integers(0, 255, (240, 320, 3), dtype=np.uint8)
    for index in range(12):
        frame = av.VideoFrame.from_ndarray(
            np.roll(base, index * 4, axis=1), format="rgb24"
        )
        pictures += [bytes(packet) for packet in stream.encode(frame)]
    pictures += [bytes(packet) for packet in stream.encode(None)]
    container.close()
    assert len(pictures) == 12
    types = [nal[0] & 0x1F for nal in split_annexb(pictures[0]) if nal]
    assert 7 in types and 8 in types and 5 in types  # SPS, PPS, IDR
    return pictures


def _packetize_nal(nal: bytes) -> list[bytes]:
    """H.264 RTP rules (RFC 6184): small NAL units whole, large ones as
    FU-A. The HEVC camera packs its NAL units the same way."""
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


def _rtp_packets(pictures: list[bytes], burst: int = 0) -> list:
    """One RTP timestamp per picture, 0.1 s apart, marker on the last packet
    of each. The first `burst` pictures share one timestamp, like the HEVC
    camera's opening burst."""
    packets, seq, ts = [], 57358, 3182752342
    for index, picture in enumerate(pictures):
        if index and index >= burst:
            ts += 9000
        payloads = [
            payload
            for nal in split_annexb(picture)
            if nal
            for payload in _packetize_nal(nal)
        ]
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
    return packets


def _first_packet_of(pictures: list[bytes], index: int) -> int:
    """Index of the first RTP packet of picture `index`."""
    return len(_rtp_packets(pictures[:index]))


# ---------------------------------------------------------------------------
# Receiver
# ---------------------------------------------------------------------------


async def _make_receiver():
    transport = MagicMock()
    transport.state = "connected"
    transport._send_rtp = AsyncMock()
    receiver = receiver_module.RTCRtpReceiver("video", transport)
    receiver._track = receiver_module.RemoteStreamTrack(kind="video")
    assert install_hole_skipping_jitter_buffer(receiver, _REAL.jitterbuffer)
    return receiver


async def _start(receiver) -> None:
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


async def _feed(receiver, packets: list, lost: frozenset[int] = frozenset()) -> None:
    for index, packet in enumerate(packets):
        if index not in lost:
            await receiver._handle_rtp_packet(packet, arrival_time_ms=index * 10)
        await asyncio.sleep(0)


async def _wait_for(condition, timeout: float = 4.0) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not condition():
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(0.05)
    return True


async def _decode(pictures: list[bytes], expected: int, burst: int = 0) -> list:
    """Run the pictures through a receiver that decodes (snapshot path)."""
    receiver = await _make_receiver()
    await _start(receiver)
    try:
        await _feed(receiver, _rtp_packets(pictures, burst))
        queue = receiver._track._queue
        await _wait_for(lambda: queue.qsize() >= expected)
        frames = []
        while not queue.empty():
            frames.append(queue.get_nowait())
        return frames
    finally:
        await receiver.stop()


async def _record(
    tmp_path: Path,
    pictures: list[bytes],
    expected: int,
    burst: int = 0,
    lost: frozenset[int] = frozenset(),
    wait_for_gate: bool = False,
) -> tuple[Path, SimpleNamespace]:
    """Run the pictures through a receiver that records (no decoding)."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    out = tmp_path / "clip.mp4"
    writer = EncodedVideoMp4Writer(str(out))
    writer.start()
    receiver = await _make_receiver()
    assert install_encoded_frame_tap(receiver, writer.put)
    await _start(receiver)
    try:
        await _feed(receiver, _rtp_packets(pictures, burst), lost)
        await _wait_for(lambda: writer.frames_written >= expected)

        def waiting_for_keyframe() -> bool:
            return bool(
                getattr(receiver, "_RTCRtpReceiver__keyframe_required", False)
            )

        loop = asyncio.get_running_loop()
        since = loop.time()
        if wait_for_gate:
            await _wait_for(waiting_for_keyframe)
        gate_after = loop.time() - since
        waiting = waiting_for_keyframe()
        decoded_by_aiortc = receiver._track._queue.qsize()
    finally:
        await receiver.stop()
        writer.close()
    return out, SimpleNamespace(
        stats=writer.stats,
        first_keyframe=writer.first_keyframe,
        waiting_for_keyframe=waiting,
        gate_after=gate_after,
        decoded_by_aiortc=decoded_by_aiortc,
    )


def _read(path: Path) -> SimpleNamespace:
    with av.open(str(path), format="mp4") as container:
        stream = container.streams.video[0]
        info = SimpleNamespace(
            codec=stream.codec_context.name,
            tag=stream.codec_tag,
            size=(stream.width, stream.height),
            packets=sum(1 for p in container.demux(video=0) if p.size),
        )
    with av.open(str(path), format="mp4") as container:
        info.decoded = list(container.decode(video=0))
    data = path.read_bytes()
    # faststart: the index sits before the video data, so a browser can
    # start playing before the whole file has arrived
    info.faststart = data.index(b"moov") < data.index(b"mdat")
    return info


# ---------------------------------------------------------------------------
# HEVC announced as H.264
# ---------------------------------------------------------------------------


def test_aiortc_keyframe_test_does_not_know_hevc() -> None:
    """Why the patch is needed: aiortc's H.264 test finds no IDR in HEVC."""
    if not HAS_KEYFRAME_GATE:
        pytest.skip("this aiortc passes every frame on")
    keyframe = START_CODE.join([b""] + [n for n in split_annexb(_hevc_pictures()[0]) if n])
    assert _REAL.h264.h264_is_keyframe(keyframe) is False
    codec = SimpleNamespace(name="H264")
    assert receiver_module.is_keyframe(codec, keyframe) is True
    assert receiver_module.is_keyframe(SimpleNamespace(name="VP8"), b"\x00" * 16) in (
        True,
        False,
    )


@pytest.mark.asyncio
async def test_hevc_pictures_reach_the_decoder() -> None:
    pictures = _hevc_pictures()
    # Before aiortc 1.17 the last picture waits for a packet of the next one
    expected = 12 if _REAL.list_api else 11
    frames = await _decode(pictures, expected, burst=6)
    assert len(frames) == expected
    assert (frames[0].width, frames[0].height) == (160, 120)


@pytest.mark.asyncio
async def test_hevc_recording_holds_every_picture(tmp_path) -> None:
    pictures = _hevc_pictures()
    expected = 12 if _REAL.list_api else 11
    out, result = await _record(tmp_path, pictures, expected, burst=6)

    assert result.decoded_by_aiortc == 0  # remuxed, never decoded
    assert result.stats.frames == expected
    assert (result.stats.codec, result.stats.width, result.stats.height) == (
        "hevc",
        160,
        120,
    )
    info = _read(out)
    assert (info.codec, info.tag, info.size) == ("hevc", "hvc1", (160, 120))
    assert info.packets == expected
    assert info.faststart
    assert info.decoded[0].key_frame


@pytest.mark.asyncio
async def test_hevc_recording_skips_a_damaged_opening_keyframe(tmp_path) -> None:
    """Packets of the opening keyframe are lost: its pictures must not be
    written; the clip starts at the next whole keyframe."""
    if not HAS_KEYFRAME_GATE:
        pytest.skip("covered by the hole-skipping buffer tests on old aiortc")
    pictures = _hevc_pictures()
    lost = frozenset({5, 6})  # inside the first keyframe
    assert max(lost) < _first_packet_of(pictures, 1)
    out, result = await _record(tmp_path, pictures, 6, lost=lost)

    assert result.stats.frames == 6
    info = _read(out)
    assert info.packets == 6
    assert info.decoded[0].key_frame


# ---------------------------------------------------------------------------
# Real H.264
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_h264_pictures_reach_the_decoder() -> None:
    pictures = _h264_pictures()
    expected = 12 if _REAL.list_api else 11
    frames = await _decode(pictures, expected)
    assert len(frames) == expected
    assert (frames[0].width, frames[0].height) == (320, 240)


@pytest.mark.asyncio
async def test_h264_recording_holds_every_picture(tmp_path) -> None:
    pictures = _h264_pictures()
    expected = 12 if _REAL.list_api else 11
    out, result = await _record(tmp_path, pictures, expected)

    assert result.decoded_by_aiortc == 0
    assert (result.stats.frames, result.stats.codec) == (expected, "h264")
    assert (result.stats.width, result.stats.height) == (320, 240)
    assert result.stats.seconds == pytest.approx((expected - 1) * 0.1)
    info = _read(out)
    assert (info.codec, info.tag, info.size) == ("h264", "avc1", (320, 240))
    assert info.packets == expected
    assert info.faststart
    assert len(info.decoded) >= expected - 1
    assert info.decoded[0].key_frame


@pytest.mark.asyncio
async def test_h264_recording_skips_a_damaged_opening_keyframe(tmp_path) -> None:
    if not HAS_KEYFRAME_GATE:
        pytest.skip("covered by the hole-skipping buffer tests on old aiortc")
    pictures = _h264_pictures()
    second = _first_packet_of(pictures, 1)
    lost = frozenset({second - 2})  # near the end of the first keyframe
    out, result = await _record(tmp_path, pictures, 6, lost=lost)

    assert result.stats.frames == 6
    info = _read(out)
    assert info.packets == 6
    assert info.decoded[0].key_frame


@pytest.mark.asyncio
async def test_lost_packet_is_reported_as_waiting_for_keyframe(tmp_path) -> None:
    """What RecordingSession.waiting_for_keyframe reads: after a lost packet
    aiortc drops pictures until the next keyframe."""
    if not HAS_KEYFRAME_GATE:
        pytest.skip("this aiortc has no such state")
    pictures = _h264_pictures()[:6]  # one keyframe only
    lost = frozenset({_first_packet_of(pictures, 3)})
    _, result = await _record(
        tmp_path, pictures, 3, lost=lost, wait_for_gate=True
    )

    assert result.stats.frames == 3  # the pictures before the gap
    assert result.waiting_for_keyframe is True
    # aiortc gives a lost packet one second to be resent; a recording
    # start must watch the stream for longer than that
    assert result.gate_after < RECORDING_SETTLE_TIME


# ---------------------------------------------------------------------------
# A keyframe cut short by the camera
# ---------------------------------------------------------------------------


def _cut(picture: bytes) -> bytes:
    """The picture as a camera sends it when its data stops partway."""
    return picture[: len(picture) * 6 // 10]


@pytest.mark.parametrize(
    ("pictures", "codec"), [(_h264_pictures, "h264"), (_hevc_pictures, "hevc")]
)
def test_cut_keyframe_is_told_from_a_whole_one(pictures, codec) -> None:
    keyframe = pictures()[0]

    assert keyframe_is_whole(keyframe, codec) is True
    assert keyframe_is_whole(_cut(keyframe), codec) is False


def test_undecodable_keyframe_is_not_whole() -> None:
    assert keyframe_is_whole(START_CODE + b"\x65" + b"\x00" * 64, "h264") is False


@pytest.mark.asyncio
async def test_recording_hands_over_its_opening_keyframe(tmp_path) -> None:
    """No packet is lost when the camera itself cuts the keyframe, so the
    receiver reports nothing; the recording's first picture tells."""
    pictures = _h264_pictures()
    expected = 12 if _REAL.list_api else 11

    _, whole = await _record(tmp_path / "whole", pictures, expected)
    cut_pictures = [_cut(pictures[0]), *pictures[1:]]
    _, cut = await _record(tmp_path / "cut", cut_pictures, expected)

    assert whole.waiting_for_keyframe is False
    assert keyframe_is_whole(whole.first_keyframe, "h264") is True
    assert cut.waiting_for_keyframe is False  # nothing was lost on the way
    assert cut.stats.frames == expected
    assert keyframe_is_whole(cut.first_keyframe, "h264") is False
