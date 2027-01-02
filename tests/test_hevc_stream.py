"""Tests for decoding the camera's HEVC-over-H.264-RTP stream with aiortc.

The camera announces H.264 but sends H.265/HEVC, packed with H.264's RTP
packetization (whole NAL units, FU-A for large ones). The fixture is a real
HEVC clip (libx265, 160x120, 2 GOPs of 6, no B-frames) that the tests pack
the way the camera does and push through aiortc's real depayloader, jitter
buffer and decoder.

conftest.py replaces aiortc with a MagicMock for the whole suite, so this
module briefly lifts that stub to load the real aiortc, then puts it back.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.tuya_peephole.live_session import LiveSession
from custom_components.tuya_peephole.webrtc_session import (
    JITTER_HOLE_TIMEOUT,
    make_hole_skipping_jitter_buffer,
    patch_aiortc_h264_decoder,
    patch_aiortc_h264_depayloader,
    patch_aiortc_h264_keyframe_check,
    split_annexb,
    split_hevc_access_units,
)

FIXTURE = Path(__file__).parent / "fixtures" / "camera_hevc.h265"
MTU_PAYLOAD = 1188  # what the camera uses


def _load_real_aiortc():
    def is_aiortc(name: str) -> bool:
        return name == "aiortc" or name.startswith("aiortc.")

    stubs = {k: v for k, v in sys.modules.items() if is_aiortc(k)}
    for name in stubs:
        del sys.modules[name]
    try:
        modules = tuple(
            importlib.import_module(f"aiortc.{m}")
            for m in ("codecs", "codecs.h264", "jitterbuffer", "rtcrtpreceiver", "rtp")
        )
    except ImportError:
        modules = (None,) * 5
    finally:
        for name in [k for k in sys.modules if is_aiortc(k)]:
            del sys.modules[name]
        sys.modules.update(stubs)
    return modules


codecs, h264, jitterbuffer, rtcrtpreceiver, rtp = _load_real_aiortc()
if h264 is None:
    pytest.skip("real aiortc not installed", allow_module_level=True)

# Captured before patching, to show what stock aiortc does with the stream
ORIGINAL_PARSE = h264.H264PayloadDescriptor.parse
ORIGINAL_DECODE = h264.H264Decoder.decode

# Real packets from the camera log
CAMERA_VPS = bytes.fromhex(
    "40010c01ffff016000000300b0000003000003007bac09"
)
CAMERA_SPS_PREFIX = bytes.fromhex("420101016000000300b0")


@pytest.fixture
def patched() -> None:
    assert patch_aiortc_h264_depayloader(h264) is True
    assert patch_aiortc_h264_decoder(h264) is True
    # False before aiortc 1.18, which has no such check
    assert patch_aiortc_h264_keyframe_check(codecs) is hasattr(
        codecs, "h264_is_keyframe"
    )


def _as_list(released) -> list:
    """What add() released: a list since aiortc 1.17, before a frame or None."""
    if isinstance(released, list):
        return released
    return [] if released is None else [released]


def _decode(decoder, released) -> list:
    """Decode like aiortc's decoder_worker, which logs errors and moves on."""
    frames = []
    for encoded in _as_list(released):
        try:
            frames.extend(decoder.decode(encoded))
        except h264.av.FFmpegError:
            continue
    return frames


# ---------------------------------------------------------------------------
# Camera-style packetization
# ---------------------------------------------------------------------------


def _packetize_nal(nal: bytes) -> list[bytes]:
    """Pack one HEVC NAL unit the way the camera does (H.264 RTP rules)."""
    if len(nal) <= MTU_PAYLOAD:
        return [nal]
    indicator = (nal[0] & 0xE0) | 28  # FU-A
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


def _camera_packets(same_ts_first_gop: bool = True, repeat: int = 1) -> list:
    """RTP packets for the fixture. Like the camera's opening burst, the
    whole first GOP can share one RTP timestamp."""
    units = split_hevc_access_units(FIXTURE.read_bytes())
    packets, seq, ts = [], 57358, 3182752342
    for index, unit in enumerate(units * repeat):
        if index and not (same_ts_first_gop and index < 6):
            ts += 9000
        payloads = [p for nal in split_annexb(unit) for p in _packetize_nal(nal)]
        for p_index, payload in enumerate(payloads):
            packet = rtp.RtpPacket(
                payload_type=99,
                marker=int(p_index == len(payloads) - 1),
                sequence_number=seq,
                timestamp=ts,
            )
            packet.payload = payload
            packets.append(packet)
            seq += 1
    # trailing packet with a new timestamp so the last frame is released
    packets.append(rtp.RtpPacket(payload_type=99, sequence_number=seq, timestamp=ts + 9000))
    packets[-1].payload = bytes([0x02, 0x01, 0x00])
    return packets


