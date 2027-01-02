"""On-demand snapshot by grabbing one frame from the camera's WebRTC stream.

The Tuya web portal (protect-*.ismartlife.me) has no snapshot endpoint, and
its message center returns no alert thumbnails for these cameras. The live
WebRTC stream is the only image source, so a snapshot opens a short
server-side session, decodes a frame, encodes it to JPEG, and disconnects.
"""

from __future__ import annotations

import asyncio
import io
import logging
import time
from typing import TYPE_CHECKING, Any

from .const import (
    SNAPSHOT_ATTEMPTS,
    SNAPSHOT_NO_FRAME_TIMEOUT,
    SNAPSHOT_RELAY_SILENCE_TIMEOUT,
    SNAPSHOT_SILENCE_TIMEOUT,
    SNAPSHOT_SKIP_FRAMES,
    SNAPSHOT_STALL_TIMEOUT,
    WAKE_HEAD_START,
)
from .webrtc_session import AIORTC_AVAILABLE, ServerWebRTCSession

if TYPE_CHECKING:
    from .coordinator import TuyaPeepholeCoordinator

_LOGGER = logging.getLogger(__name__)


class SnapshotSession(ServerWebRTCSession):
    """WebRTC session that keeps a single decoded video frame."""

    _label = "Snapshot"

    def __init__(
        self, coordinator: TuyaPeepholeCoordinator, use_relays: bool = False
    ) -> None:
        """Initialize the snapshot session."""
        super().__init__(coordinator, use_relays)
        self._frame_ready = asyncio.Event()
        self._latest_frame: Any = None  # av.VideoFrame
        self._reader_task: asyncio.Task[None] | None = None
        self._first_decoded: float | None = None  # loop time
        self.report_extra = self._picture_text

    def _picture_text(self) -> str:
        """Tell a decoder that was late from a camera that sent nothing."""
        if self._first_decoded is None:
            return "no picture decoded"
        began = self._first_decoded if self._began is None else self._began
        return f"first picture decoded after {self._first_decoded - began:.1f} s"

    async def _async_on_video_track(self, track: Any) -> None:
        """Start reading decoded frames from the camera's video track."""
        self._reader_task = asyncio.get_running_loop().create_task(
            self._async_read_frames(track)
        )

    async def _async_read_frames(self, track: Any) -> None:
        """Keep the newest frame; signal once the stream has settled.

        The first decoded frames after connecting can be grey or partially
        drawn while the decoder catches up, so a few are skipped.

        A lost packet stops the decoder until the next keyframe, which can be
        12 s away. The frames decoded before the gap are intact, so once no
        new one arrives for SNAPSHOT_STALL_TIMEOUT the newest is used.
        """
        count = 0
        try:
            while True:
                try:
                    frame = await asyncio.wait_for(
                        track.recv(),
                        None
                        if self._latest_frame is None
                        else SNAPSHOT_STALL_TIMEOUT,
                    )
                except TimeoutError:
                    _LOGGER.debug(
                        "Snapshot: stream stalled after %d frames", count
                    )
                    return  # the finally block signals the newest frame
                self._latest_frame = frame
                if self._first_decoded is None:
                    self._first_decoded = asyncio.get_running_loop().time()
                    # A session with video, whatever becomes of the snapshot
                    self._coordinator.live_stream.note_other_video()
                count += 1
                if count > SNAPSHOT_SKIP_FRAMES:
                    self._frame_ready.set()
                    return
        except asyncio.CancelledError:
            raise
        except Exception:
            # MediaStreamError when the track ends, or a decode error
            _LOGGER.debug("Snapshot frame reader stopped", exc_info=True)
        finally:
            # Also without a frame: the stream is over, so stop waiting
            self._frame_ready.set()

    async def async_wait_frame(
        self, timeout: float = SNAPSHOT_NO_FRAME_TIMEOUT
    ) -> Any:
        """Wait for a settled frame and return it.

        Gives up after `timeout` seconds, or earlier once no packets arrive
        any more or the stream ends. Returns the newest frame then, if any.
        """
        silence = (
            SNAPSHOT_RELAY_SILENCE_TIMEOUT
            if self.use_relays
            else SNAPSHOT_SILENCE_TIMEOUT
        )
        loop = asyncio.get_running_loop()
        packets, last_packet = 0, loop.time()
        deadline = last_packet + timeout
        while not self._stopped:
            now = loop.time()
            if now >= deadline or now - last_packet >= silence:
                _LOGGER.debug(
                    "Snapshot: giving up on the stream (%d video packets, "
                    "have frame: %s)",
                    packets,
                    self._latest_frame is not None,
                )
                break
            try:
                await asyncio.wait_for(
                    self._frame_ready.wait(), min(1, deadline - now)
                )
                break
            except TimeoutError:
                count = await self.async_video_packets()
                if count != packets:
                    packets, last_packet = count, loop.time()
        return self._latest_frame

    async def _async_close_media(self) -> None:
        """Stop reading frames."""
        if self._reader_task is not None and not self._reader_task.done():
            self._reader_task.cancel()
            try:
                await self._reader_task
            except asyncio.CancelledError:
                pass


