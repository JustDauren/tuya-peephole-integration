"""Rebuild pictures from the RTP packets a camera sends over its data channel.

When the offer sets ``datachannel_enable`` and opens a channel named
"fmp4Stream", a Tuya camera sends its video as ordinary RTP packets (H.265
per RFC 7798, or H.264 per RFC 6184) inside data channel messages, the way
go2rtc's Tuya source receives H.265 cameras. This module turns those
packets into Annex-B pictures. It imports neither Home Assistant nor aiortc.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

_START = b"\x00\x00\x00\x01"
_SEQ_HALF = 0x8000  # sequence numbers further "behind" are old duplicates
_MAX_PICTURE = 8 * 1024 * 1024
_MAX_NALS = 4096  # in one picture, or in the pictures under one timestamp

# H.265 payload structures (RFC 7798) and H.264 ones (RFC 6184)
_HEVC_AP, _HEVC_FU, _HEVC_PACI = 48, 49, 50
_H264_STAP_A, _H264_FU_A = 24, 28


@dataclass(frozen=True, slots=True)
class RtpPacket:
    """The RTP header fields the depacketizer needs, and the payload."""

    marker: bool
    sequence_number: int
    timestamp: int
    ssrc: int
    payload: bytes


def parse_rtp(data: bytes) -> RtpPacket | None:
    """Parse an RTP packet. None if it is malformed."""
    if len(data) < 12 or data[0] >> 6 != 2:
        return None
    offset = 12 + 4 * (data[0] & 0x0F)
    if data[0] & 0x10:  # header extension
        if len(data) < offset + 4:
            return None
        (words,) = struct.unpack_from(">H", data, offset + 2)
        offset += 4 + 4 * words
    end = len(data)
    if data[0] & 0x20 and end > offset:  # padding
        end -= data[-1]
    if end < offset:
        return None
    sequence_number, timestamp, ssrc = struct.unpack_from(">HII", data, 2)
    return RtpPacket(
        marker=bool(data[1] & 0x80),
        sequence_number=sequence_number,
        timestamp=timestamp,
        ssrc=ssrc,
        payload=bytes(data[offset:end]),
    )


class Depacketizer:
    """Pictures from RTP packets of one video stream.

    A picture ends with the marker bit or when the timestamp changes. The
    camera can put several pictures under one timestamp; the caller's
    parser splits those. After a missing packet, or a picture dropped for
    any other reason, nothing is passed on until the next keyframe, so a
    decoder or a clip never gets a picture whose references are gone.
    Parameter sets that arrive on their own pass before that.
    """

    def __init__(self, codec: str) -> None:
        """Expect H.265 packets unless codec is "h264"."""
        self._hevc = codec != "h264"
        self._nals: list[bytes] = []
        self._size = 0
        self._fragment: bytearray | None = None
        self._timestamp: int | None = None
        self._broken = False
        self._synced = False
        self._last_seq: int | None = None
        self.lost = 0  # gaps in the sequence numbers

    def push(self, packet: RtpPacket) -> list[bytes]:
        """Take one packet and return the pictures it completed."""
        gap = False
        if self._last_seq is not None:
            delta = (packet.sequence_number - self._last_seq) & 0xFFFF
            if delta == 0 or delta >= _SEQ_HALF:
                return []
            if delta != 1:
                gap = True
                self.lost += 1
                self._synced = False
        self._last_seq = packet.sequence_number

        pictures: list[bytes] = []
        if self._timestamp is not None and packet.timestamp != self._timestamp:
            pictures += self._flush(gap)
        if gap:
            # What was lost can belong to the picture this packet is part of
            self._broken = True
            self._fragment = None
        self._timestamp = packet.timestamp
        self._add(packet.payload)
        if packet.marker:
            pictures += self._flush(False)
        return pictures

    def _keep(self, nal: bytes) -> None:
        self._size += len(nal)
        if self._size > _MAX_PICTURE or len(self._nals) >= _MAX_NALS:
            self._broken = True
            self._nals = []
        elif not self._broken:
            self._nals.append(nal)

    def _add(self, payload: bytes) -> None:
        if self._hevc:
            self._add_hevc(payload)
        else:
            self._add_h264(payload)

    def _add_hevc(self, payload: bytes) -> None:
        if len(payload) < 3:
            return
        kind = (payload[0] >> 1) & 0x3F
        if kind == _HEVC_AP:
            self._add_aggregate(payload, 2)
        elif kind == _HEVC_FU:
            header = payload[2]
            if header & 0x80:  # first fragment
                self._fragment = bytearray(
                    [(payload[0] & 0x81) | ((header & 0x3F) << 1), payload[1]]
                )
            elif self._fragment is None:
                self._broken = True  # a fragment without its beginning
                return
            self._extend(payload[3:], bool(header & 0x40))
        elif kind == _HEVC_PACI:
            self._broken = True  # a structure this camera is not known to use
        else:
            self._keep(payload)

    def _add_h264(self, payload: bytes) -> None:
        if len(payload) < 2:
            return
        kind = payload[0] & 0x1F
        if kind == _H264_STAP_A:
            self._add_aggregate(payload, 1)
        elif kind == _H264_FU_A:
            header = payload[1]
            if header & 0x80:
                self._fragment = bytearray([(payload[0] & 0xE0) | (header & 0x1F)])
            elif self._fragment is None:
                self._broken = True
                return
            self._extend(payload[2:], bool(header & 0x40))
        elif 1 <= kind <= 23:
            self._keep(payload)
        else:
            self._broken = True  # a structure this camera is not known to use

    def _add_aggregate(self, payload: bytes, pos: int) -> None:
        while pos + 2 <= len(payload):
            (size,) = struct.unpack_from(">H", payload, pos)
            pos += 2
            if size == 0 or pos + size > len(payload):
                self._broken = True
                return
            self._keep(payload[pos : pos + size])
            pos += size

    def _extend(self, data: bytes, last: bool) -> None:
        fragment = self._fragment
        if fragment is None:
            return
        fragment += data
        if len(fragment) > _MAX_PICTURE:
            self._fragment = None
            self._broken = True
        elif last:
            self._fragment = None
            self._keep(bytes(fragment))

    def _kind(self, nal: bytes) -> int:
        return (nal[0] >> 1) & 0x3F if self._hevc else nal[0] & 0x1F

    def _flush(self, gap: bool) -> list[bytes]:
        nals, self._nals = self._nals, []
        broken = gap or self._broken or self._fragment is not None
        self._broken = False
        self._fragment = None
        self._size = 0
        self._timestamp = None
        if broken:
            # Whatever was dropped, the pictures after it may depend on it
            self._synced = False
            return []
        if not nals:
            return []
        kinds = [self._kind(nal) for nal in nals]
        if self._hevc:
            slices = [kind < 32 for kind in kinds]
            keys = [16 <= kind <= 21 for kind in kinds]
        else:
            slices = [1 <= kind <= 5 for kind in kinds]
            keys = [kind == 5 for kind in kinds]
        if any(keys):
            if not self._synced:
                # Pictures ahead of the keyframe under the same timestamp
                # depend on what was lost. Keep the keyframe's own headers.
                first = keys.index(True)
                while first and not slices[first - 1]:
                    first -= 1
                nals = nals[first:]
            self._synced = True
        elif any(slices) and not self._synced:
            return []
        return [b"".join(_START + nal for nal in nals)]
