"""Receive encoded camera pictures and optionally pass them to aiortc's decoder."""

from __future__ import annotations

import asyncio
import logging
import queue
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .preroll import AccessUnit, AccessUnitParser
from .rtp_video import Depacketizer, parse_rtp
from .webrtc_session import ServerWebRTCSession

if TYPE_CHECKING:
    from .coordinator import TuyaPeepholeCoordinator

_LOGGER = logging.getLogger(__name__)


class _DecoderQueue:
    """Per-receiver tap between aiortc's jitter buffer and decoder thread.

    aiortc 1.18 checks for packet loss and keyframes *before* calling put on
    the event loop. Only get runs in the decoder thread. While idle that
    thread sleeps in get, so the unbounded RemoteStreamTrack stays empty.
    """

    def __init__(self, sink: Callable[[AccessUnit], None]) -> None:
        self._sink = sink
        self._parser = AccessUnitParser()
        self._frames: queue.Queue = queue.Queue(maxsize=16)
        self._decoding = False
        self._need_key = True
        self._closed = False

    def set_decoding(self, enabled: bool) -> None:
        """Drop any pending decode work as soon as the last viewer leaves."""
        self._decoding = enabled
        if not enabled and not self._closed:
            self._need_key = True
            while True:
                try:
                    self._frames.get_nowait()
                except queue.Empty:
                    break

    def put(self, item: Any) -> None:
        """Route pictures synchronously. Never block the event loop."""
        if self._closed:
            return
        if item is None:
            # aiortc joins the worker immediately after sending this sentinel.
            self.set_decoding(False)
            self._closed = True
            self._frames.put_nowait(None)
            return
        codec, frame = item
        now = asyncio.get_running_loop().time()
        for unit in self._parser.feed(frame.data, now):
            self._sink(unit)
            if not self._decoding or (self._need_key and not unit.keyframe):
                continue
            # A viewer can join between keyframes. Supply the cached parameter
            # sets even if the camera sent them only once at startup.
            picture = type(frame)(data=unit.data, timestamp=frame.timestamp)
            try:
                self._frames.put_nowait((codec, picture))
                self._need_key = False
            except queue.Full:
                # A slow decoder must not stall the recorder or receive a
                # sequence of dependent pictures with one missing.
                self._need_key = True

    def get(self) -> Any:
        """Wait for decoder input or aiortc's stop sentinel."""
        return self._frames.get()


class _PictureDecoder:
    """Decode pictures for a viewer in a thread of its own.

    Video that comes over the data channel never passes aiortc's receiver,
    so its decoder thread is not there to use.
    """

    def __init__(self, deliver: Callable[[Any], None]) -> None:
        self._deliver = deliver
        self._loop = asyncio.get_running_loop()
        self._units: queue.Queue = queue.Queue(maxsize=16)
        self._thread: threading.Thread | None = None
        self._need_key = True
        self._closed = False

    def feed(self, unit: AccessUnit) -> None:
        """Queue one picture. Never blocks the event loop."""
        if self._closed or (self._need_key and not unit.keyframe):
            return
        if self._thread is None:
            self._thread = threading.Thread(
                target=self._run, name="tuya_peephole_decoder", daemon=True
            )
            self._thread.start()
        try:
            self._units.put_nowait(unit)
            self._need_key = False
        except queue.Full:
            # A slow decoder must not get dependent pictures with one missing
            self._need_key = True

    def reset(self) -> None:
        """Drop pending work as soon as the last viewer leaves."""
        if self._closed:
            return  # the queue may hold the word that ends the thread
        self._need_key = True
        while True:
            try:
                self._units.get_nowait()
            except queue.Empty:
                break

    def close(self) -> None:
        """End the thread."""
        if self._closed:
            return
        self.reset()
        self._closed = True
        if self._thread is not None:
            self._units.put(None)

    def _run(self) -> None:
        import av  # only needed once a viewer watches

        context: Any = None
        codec = None
        while True:
            unit = self._units.get()
            if unit is None:
                return
            if context is None or unit.codec != codec:
                if not unit.keyframe:
                    continue
                try:
                    context = av.CodecContext.create(unit.codec, "r")
                except Exception:  # noqa: BLE001 - no decoder for this codec
                    return
                codec = unit.codec
            try:
                frames = context.decode(av.Packet(unit.data))
            except Exception:  # noqa: BLE001 - start over at the next keyframe
                context = None
                continue
            for frame in frames:
                try:
                    self._loop.call_soon_threadsafe(self._deliver, frame)
                except RuntimeError:  # the event loop is gone
                    return