def frame_to_jpeg(frame: Any) -> bytes:
    """Encode a decoded av.VideoFrame as JPEG (blocking, run in executor)."""
    image = frame.to_image()
    buf = io.BytesIO()
    image.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


# A JPEG that takes this long is worth a line in the log
SLOW_JPEG = 1.0


def _timed_jpeg(frame: Any) -> tuple[bytes, float]:
    """frame_to_jpeg(), and the seconds it took in its own thread."""
    began = time.monotonic()
    image = frame_to_jpeg(frame)
    return image, time.monotonic() - began


async def async_capture_snapshot(
    coordinator: TuyaPeepholeCoordinator,
) -> bytes | None:
    """Return a fresh picture from the camera as JPEG.

    Takes it from the live view if that is running, since the camera serves
    only one stream at a time, and otherwise opens a stream of its own.

    Returns None if aiortc is missing, the camera does not answer, or no
    frame arrives on any of SNAPSHOT_ATTEMPTS streams.
    """
    if not AIORTC_AVAILABLE:
        _LOGGER.error("aiortc is not installed -- cannot capture snapshot")
        return None

    live = coordinator.live_stream
    by_channel = live.prefers_channel
    if live.active or live.persistent or by_channel:
        image = None
        with live.open(fresh=True) as viewer:
            # Skips the first pictures of a new stream, like SnapshotSession
            timeout = SNAPSHOT_NO_FRAME_TIMEOUT
            while image is None or not live.settled:
                try:
                    newer = await asyncio.wait_for(
                        viewer.async_next_jpeg(), timeout
                    )
                except TimeoutError:
                    break
                if newer is None:
                    break
                image, timeout = newer, SNAPSHOT_STALL_TIMEOUT
        if image is not None:
            _LOGGER.debug("Snapshot taken from the live view")
            return image
        if live.persistent or by_channel:
            # A late keyframe or wake must not cause us to tear down an
            # active clip or block forever behind an always-on camera lock.
            # And a session of our own would ask this camera the way that
            # gives no video.
            return None
        # No await before taking the lock: a viewer that reconnects must queue
        # behind this snapshot
        live.stop()

    async with coordinator.camera_lock:
        return await _async_capture_from_stream(coordinator)


async def _async_capture_from_stream(
    coordinator: TuyaPeepholeCoordinator,
) -> bytes | None:
    """Wake the camera and grab one frame over a WebRTC session of its own."""
    # Same flow as the official app's live view: always send the CRC32 wake
    # before an offer, and use fresh WebRTC config because auth tokens expire.
    # The offer does not wait for the camera to confirm the wake (see
    # WAKE_HEAD_START): the wake packets keep going alongside the stream.
    wake = asyncio.create_task(coordinator.async_wake_camera(force=True))
    frame = None
    try:
        await asyncio.wait({wake}, timeout=WAKE_HEAD_START)
        await coordinator.async_prepare_webrtc_config()
        use_relays = False
        for attempt in range(1, SNAPSHOT_ATTEMPTS + 1):
            session = SnapshotSession(coordinator, use_relays)
            try:
                if not await session.async_start():
                    _LOGGER.debug(
                        "Snapshot: could not open a stream to the camera"
                    )
                    return None
                frame = await session.async_wait_frame()
            finally:
                await session.async_stop()
            if frame is not None:
                break
            _LOGGER.debug(
                "Snapshot: no video frame (attempt %d of %d, relays: %s)",
                attempt,
                SNAPSHOT_ATTEMPTS,
                use_relays,
            )
            if not session.connected:
                use_relays = True
    finally:
        wake.cancel()
        await asyncio.gather(wake, return_exceptions=True)

    if frame is None:
        _LOGGER.warning(
            "Snapshot: no video frame received in %d attempts", SNAPSHOT_ATTEMPTS
        )
        return None
    began = time.monotonic()
    image, encoding = await coordinator.hass.async_add_executor_job(
        _timed_jpeg, frame
    )
    took = time.monotonic() - began
    if took >= SLOW_JPEG:
        # The session's own line ends before this. Tells a slow first use
        # of the encoder from a Home Assistant that is busy starting up.
        _LOGGER.info(
            "Snapshot: the JPEG took %.1f s, %.1f s of it in the encoder "
            "(the rest waiting for a thread or the event loop)",
            took,
            encoding,
        )
    _LOGGER.debug(
        "Snapshot captured: %dx%d, %d bytes",
        frame.width,
        frame.height,
        len(image),
    )
    return image
