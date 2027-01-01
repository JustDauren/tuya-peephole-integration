"""Receive encoded camera pictures and optionally pass them to aiortc's decoder."""

from __future__ import annotations

import asyncio
import logging
import queue
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .preroll import AccessUnit, AccessUnitParser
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


class LiveSession(ServerWebRTCSession):
    """WebRTC session that keeps only the newest requested decoded frame."""

    _label = "Live view"

    def __init__(
        self, coordinator: TuyaPeepholeCoordinator, use_relays: bool = False
    ) -> None:
        """Initialize the session."""
        super().__init__(coordinator, use_relays)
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
        self._tap = _DecoderQueue(self.on_unit)
        self._tap.set_decoding(self._decoding)
        setattr(receiver, attr, self._tap)

    @property
    def decoding(self) -> bool:
        """Whether a viewer needs pictures."""
        return self._decoding

    @decoding.setter
    def decoding(self, enabled: bool) -> None:
        self._decoding = enabled
        if self._tap is not None:
            self._tap.set_decoding(enabled)
        if not enabled:
            self._frame = None
            self.decoded = 0

    @property
    def ended(self) -> bool:
        """Return True once no more frames will come."""
        return self._track_ended or self._stopped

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
        if self._tap is not None:
            self._tap.put(None)
        if self._reader_task is not None and not self._reader_task.done():
            self._reader_task.cancel()
            await asyncio.wait({self._reader_task})
