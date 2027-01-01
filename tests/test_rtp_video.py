"""Pictures rebuilt from the RTP packets a camera sends over its data channel."""

from __future__ import annotations

import io
import struct
from pathlib import Path

import pytest

from custom_components.tuya_peephole.preroll import AccessUnitParser
from custom_components.tuya_peephole.rtp_video import Depacketizer, parse_rtp
from custom_components.tuya_peephole.webrtc_session import (
    split_annexb,
    split_hevc_access_units,
)

FIXTURE = Path(__file__).parent / "fixtures" / "camera_hevc.h265"
MTU = 1100
SSRC = 0x0BADCAFE


def rtp(payload: bytes, seq: int, timestamp: int, marker: bool = False) -> bytes:
    return (
        struct.pack(
            ">BBHII", 0x80, 96 | (0x80 if marker else 0), seq & 0xFFFF, timestamp, SSRC
        )
        + payload
    )


def hevc_payloads(
    picture: bytes, aggregate: bool = True, mtu: int = MTU
) -> list[bytes]:
    """Packetize one Annex-B picture the way RFC 7798 describes."""
    nals = split_annexb(picture)
    payloads: list[bytes] = []
    sets = [nal for nal in nals if 32 <= (nal[0] >> 1) & 63 <= 34]
    if aggregate and len(sets) > 1:
        body = b"".join(struct.pack(">H", len(nal)) + nal for nal in sets)
        payloads.append(bytes([48 << 1, 1]) + body)
        nals = [nal for nal in nals if nal not in sets]
    for nal in nals:
        if len(nal) <= mtu:
            payloads.append(nal)
            continue
        kind = (nal[0] >> 1) & 63
        head = bytes([(nal[0] & 0x81) | (49 << 1), nal[1]])
        chunks = [nal[pos : pos + mtu] for pos in range(2, len(nal), mtu)]
        for index, chunk in enumerate(chunks):
            flags = (0x80 if index == 0 else 0) | (
                0x40 if index == len(chunks) - 1 else 0
            )
            payloads.append(head + bytes([flags | kind]) + chunk)
    return payloads


def h264_payloads(picture: bytes) -> list[bytes]:
    """Packetize one Annex-B picture the way RFC 6184 describes."""
    nals = split_annexb(picture)
    payloads: list[bytes] = []
    sets = [nal for nal in nals if nal[0] & 31 in (7, 8)]
    if len(sets) > 1:
        body = b"".join(struct.pack(">H", len(nal)) + nal for nal in sets)
        payloads.append(bytes([24]) + body)
        nals = [nal for nal in nals if nal not in sets]
    for nal in nals:
        if len(nal) <= MTU:
            payloads.append(nal)
            continue
        chunks = [nal[pos : pos + MTU] for pos in range(1, len(nal), MTU)]
        for index, chunk in enumerate(chunks):
            flags = (0x80 if index == 0 else 0) | (
                0x40 if index == len(chunks) - 1 else 0
            )
            payloads.append(
                bytes([(nal[0] & 0xE0) | 28, flags | (nal[0] & 31)]) + chunk
            )
    return payloads


def packets(pictures: list[bytes], payloads, step: int = 3000) -> list[list[bytes]]:
    """RTP packets per picture, with the marker on each picture's last one."""
    out: list[list[bytes]] = []
    seq = 65530  # wraps around on the way
    for index, picture in enumerate(pictures):
        parts = payloads(picture)
        out.append(
            [
                rtp(part, seq + offset, index * step, offset == len(parts) - 1)
                for offset, part in enumerate(parts)
            ]
        )
        seq += len(parts)
    return out


def hevc_pictures() -> list[bytes]:
    return split_hevc_access_units(FIXTURE.read_bytes())


def h264_pictures(count: int = 12, keyint: int = 6) -> list[bytes]:
    av = pytest.importorskip("av")
    np = pytest.importorskip("numpy")
    buf = io.BytesIO()
    pictures: list[bytes] = []
    container = av.open(buf, mode="w", format="h264")
    stream = container.add_stream("libx264", rate=10)
    stream.width, stream.height, stream.pix_fmt = 640, 360, "yuv420p"
    stream.options = {
        "g": str(keyint),
        "bf": "0",
        "preset": "ultrafast",
        "tune": "zerolatency",
        "x264-params": "repeat-headers=1",
    }
    rng = np.random.default_rng(7)
    for _ in range(count):
        image = rng.integers(0, 255, (360, 640, 3), dtype=np.uint8)
        frame = av.VideoFrame.from_ndarray(image, format="rgb24")
        pictures += [bytes(packet) for packet in stream.encode(frame)]
    pictures += [bytes(packet) for packet in stream.encode(None)]
    container.close()
    return [picture for picture in pictures if picture]