def _discard(unit: AccessUnit) -> None:
    """Sink for a track that is not the source of the video."""


class LiveSession(ServerWebRTCSession):
    """WebRTC session that keeps only the newest requested decoded frame."""

    _label = "Live view"

    def __init__(
        self,
        coordinator: TuyaPeepholeCoordinator,
        use_relays: bool = False,
        datachannel: bool = False,
    ) -> None:
        """Initialize the session."""
        super().__init__(coordinator, use_relays, datachannel)
        self._depacketizer: Depacketizer | None = None
        self._channel_parser = AccessUnitParser()
        self._decoder: _PictureDecoder | None = None
        self.on_unit: Callable[[AccessUnit], None] = coordinator.live_stream.on_unit
        self._tap: _DecoderQueue | None = None
        self._decoding = False
        self._frame: Any = None  # av.VideoFrame
        self.decoded = 0
        self._wakeup = asyncio.Event()
        self._track_ended = False
        self._reader_task: asyncio.Task[None] | None = None

    def _setup_video_receiver(self, receiver: Any) -> None:
        """Install the tap before the worker binds its input queue."""
        attr = "_RTCRtpReceiver__decoder_queue"
        if getattr(receiver, attr, None) is None:
            raise RuntimeError("Unsupported aiortc decoder queue")
        # With the data channel the track is not the source. What it may
        # still carry is counted in the report and never recorded twice.
        self._tap = _DecoderQueue(_discard if self.datachannel else self.on_unit)
        self._tap.set_decoding(self._decoding and not self.datachannel)
        setattr(receiver, attr, self._tap)

    @property
    def decoding(self) -> bool:
        """Whether a viewer needs pictures."""
        return self._decoding

    @decoding.setter
    def decoding(self, enabled: bool) -> None:
        self._decoding = enabled
        if self._tap is not None:
            self._tap.set_decoding(enabled and not self.datachannel)
        if not enabled:
            if self._decoder is not None:
                self._decoder.reset()
            self._frame = None
            self.decoded = 0

    @property
    def ended(self) -> bool:
        """Return True once no more frames will come."""
        if self._stopped or self.hung_up or self.channel_closed:
            return True
        return self._track_ended and not self.datachannel

    def _on_remote_end(self) -> None:
        """Let the owner notice at once that the camera ended the call."""
        self._wakeup.set()

    def _on_channel_video(self, data: bytes) -> None:
        """Turn the data channel's RTP packets into pictures."""
        self._coordinator.live_stream.on_packet()
        packet = parse_rtp(data)
        if packet is None:
            return
        if self._depacketizer is None:
            self._depacketizer = Depacketizer(
                "h264" if self.channel_codec == "h264" else "hevc"
            )
        now = asyncio.get_running_loop().time()
        for picture in self._depacketizer.push(packet):
            for unit in self._channel_parser.feed(picture, now):
                self.on_unit(unit)
                if self._decoding:
                    if self._decoder is None:
                        self._decoder = _PictureDecoder(self._on_decoded)
                    self._decoder.feed(unit)

    def _on_decoded(self, frame: Any) -> None:
        if not self._decoding or self._stopped:
            return  # a decode already in flight when the viewer left
        self._frame = frame
        self.decoded += 1
        self._wakeup.set()

    async def _async_on_video_track(self, track: Any) -> None:
        """Start reading decoded frames from the camera's video track."""
        self._reader_task = asyncio.get_running_loop().create_task(
            self._async_read_frames(track)
        )

    async def _async_read_frames(self, track: Any) -> None:
        """Keep the newest frame."""
        try:
            while True:
                frame = await track.recv()
                if self._tap is not None and not self.decoding:
                    continue  # a decode already in flight when the viewer left
                self._frame = frame
                self.decoded += 1
                self._wakeup.set()
        except Exception:
            # MediaStreamError when the track ends, or a decode error
            _LOGGER.debug("Live view frame reader stopped", exc_info=True)
        finally:
            self._track_ended = True
            self._wakeup.set()

    async def async_next_frame(self, timeout: float) -> Any:
        """Return the newest unseen frame, or None if none came in time."""
        try:
            await asyncio.wait_for(self._wakeup.wait(), timeout)
        except TimeoutError:
            return None
        self._wakeup.clear()
        frame, self._frame = self._frame, None
        return frame

    async def _async_close_media(self) -> None:
        """Stop reading frames."""
        if self._decoder is not None:
            self._decoder.close()
        if self._tap is not None:
            self._tap.put(None)
        if self._reader_task is not None and not self._reader_task.done():
            self._reader_task.cancel()
            await asyncio.wait({self._reader_task})