def _decode_stream(parse, decoder) -> list:
    """Run packets through depayload + JitterBuffer + decoder like aiortc's
    RTCRtpReceiver and decoder_worker do."""
    buffer = jitterbuffer.JitterBuffer(capacity=512, is_video=True)
    frames = []
    for packet in _camera_packets():
        try:
            _, packet._data = parse(packet.payload)
        except ValueError:
            continue  # RTCRtpReceiver drops the packet
        _, released = buffer.add(packet)
        frames.extend(_decode(decoder, released))
    return frames


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_fixture_looks_like_the_camera_stream() -> None:
    nals = split_annexb(FIXTURE.read_bytes())
    assert [(n[0] >> 1) & 0x3F for n in nals[:3]] == [32, 33, 34]
    assert len(nals[0]) == len(CAMERA_VPS)


def test_stock_aiortc_decodes_nothing() -> None:
    decoder = h264.H264Decoder()
    decoder.decode = ORIGINAL_DECODE.__get__(decoder)
    assert _decode_stream(ORIGINAL_PARSE, decoder) == []


@pytest.mark.usefixtures("patched")
def test_patched_aiortc_decodes_every_picture() -> None:
    frames = _decode_stream(h264.H264PayloadDescriptor.parse, h264.H264Decoder())
    assert len(frames) == 12
    assert (frames[0].width, frames[0].height) == (160, 120)
    # converts like the snapshot code does
    assert frames[-1].to_image().size == (160, 120)


@pytest.mark.usefixtures("patched")
class TestDepayloader:
    def test_camera_vps_is_kept(self) -> None:
        assert h264.h264_depayload(CAMERA_VPS) == b"\x00\x00\x00\x01" + CAMERA_VPS

    def test_camera_sps_unchanged(self) -> None:
        sps = CAMERA_SPS_PREFIX + b"\x00" * 10
        assert h264.h264_depayload(sps) == b"\x00\x00\x00\x01" + sps

    def test_camera_fu_a_rebuilds_hevc_idr_header(self) -> None:
        # first fragment of the camera's keyframe: 3c 86 01 af ...
        out = h264.h264_depayload(bytes.fromhex("3c8601af1574"))
        assert out == bytes.fromhex("00000001" "2601af1574")

    def test_annexb_prefixed_nal_is_parsed(self) -> None:
        sps = bytes([0x67, 0x42, 0x00, 0x1F])
        for start_code in (b"\x00\x00\x00\x01", b"\x00\x00\x01"):
            assert h264.h264_depayload(start_code + sps) == b"\x00\x00\x00\x01" + sps

    def test_real_errors_still_raise(self) -> None:
        with pytest.raises(ValueError):
            h264.h264_depayload(b"\x67")  # too short
        with pytest.raises(ValueError):
            h264.h264_depayload(bytes([0x19, 0x00, 0x00]))  # STAP-B

    def test_patches_are_idempotent(self) -> None:
        parse = h264.H264PayloadDescriptor.parse.__func__
        decode = h264.H264Decoder.decode
        assert patch_aiortc_h264_depayloader(h264) is True
        assert patch_aiortc_h264_decoder(h264) is True
        assert h264.H264PayloadDescriptor.parse.__func__ is parse
        assert h264.H264Decoder.decode is decode


@pytest.mark.usefixtures("patched")
def test_real_h264_still_uses_h264_decoder() -> None:
    decoder = h264.H264Decoder()
    frame = jitterbuffer.JitterFrame(
        data=b"\x00\x00\x00\x01\x67\x42\x00\x1f", timestamp=0
    )
    try:
        decoder.decode(frame)
    except h264.av.FFmpegError:
        pass
    assert decoder.codec.name == "h264"
    assert not getattr(decoder, "_tuya_hevc", False)


class TestAccessUnitSplit:
    def test_fixture_splits_into_one_unit_per_picture(self) -> None:
        units = split_hevc_access_units(FIXTURE.read_bytes())
        assert len(units) == 12

    def test_merged_burst_is_split(self) -> None:
        units = split_hevc_access_units(FIXTURE.read_bytes())
        merged = b"".join(units[:6])
        assert split_hevc_access_units(merged) == units[:6]