def run(codec: str, groups: list[list[bytes]], drop: set[tuple[int, int]] = frozenset()):
    """Feed packets, leaving out (picture, packet) pairs, and parse the result."""
    depacketizer = Depacketizer(codec)
    parser = AccessUnitParser()
    units = []
    for number, group in enumerate(groups):
        for index, data in enumerate(group):
            if (number, index) in drop:
                continue
            packet = parse_rtp(data)
            assert packet is not None and packet.ssrc == SSRC
            for picture in depacketizer.push(packet):
                units += parser.feed(picture, float(number))
    return depacketizer, units


def decode(units) -> int:
    av = pytest.importorskip("av")
    context = av.CodecContext.create(units[0].codec, "r")
    frames = 0
    for unit in units:
        frames += len(context.decode(av.Packet(unit.data)))
    frames += len(context.decode(None))
    return frames


def test_parse_rtp_header_extension_padding_and_rubbish():
    plain = rtp(b"\x02\x01payload", 7, 90000, marker=True)
    packet = parse_rtp(plain)
    assert (packet.marker, packet.sequence_number, packet.timestamp) == (True, 7, 90000)
    assert packet.payload == b"\x02\x01payload"
    extended = bytearray(plain[:12]) + b"\xbe\xde\x00\x01abcd" + b"\x02\x01payload"
    extended[0] |= 0x10
    assert parse_rtp(bytes(extended)).payload == b"\x02\x01payload"
    padded = bytearray(plain) + b"\x00\x00\x03"
    padded[0] |= 0x20
    assert parse_rtp(bytes(padded)).payload == b"\x02\x01payload"
    assert parse_rtp(b"") is None
    assert parse_rtp(b"\x00" * 12) is None  # not RTP version 2
    assert parse_rtp(bytes(extended[:14])) is None


def test_hevc_pictures_come_out_whole_and_decode():
    pictures = hevc_pictures()
    assert len(pictures) >= 6
    depacketizer, units = run("hevc", packets(pictures, hevc_payloads))
    assert depacketizer.lost == 0
    assert len(units) == len(pictures)
    assert units[0].keyframe and units[0].codec == "hevc"
    # The parser puts the parameter sets on every keyframe, in its own order
    for unit, picture in zip(units, pictures, strict=True):
        slices = [nal for nal in split_annexb(picture) if (nal[0] >> 1) & 63 < 32]
        assert [
            nal for nal in split_annexb(unit.data) if (nal[0] >> 1) & 63 < 32
        ] == slices
    assert decode(units) == len(pictures)


def test_hevc_without_aggregation_and_with_one_timestamp_for_a_burst():
    pictures = hevc_pictures()
    plain = packets(pictures, lambda picture: hevc_payloads(picture, False))
    _, units = run("hevc", plain)
    assert len(units) == len(pictures)
    # The camera's first pictures can share one timestamp and one marker
    burst = []
    seq = 100
    for index, picture in enumerate(pictures[:4]):
        parts = hevc_payloads(picture)
        last = index == 3
        burst += [
            rtp(part, seq + offset, 0, last and offset == len(parts) - 1)
            for offset, part in enumerate(parts)
        ]
        seq += len(parts)
    _, units = run("hevc", [burst])
    assert len(units) == 4 and units[0].keyframe
    assert decode(units) == 4


def test_lost_packet_drops_pictures_until_the_next_keyframe():
    pictures = hevc_pictures()
    groups = packets(pictures, hevc_payloads)
    whole = run("hevc", groups)[1]
    keys = [index for index, unit in enumerate(whole) if unit.keyframe]
    assert len(keys) >= 2, "the fixture needs two keyframes"
    victim = 1  # a picture between the first two keyframes
    assert victim < keys[1] and len(groups[victim]) >= 1
    depacketizer, units = run("hevc", groups, drop={(victim, 0)})
    assert depacketizer.lost == 1
    expected = [whole[0]] + whole[keys[1] :]
    assert [unit.data for unit in units] == [unit.data for unit in expected]
    assert decode(units) == len(units)


def test_lost_last_packet_of_a_picture_is_noticed_too():
    pictures = hevc_pictures()
    groups = packets(pictures, hevc_payloads)
    whole = run("hevc", groups)[1]
    keys = [index for index, unit in enumerate(whole) if unit.keyframe]
    last = len(groups[1]) - 1  # the packet with the marker
    _, units = run("hevc", groups, drop={(1, last)})
    # Picture 1 is gone, and what depended on it waits for the next keyframe
    assert [unit.data for unit in units] == [
        unit.data for unit in [whole[0]] + whole[keys[1] :]
    ]


