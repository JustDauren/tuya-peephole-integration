"""Remux camera video into a temporary MP4 and publish it without clobbering."""

from __future__ import annotations

import io
import os
from fractions import Fraction
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, BinaryIO

if TYPE_CHECKING:
    import av
    from homeassistant.core import HomeAssistant

    from .preroll import AccessUnit

_CLOCK = 90_000
_TIME_BASE = Fraction(1, _CLOCK)


def is_clip_filename(value: str) -> bool:
    """Validate syntax on the event loop without consulting the filesystem."""
    path = Path(value)
    return (
        path.is_absolute()
        and path.suffix == ".mp4"
        and value.endswith(".mp4")
        and "\0" not in value
    )


def keyframe_is_whole(data: bytes, codec: str) -> bool:
    """Return False if a keyframe's data was cut short.

    Blocking: decodes one picture. A keyframe that lost its tail still
    passes as a keyframe and decodes without an error; the decoder leaves
    the missing rows empty, which shows as a green band (luma and chroma
    all zero) until the next keyframe. A camera picture never has such
    rows, so an empty last chroma row gives a cut keyframe away.
    """
    import av

    try:
        decoder = av.CodecContext.create(codec, "r")
        frames = decoder.decode(av.Packet(data))
        frames += decoder.decode(None)
    except av.FFmpegError:
        return False
    if not frames:
        return False
    frame = frames[0]
    if len(frame.planes) < 3 or frame.format.components[1].bits != 8:
        return True  # not a layout this check understands
    for plane in frame.planes[1:3]:
        row = (plane.height - 1) * plane.line_size
        if any(memoryview(plane)[row : row + plane.width]):
            return True
    return False


class Mp4Writer:
    """One video-only recording. Run each operation serially in the executor."""

    def __init__(self, hass: HomeAssistant, filename: str) -> None:
        """Set up a writer without touching the filesystem."""
        self._hass = hass
        self._filename = filename
        self._temp: BinaryIO | None = None
        self._container: av.container.OutputContainer | None = None
        self._stream: av.VideoStream | None = None
        self._pending: av.Packet | None = None
        self._start = 0.0

    def prepare(self) -> None:
        """Check the destination before creating even its parent directory."""
        path = Path(self._filename)
        if not is_clip_filename(self._filename):
            raise ValueError("Expected an absolute filename ending in .mp4")
        if not self._hass.config.is_allowed_path(self._filename):
            raise PermissionError("Clip path is outside the allowed directories")
        if os.path.lexists(path):
            raise FileExistsError("Clip path already exists")

        # Resolve before mkdir to avoid creating stray directories through '..'.
        self._path = path.parent.resolve() / path.name
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # Keep the exclusive file descriptor open throughout both MP4 passes.
        # Faststart also reopens the temporary name for reading at close().
        self._temp = NamedTemporaryFile(  # noqa: SIM115 - closed by finish or abort
            dir=self._path.parent, prefix=".clip-", suffix=".tmp", buffering=0
        )

    def _open(self, first: AccessUnit) -> None:
        """Get dimensions and codec headers without decoding the first picture."""
        import av

        if self._temp is None or not first.keyframe:
            raise ValueError("Clip must start with a key frame")
        # avformat_find_stream_info otherwise decodes a frame during probing.
        with av.open(
            io.BytesIO(first.data),
            format=first.codec,
            options={"skip_frame": "all", "threads": "1"},
        ) as probe:
            template = probe.streams.video[0]
            if not (template.width and template.height and template.extradata):
                raise ValueError("Missing video parameters in key frame")
            self._container = av.open(
                self._temp, "w", format="mp4", options={"movflags": "+faststart"}
            )
            self._stream = self._container.add_stream_from_template(
                template, opaque=True
            )
        self._stream.time_base = _TIME_BASE
        if first.codec == "hevc":
            self._stream.codec_tag = "hvc1"
        self._start = first.time

    def _flush_until(self, end_time: float) -> int:
        """Hold just one packet to set its duration, including any video gap."""
        packet, self._pending = self._pending, None
        if packet is None:
            return 0
        # RTP timestamps can freeze for seconds and reset on reconnect. Use
        # monotonic arrival time and give burst pictures at least one tick.
        end_pts = max(packet.pts + 1, round((end_time - self._start) * _CLOCK))
        packet.duration = end_pts - packet.pts
        self._container.mux(packet)
        return end_pts

    def write(self, units: list[AccessUnit]) -> None:
        """Mux a batch of consecutive access units from the same configuration."""
        import av

        for unit in units:
            if self._container is None:
                self._open(unit)
            pts = self._flush_until(unit.time)
            packet = av.Packet(unit.data)
            packet.pts = packet.dts = pts
            packet.time_base = _TIME_BASE
            packet.is_keyframe = unit.keyframe
            packet.stream = self._stream
            self._pending = packet

    def restart(self) -> None:
        """Throw away what was written and begin again with the next write."""
        container, self._container = self._container, None
        self._stream = self._pending = None
        try:
            if container is not None:
                container.close()
        finally:
            if self._temp is not None:
                self._temp.seek(0)
                self._temp.truncate()

    def finish(self, end_time: float) -> int:
        """Finalize, publish and return the file size in bytes."""
        if self._pending is None or self._container is None or self._temp is None:
            raise ValueError("No video to save")
        self._flush_until(end_time)
        self._container.close()
        self._container = None
        size = os.fstat(self._temp.fileno()).st_size
        # A same-directory hard link atomically publishes a complete file.
        # Unlike rename() on POSIX it fails if another writer won the race.
        os.link(self._temp.name, self._path)
        self._temp.close()  # unlinks only the temporary name
        return size

    def abort(self) -> None:
        """Discard a partial recording. Safe after finish or a failed prepare."""
        container, self._container = self._container, None
        self._pending = None
        try:
            if container is not None:
                container.close()
        finally:
            if self._temp is not None:
                self._temp.close()