# ---------------------------------------------------------------------------
# Lost packets
# ---------------------------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _decode_with_loss(
    buffer, packets: list, lost: set[int], step: float
) -> tuple[list, int]:
    """Feed the packets minus `lost` (indexes) with `step` seconds
    between packets. Returns decoded frames and how many PLIs were asked."""
    decoder = h264.H264Decoder()
    clock = getattr(buffer, "_test_clock", None)
    frames, plis = [], 0
    for index, packet in enumerate(packets):
        if clock is not None:
            clock.now += step
        if index in lost:
            continue
        _, packet._data = h264.H264PayloadDescriptor.parse(packet.payload)
        pli, released = buffer.add(packet)
        plis += pli
        frames.extend(_decode(decoder, released))
    return frames, plis


def _hole_skipping_buffer():
    clock = _Clock()
    buffer = make_hole_skipping_jitter_buffer(jitterbuffer, clock)(
        capacity=512, is_video=True
    )
    buffer._test_clock = clock
    return buffer


@pytest.mark.usefixtures("patched")
def test_stock_jitter_buffer_stalls_on_a_lost_packet() -> None:
    """The second snapshot in the bug report: one packet of the opening
    keyframe never arrives, and nothing comes out for 512 packets. Since 1.17
    aiortc gives up sooner, but not while the timestamp stands still."""
    buffer = jitterbuffer.JitterBuffer(capacity=512, is_video=True)
    frames, _ = _decode_with_loss(
        buffer, _frozen_timestamp_packets(), lost={3}, step=0.02
    )
    assert frames == []


@pytest.mark.usefixtures("patched")
def test_lost_packet_is_skipped_and_next_keyframe_decodes() -> None:
    buffer = _hole_skipping_buffer()
    frames, plis = _decode_with_loss(
        buffer, _camera_packets(same_ts_first_gop=False), lost={3}, step=0.2
    )
    # the first GOP is undecodable without its keyframe; the second GOP's
    # six pictures come through
    assert len(frames) == 6
    assert plis >= 1


@pytest.mark.usefixtures("patched")
def test_gap_is_not_skipped_before_the_timeout() -> None:
    """Fast packets: the whole stream arrives within the timeout, so the
    buffer keeps waiting for the missing packet like stock aiortc."""
    buffer = _hole_skipping_buffer()
    step = JITTER_HOLE_TIMEOUT / 1000
    frames, plis = _decode_with_loss(
        buffer, _frozen_timestamp_packets(), lost={3}, step=step
    )
    assert frames == []
    assert plis == 0


@pytest.mark.usefixtures("patched")
def test_reordered_packet_is_not_treated_as_lost() -> None:
    buffer = _hole_skipping_buffer()
    packets = _camera_packets(same_ts_first_gop=False)
    packets[3], packets[4] = packets[4], packets[3]
    decoder = h264.H264Decoder()
    frames = []
    for packet in packets:
        buffer._test_clock.now += 0.2
        _, packet._data = h264.H264PayloadDescriptor.parse(packet.payload)
        pli, released = buffer.add(packet)
        assert not pli
        frames.extend(_decode(decoder, released))
    assert len(frames) == 12


def _frozen_timestamp_packets():
    """The camera often sends all pictures under one RTP timestamp."""
    packets = _camera_packets(same_ts_first_gop=False)
    for packet in packets:
        packet.timestamp = 1552369069
    return packets


def _pictures_per_packet(buffer, packets) -> list[int]:
    decoder = h264.H264Decoder()
    counts = []
    for packet in packets:
        buffer._test_clock.now += 0.2
        _, packet._data = h264.H264PayloadDescriptor.parse(packet.payload)
        _, released = buffer.add(packet)
        counts.append(len(_decode(decoder, released)))
    return counts


@pytest.mark.usefixtures("patched")
def test_pictures_are_released_while_the_timestamp_stands_still() -> None:
    packets = _frozen_timestamp_packets()
    counts = _pictures_per_packet(_hole_skipping_buffer(), packets)
    # each picture comes out as soon as its last packet is in
    assert counts == [int(packet.marker) for packet in packets]
    assert sum(counts) == 12


@pytest.mark.usefixtures("patched")
def test_lost_packet_while_the_timestamp_stands_still() -> None:
    packets = _frozen_timestamp_packets()
    del packets[3]
    counts = _pictures_per_packet(_hole_skipping_buffer(), packets)
    assert sum(counts) == 6  # the second GOP