def test_duplicates_are_ignored():
    pictures = hevc_pictures()
    groups = packets(pictures, hevc_payloads)
    doubled = [[data for data in group for _ in range(2)] for group in groups]
    depacketizer, units = run("hevc", doubled)
    assert depacketizer.lost == 0 and len(units) == len(pictures)


def test_joining_in_the_middle_waits_for_a_keyframe_but_keeps_parameter_sets():
    pictures = hevc_pictures()
    groups = packets(pictures, hevc_payloads)
    whole = run("hevc", groups)[1]
    keys = [index for index, unit in enumerate(whole) if unit.keyframe]
    _, units = run("hevc", groups[1:])
    assert [unit.data for unit in units] == [unit.data for unit in whole[keys[1] :]]
    # Parameter sets sent on their own, ahead of the keyframe, still arrive
    nals = split_annexb(pictures[0])
    sets = [nal for nal in nals if (nal[0] >> 1) & 63 >= 32]
    rest = [nal for nal in nals if (nal[0] >> 1) & 63 < 32]
    start = b"\x00\x00\x00\x01"
    apart = [
        b"".join(start + nal for nal in sets),
        b"".join(start + nal for nal in rest),
        *pictures[1:3],
    ]
    _, units = run("hevc", packets(apart, hevc_payloads))
    assert len(units) == 3 and units[0].keyframe
    assert decode(units) == 3


def test_h264_pictures_come_out_whole_and_decode():
    pictures = h264_pictures()
    groups = packets(pictures, h264_payloads)
    depacketizer, units = run("h264", groups)
    assert depacketizer.lost == 0
    assert len(units) == len(pictures)
    assert units[0].keyframe and units[0].codec == "h264"
    assert sum(unit.keyframe for unit in units) == 2
    assert decode(units) == len(pictures)
    _, after_loss = run("h264", groups, drop={(2, 0)})
    assert [unit.data for unit in after_loss] == [
        unit.data for unit in units[:2] + units[6:]
    ]


def test_rubbish_never_raises_and_oversized_pictures_are_dropped():
    depacketizer = Depacketizer("hevc")
    for seq, payload in enumerate(
        [b"", b"\x00", b"\x62\x01", b"\x62\x01\x00", b"\x60\x01\xff\xff\x00", b"\x64\x01"]
    ):
        packet = parse_rtp(rtp(payload, seq, 0, marker=True))
        assert depacketizer.push(packet) == []
    h264 = Depacketizer("h264")
    for seq, payload in enumerate([b"", b"\x1c", b"\x18\x00", b"\x18\xff\xff\x00", b"\x1d\x00"]):
        assert h264.push(parse_rtp(rtp(payload, seq, 0, marker=True))) == []
    # A fragment that never ends cannot grow without bound
    big = Depacketizer("hevc")
    head = bytes([49 << 1, 1])
    out = big.push(parse_rtp(rtp(head + bytes([0x80 | 19]) + b"x" * 1000, 0, 0)))
    for seq in range(1, 9000):
        out += big.push(parse_rtp(rtp(head + bytes([19]) + b"x" * 1000, seq, 0)))
    assert big._fragment is None and big._nals == []  # given up long before the end
    out += big.push(parse_rtp(rtp(head + bytes([0x40 | 19]) + b"x", 9000, 0, True)))
    assert out == []
    # Neither can a picture of countless tiny parts
    tiny = Depacketizer("hevc")
    out = []
    for seq in range(6000):
        out += tiny.push(parse_rtp(rtp(bytes([19 << 1, 1, 0x80]), seq, 0)))
        assert len(tiny._nals) <= 4096
    out += tiny.push(parse_rtp(rtp(bytes([19 << 1, 1, 0x80]), 6000, 0, True)))
    assert out == []


def _flat(groups):
    return [data for group in groups for data in group]


def _feed(codec, datas):
    depacketizer = Depacketizer(codec)
    out = []
    for data in datas:
        out += depacketizer.push(parse_rtp(data))
    return depacketizer, out


def _renumber(datas):
    """Give packets consecutive sequence numbers, as a sender that drops one does."""
    return [
        data[:2] + struct.pack(">H", (500 + index) & 0xFFFF) + data[4:]
        for index, data in enumerate(datas)
    ]


