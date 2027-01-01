"""Assemble independently decodable GOPs and retain bounded encoded history."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from .webrtc_session import split_annexb, split_hevc_access_units

_START = b"\x00\x00\x00\x01"
_HEVC_SETS = (32, 33, 34)  # VPS, SPS, PPS
_H264_SETS = (7, 8)
_MAX_PARAMETER_BYTES = 64 * 1024
_MAX_BURST_BYTES = 8 * 1024 * 1024
_MAX_UNITS = 8192  # bound Python object overhead even for tiny pictures
_MAX_AGE = 300  # no clip can use an older keyframe, even with a stuck GOP
# A pause this long between two GOPs (a reconnect, not just the wait for a
# keyframe after a lost packet) separates them for good.
_MAX_PAUSE = 15


@dataclass(frozen=True, slots=True)
class AccessUnit:
    """One Annex-B picture, timed by monotonic arrival (RTP can stand still)."""

    data: bytes = field(repr=False)
    time: float
    keyframe: bool
    codec: str
    config: tuple[bytes, ...] = field(repr=False)


class AccessUnitParser:
    """Keep the camera's parameter sets for the lifetime of one connection."""

    def __init__(self) -> None:
        self._codec: str | None = None
        self._sets: dict[int, bytes] = {}
        self._config: tuple[bytes, ...] = ()

    def feed(self, data: bytes, now: float) -> list[AccessUnit]:
        """Split HEVC bursts. Real H.264 has one picture per RTP frame."""
        if len(data) > _MAX_BURST_BYTES:
            self._config = ()
            return []
        if self._codec is None:
            nals = split_annexb(data)
            if any(nal.startswith(b"\x40\x01") for nal in nals):
                self._codec = "hevc"
            elif any(nal[0] & 31 == 7 for nal in nals):
                self._codec = "h264"
            else:
                return []
        units = split_hevc_access_units(data) if self._codec == "hevc" else [data]
        pictures = []
        size = 0
        for unit in units:
            picture = self._picture(unit, now, self._codec)
            if picture is None:
                continue
            # Repeating cached sets can amplify a corrupt burst of tiny IDRs.
            size += len(picture.data)
            if size > _MAX_BURST_BYTES or len(pictures) >= _MAX_UNITS:
                self._config = ()
                return []
            pictures.append(picture)
        return pictures

    def _picture(self, data: bytes, now: float, codec: str) -> AccessUnit | None:
        hevc = codec == "hevc"
        required = _HEVC_SETS if hevc else _H264_SETS
        payload = []
        keyframe = None
        for nal in split_annexb(data):
            if nal[0] & 0x80 or (hevc and (len(nal) < 2 or not nal[1] & 7)):
                self._config = ()  # forbidden bit or zero temporal_id_plus1
                return None
            kind = (nal[0] >> 1) & 63 if hevc else nal[0] & 31
            if kind in required:
                if len(nal) > _MAX_PARAMETER_BYTES or len(nal) <= (2 if hevc else 1):
                    self._sets.clear()
                    self._config = ()
                    return None
                if self._sets.get(kind) != nal:
                    self._sets[kind] = nal
                    self._config = ()  # wait for random access after a change
                continue
            if kind == (35 if hevc else 9):  # access unit delimiter
                continue
            payload.append(nal)
            if keyframe is None and (kind < 32 if hevc else 1 <= kind <= 5):
                # A continuation slice alone cannot start a picture. HEVC's
                # first_slice_segment_in_pic_flag and H.264's first_mb_in_slice
                # of zero both start with a one bit.
                header = 2 if hevc else 1
                if len(nal) <= header or not nal[header] & 0x80:
                    self._config = ()
                    return None
                keyframe = 16 <= kind <= 21 if hevc else kind == 5

        if keyframe is None:
            return None  # parameter sets alone, no picture
        if keyframe and len(self._sets) == len(required):
            # Some cameras only send the sets once. Include them exactly once
            # on every random access picture so a clip can start at any GOP.
            self._config = tuple(self._sets[kind] for kind in required)
            data = b"".join(_START + nal for nal in (*self._config, *payload))
        if not self._config:
            return None
        return AccessUnit(data, now, keyframe, codec, self._config)


class Preroll:
    """Keep the GOP spanning the cutoff, subject to hard memory bounds."""

    def __init__(self, seconds: int = 15, max_bytes: int = 48 * 1024 * 1024) -> None:
        self._seconds = seconds
        self._max_bytes = max_bytes
        self._gops: deque[list[AccessUnit]] = deque()
        self.clear()

    def clear(self) -> None:
        """Discard all history, e.g. on disconnect."""
        self._gops.clear()
        self._bytes = self._count = 0

    def resize(self, seconds: int) -> None:
        """Apply a changed retention time immediately."""
        self._seconds = seconds
        self._trim()

    def append(self, unit: AccessUnit) -> None:
        """Discard undecodable prefixes, including tails of oversized GOPs."""
        if not self._seconds:
            return
        if self._gops:
            last = self._gops[-1][-1]
            if last.codec != unit.codec or last.config != unit.config:
                self.clear()
        if unit.keyframe:
            self._gops.append([])
        elif not self._gops:
            return
        self._gops[-1].append(unit)
        self._count += 1
        self._bytes += len(unit.data)
        self._trim()

    def _trim(self) -> None:
        if not self._seconds:
            self.clear()
            return
        if not self._gops:
            return
        now = self._gops[-1][-1].time
        while self._gops and (
            self._bytes > self._max_bytes
            or self._count > _MAX_UNITS
            or now - self._gops[0][0].time >= _MAX_AGE
            or (len(self._gops) > 1 and self._gops[1][0].time <= now - self._seconds)
            # Ended before a pause (reconnect, lost packet) longer than the ring
            or (len(self._gops) > 1 and self._gops[0][-1].time < now - self._seconds)
        ):
            dropped = self._gops.popleft()
            self._count -= len(dropped)
            self._bytes -= sum(len(unit.data) for unit in dropped)

    def snapshot(self, since: float) -> list[AccessUnit]:
        """Start at the last keyframe at or before since, or the oldest left.

        The stream can pause between two GOPs. After a long pause (a
        reconnect), a GOP that ended before since is left out: it would add
        minutes-old pictures and a still as long as the pause. The newest
        GOP is always kept: whether it is still current is for the caller
        to judge.
        """
        gops = self._gops
        start = 0
        for index, gop in enumerate(gops):
            if gop[0].time > since:
                break
            start = index
        if (
            start + 1 < len(gops)
            and gops[start][-1].time < since
            and gops[start + 1][0].time - gops[start][-1].time > _MAX_PAUSE
        ):
            start += 1
        return [unit for gop in list(gops)[start:] for unit in gop]