def test_give_up_on_an_emptied_buffer_does_not_raise() -> None:
    """Skipping a gap can empty the buffer while the timestamp stands still.
    aiortc's feedback task calls give_up() ten times a second, also before
    the next packet arrives: an exception there ends the task, and with it
    the retransmission requests for the rest of the connection."""
    if not hasattr(jitterbuffer.JitterBuffer, "give_up"):
        pytest.skip("aiortc before 1.17 has no give_up()")
    buffer = _hole_skipping_buffer()

    def add(seq: int) -> None:
        packet = rtp.RtpPacket(
            payload_type=99, marker=0, sequence_number=seq, timestamp=1552369069
        )
        packet._data = b"x"
        buffer.add(packet)

    add(100)
    add(102)  # 101 never arrives
    buffer._test_clock.now += 0.5
    add(103)
    buffer._test_clock.now += 1.0
    add(104)  # the gap is skipped; no picture after it had ended
    assert buffer._origin is None

    assert buffer.give_up(1552369069 + 90000) == (False, [])

    add(105)  # the next packet starts the buffer again
    assert buffer._origin == 105


@pytest.mark.usefixtures("patched")
def test_buffer_accepts_aiortc_extra_add_arguments() -> None:
    """Newer aiortc calls jitter_buffer.add(packet, retransmitted=...); the
    override must pass it through instead of raising TypeError, which tore
    down every snapshot stream on its first packet."""
    seen: list[bool] = []

    class NewerJitterBuffer(jitterbuffer.JitterBuffer):
        def add(self, packet, retransmitted=False):  # type: ignore[override]
            seen.append(retransmitted)
            return super().add(packet)

    module = SimpleNamespace(
        JitterBuffer=NewerJitterBuffer,
        JitterFrame=jitterbuffer.JitterFrame,
        uint16_add=jitterbuffer.uint16_add,
    )
    buffer = make_hole_skipping_jitter_buffer(module, _Clock())(
        capacity=512, is_video=True
    )
    decoder = h264.H264Decoder()
    frames = []
    for packet in _camera_packets(same_ts_first_gop=False):
        _, packet._data = h264.H264PayloadDescriptor.parse(packet.payload)
        _, released = buffer.add(packet, retransmitted=False)
        frames.extend(_decode(decoder, released))
    assert seen and not any(seen)
    assert len(frames) == 12


# ---------------------------------------------------------------------------
# aiortc's receiver
# ---------------------------------------------------------------------------


def _video_receiver():
    """Real aiortc receiver with a local video track and no network."""
    transport = MagicMock(state="connected", _send_rtp=AsyncMock())
    receiver = rtcrtpreceiver.RTCRtpReceiver("video", transport)
    receiver._track = rtcrtpreceiver.RemoteStreamTrack(kind="video")
    receiver._set_rtcp_ssrc(1)
    receiver._RTCRtpReceiver__jitter_buffer = _hole_skipping_buffer()
    codec = rtcrtpreceiver.RTCRtpCodecParameters(
        mimeType="video/H264", clockRate=90000, payloadType=99
    )
    return receiver, rtcrtpreceiver.RTCRtpReceiveParameters(codecs=[codec])


async def _receive(packets: list) -> int:
    """Feed packets to aiortc's real RTCRtpReceiver; returns how many pictures
    come out of its track. Unlike the helpers above this includes whatever the
    receiver does between the jitter buffer and the decoder."""
    receiver, parameters = _video_receiver()
    pictures = 0

    async def read() -> None:
        nonlocal pictures
        while True:
            await receiver._track.recv()
            pictures += 1

    await receiver.receive(parameters)
    reader = asyncio.ensure_future(read())
    try:
        for packet in packets:
            packet.ssrc = 7
            await receiver._handle_rtp_packet(packet, arrival_time_ms=0)
    finally:
        # Decodes what is queued, then ends the track and with it the reader
        await asyncio.to_thread(receiver._handle_disconnect)
        await asyncio.wait({reader}, timeout=5)
        await receiver.stop()
    assert isinstance(reader.exception(), rtcrtpreceiver.MediaStreamError)
    return pictures


@pytest.mark.asyncio
@pytest.mark.usefixtures("patched")
@pytest.mark.parametrize("same_ts_first_gop", [True, False])
async def test_receiver_delivers_every_picture(same_ts_first_gop: bool) -> None:
    """aiortc 1.18 drops all frames before the first keyframe, and did not
    recognize the camera's: packets arrived but never a picture."""
    assert await _receive(_camera_packets(same_ts_first_gop)) == 12