def test_picture_dropped_without_a_gap_takes_its_dependents_along():
    pictures = hevc_pictures()
    groups = packets(pictures, hevc_payloads)
    whole = run("hevc", groups)[1]
    keys = [index for index, unit in enumerate(whole) if unit.keyframe]
    # The camera abandons the first keyframe halfway and numbers on
    assert len(groups[0]) > 3, "the keyframe needs several fragments"
    cut = _renumber(groups[0][:-2] + _flat(groups[1:]))
    depacketizer, out = _feed("hevc", cut)
    assert depacketizer.lost == 0
    parser = AccessUnitParser()
    units = [unit for picture in out for unit in parser.feed(picture, 0.0)]
    assert [unit.data for unit in units] == [unit.data for unit in whole[keys[1] :]]


def test_marker_never_set_gives_each_picture_at_the_next_timestamp():
    pictures = hevc_pictures()
    groups = packets(pictures, hevc_payloads)
    plain = [data[:1] + bytes([data[1] & 0x7F]) + data[2:] for data in _flat(groups)]
    _, out = _feed("hevc", plain)
    assert len(out) == len(pictures) - 1  # the last one waits for a successor
    whole = _feed("hevc", _flat(groups))[1]
    assert out == whole[:-1]


def test_fragment_that_runs_into_the_next_timestamp_drops_both_pictures():
    pictures = hevc_pictures()
    groups = packets(pictures, lambda picture: hevc_payloads(picture, mtu=64))
    whole = run("hevc", groups)[1]
    keys = [index for index, unit in enumerate(whole) if unit.keyframe]
    assert len(groups[1]) > 1, "picture 1 must be sent in fragments"
    # Picture 1 loses its end; what follows keeps consecutive numbers
    cut = _renumber(groups[0] + groups[1][:-1] + _flat(groups[2:]))
    _, out = _feed("hevc", cut)
    parser = AccessUnitParser()
    units = [unit for picture in out for unit in parser.feed(picture, 0.0)]
    assert [unit.data for unit in units] == [
        unit.data for unit in [whole[0]] + whole[keys[1] :]
    ]


def test_pictures_ahead_of_a_keyframe_in_one_burst_are_left_out_after_a_loss():
    pictures = hevc_pictures()
    whole = run("hevc", packets(pictures, hevc_payloads))[1]
    keys = [index for index, unit in enumerate(whole) if unit.keyframe]
    second = keys[1]
    # After a loss: a dependent picture and the next keyframe, one timestamp
    burst = []
    seq = 100
    for picture in (pictures[second - 1], pictures[second]):
        for part in hevc_payloads(picture):
            burst.append(rtp(part, seq, 7))
            seq += 1
    burst[-1] = burst[-1][:1] + bytes([burst[-1][1] | 0x80]) + burst[-1][2:]
    depacketizer = Depacketizer("hevc")
    depacketizer._last_seq = 50  # so the first packet comes after a gap
    out = []
    for data in burst:
        out += depacketizer.push(parse_rtp(data))
    # The gap costs the burst its pictures: what was lost may be part of it
    assert out == [] and depacketizer.lost == 1
    # Without a gap but not in step yet, only the keyframe comes out
    fresh = Depacketizer("hevc")
    out = []
    for data in burst:
        out += fresh.push(parse_rtp(data))
    assert len(out) == 1
    kinds = [(nal[0] >> 1) & 63 for nal in split_annexb(out[0])]
    assert not any(kind < 16 for kind in kinds), kinds
    parser = AccessUnitParser()
    units = parser.feed(out[0], 0.0)
    assert len(units) == 1 and units[0].keyframe


def test_late_packets_and_unusual_structures():
    pictures = hevc_pictures()
    groups = packets(pictures, hevc_payloads)
    datas = _flat(groups)
    # An old packet that turns up again later is ignored
    late = datas[:10] + [datas[3]] + datas[10:]
    depacketizer, out = _feed("hevc", late)
    assert depacketizer.lost == 0 and len(out) == len(pictures)
    # A structure this code does not take apart costs the picture, and
    # what follows waits for a keyframe
    whole = run("hevc", groups)[1]
    keys = [index for index, unit in enumerate(whole) if unit.keyframe]
    paci = rtp(bytes([50 << 1, 1, 0, 0, 1, 2, 3]), 0, 0)
    odd = _renumber(groups[0] + [paci] + _flat(groups[1:]))
    # It shares picture 1's timestamp only if sent with it; give it that
    stamp = groups[1][0][4:8]
    odd[len(groups[0])] = odd[len(groups[0])][:4] + stamp + odd[len(groups[0])][8:]
    _, out = _feed("hevc", odd)
    parser = AccessUnitParser()
    units = [unit for picture in out for unit in parser.feed(picture, 0.0)]
    assert [unit.data for unit in units] == [
        unit.data for unit in [whole[0]] + whole[keys[1] :]
    ]