@pytest.mark.asyncio
@pytest.mark.usefixtures("patched")
@pytest.mark.parametrize("watch", [False, True])
async def test_standby_receiver_decodes_only_for_viewers(monkeypatch, watch) -> None:
    """Join midway through a GOP, leave after one picture, keep the same peer."""
    receiver, parameters = _video_receiver()
    units, decoded = [], []
    coordinator = SimpleNamespace(live_stream=SimpleNamespace(on_unit=units.append))
    session = LiveSession(coordinator)
    session._setup_video_receiver(receiver)
    factory = MagicMock(wraps=rtcrtpreceiver.get_decoder)
    monkeypatch.setattr(rtcrtpreceiver, "get_decoder", factory)
    original = h264.H264Decoder.decode

    def decode(self, frame):
        decoded.append(frame.data)
        return original(self, frame)

    monkeypatch.setattr(h264.H264Decoder, "decode", decode)
    await receiver.receive(parameters)
    worker = receiver._RTCRtpReceiver__decoder_thread
    try:
        if watch:
            await session._async_on_video_track(receiver._track)
        for packet in _camera_packets(repeat=2):
            packet.ssrc = 7
            await receiver._handle_rtp_packet(packet, arrival_time_ms=0)
            if not packet.marker:
                continue
            if watch and len(units) == 2:
                session.decoding = True
            if watch and len(units) == 7:
                frame = await session.async_next_frame(timeout=2)
                assert (frame.width, frame.height) == (160, 120)
                assert not frame.is_corrupt
                session.decoding = False
        # Two more keyframes arrived after the viewer left. Neither queue
        # has any work waiting, even before the shutdown clears pending work.
        assert len(units) == 24
        assert session._tap._frames.empty()
        assert receiver._track._queue.empty()
        assert session.decoded == 0
        assert worker.is_alive()
    finally:
        # Test both orders of the stop sentinel and media cleanup. aiortc
        # joins its worker synchronously, so the sentinel must reach it.
        if watch:
            await asyncio.to_thread(receiver._handle_disconnect)
            await asyncio.wait_for(session._reader_task, 2)
            assert session.ended
        await session._async_close_media()
        await receiver.stop()
    assert not worker.is_alive()
    if watch:
        factory.assert_called_once()
        assert decoded == [units[6].data]
        assert units[6].keyframe
    else:
        factory.assert_not_called()
        # No track reader at all. The only item must be the stop sentinel.
        with pytest.raises(rtcrtpreceiver.MediaStreamError):
            await asyncio.wait_for(receiver._track.recv(), 2)
    assert receiver._track._queue.empty()


class TestKeyframeCheck:
    @staticmethod
    def _patched_check():
        def original(data: bytes) -> bool:  # what aiortc 1.18 does
            return any(
                nal and nal[0] & 0x1F == 5 for nal in data.split(b"\x00\x00\x00\x01")
            )

        module = SimpleNamespace(h264_is_keyframe=original)
        assert patch_aiortc_h264_keyframe_check(module) is True
        return module

    def test_only_hevc_keyframes_are_recognized(self) -> None:
        check = self._patched_check().h264_is_keyframe
        units = split_hevc_access_units(FIXTURE.read_bytes())
        assert [i for i, unit in enumerate(units) if check(unit)] == [0, 6]

    def test_hevc_keyframe_without_parameter_sets(self) -> None:
        check = self._patched_check().h264_is_keyframe
        assert check(bytes.fromhex("00000001" "2601af1574"))

    def test_h264_is_checked_as_before(self) -> None:
        check = self._patched_check().h264_is_keyframe
        assert check(bytes.fromhex("00000001" "6588"))
        assert not check(bytes.fromhex("00000001" "419a"))

    def test_patch_is_idempotent(self) -> None:
        module = self._patched_check()
        check = module.h264_is_keyframe
        assert patch_aiortc_h264_keyframe_check(module) is True
        assert module.h264_is_keyframe is check

    def test_older_aiortc_needs_no_patch(self) -> None:
        assert patch_aiortc_h264_keyframe_check(SimpleNamespace()) is False


@pytest.mark.usefixtures("patched")
@pytest.mark.parametrize("lost", range(1, 5))
def test_frames_decoded_before_a_lost_picture_are_intact(lost: int) -> None:
    """What the snapshot's stall handling relies on: after a lost picture the
    decoder returns nothing until the next keyframe, so every frame it did
    return is a clean one."""
    units = split_hevc_access_units(FIXTURE.read_bytes())

    def decode(skip: int | None) -> dict[int, bytes]:
        decoder, out = h264.H264Decoder(), {}
        for index, unit in enumerate(units):
            if index == skip:
                continue
            encoded = SimpleNamespace(data=unit, timestamp=index * 9000)
            for frame in decoder.decode(encoded):
                out[index] = frame.to_ndarray().tobytes()
        return out

    clean, lossy = decode(None), decode(lost)
    assert sorted(lossy) == [*range(lost), *range(6, 12)]
    assert all(lossy[index] == clean[index] for index in lossy)
