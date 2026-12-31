"""Live view: one on-demand camera stream shared by all viewers.

Browsers cannot play the camera's video (H.265 labelled as H.264), so it is
decoded here and handed out as JPEGs. The first viewer opens a WebRTC session
and it closes shortly after the last one leaves. The camera is woken for
every connection, so also when it falls asleep while someone watches, which
it does about every 2 minutes.

Optionally motion opens the session too (see LiveStream.warm_up), so that a
viewer who comes soon after finds it running.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any, Self

from .const import (
    LIVE_ASLEEP_SILENCE_TIMEOUT,
    LIVE_ATTEMPTS,
    LIVE_FIRST_SILENCE_TIMEOUT,
    LIVE_IDLE_TIMEOUT,
    LIVE_SILENCE_TIMEOUT,
    SNAPSHOT_NO_FRAME_TIMEOUT,
    SNAPSHOT_RELAY_SILENCE_TIMEOUT,
    SNAPSHOT_SKIP_FRAMES,
)
from .models import CameraState
from .snapshot import frame_to_jpeg
from .webrtc_session import ServerWebRTCSession

if TYPE_CHECKING:
    from .coordinator import TuyaPeepholeCoordinator

_LOGGER = logging.getLogger(__name__)


class LiveSession(ServerWebRTCSession):
    """WebRTC session that keeps the newest decoded frame."""

    _label = "Live view"

    def __init__(
        self, coordinator: TuyaPeepholeCoordinator, use_relays: bool = False
    ) -> None:
        """Initialize the session."""
        super().__init__(coordinator, use_relays)
        self._frame: Any = None  # av.VideoFrame
        self.decoded = 0  # frames so far
        self._wakeup = asyncio.Event()
        self._track_ended = False
        self._reader_task: asyncio.Task[None] | None = None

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
                self._frame = await track.recv()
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
        if self._reader_task is not None and not self._reader_task.done():
            self._reader_task.cancel()
            await asyncio.wait({self._reader_task})


class LiveViewer:
    """One consumer of the live stream. Use as a context manager."""

    def __init__(
        self, stream: LiveStream, task: asyncio.Task[None] | None, seen: int
    ) -> None:
        """Initialize (use LiveStream.open() instead)."""
        self._stream = stream
        self._task = task
        self._seen = seen

    async def async_next_jpeg(self) -> bytes | None:
        """Wait for a picture not returned before; None once the stream ended."""
        stream = self._stream
        while self._task is not None and stream._task is self._task:
            if stream._jpeg is not None and stream._count != self._seen:
                self._seen = stream._count
                return stream._jpeg
            await stream._changed.wait()
        return None

    def __enter__(self) -> Self:
        """Return the viewer."""
        return self

    def __exit__(self, *exc: object) -> None:
        """Leave the stream."""
        self._stream._release(self)


class LiveStream:
    """The camera's live video, connected only while someone watches."""

    def __init__(self, coordinator: TuyaPeepholeCoordinator) -> None:
        """Initialize (nothing connects until a viewer opens)."""
        self._coordinator = coordinator
        self._viewers: set[LiveViewer] = set()
        self._task: asyncio.Task[None] | None = None
        self._idle_handle: asyncio.TimerHandle | None = None
        self._shutdown = False
        self._jpeg: bytes | None = None
        self._count = 0  # pictures so far, tells viewers about new ones
        self._changed = asyncio.Event()  # replaced on every change
        self._warm: LiveViewer | None = None  # keeps the stream open on motion
        self._warm_handle: asyncio.TimerHandle | None = None
        # Whether the newest picture is past the first frames of a session,
        # which can be grey or partially drawn
        self.settled = False

    @property
    def active(self) -> bool:
        """Return True while the stream is connecting or connected."""
        return self._task is not None

    @property
    def last_jpeg(self) -> bytes | None:
        """Return the newest picture, or None while not streaming."""
        return self._jpeg

    def open(self, fresh: bool = False) -> LiveViewer:
        """Add a viewer, connecting to the camera if needed.

        Args:
            fresh: Only return pictures taken from now on, instead of
                starting with the newest one so far.
        """
        if self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None
        started = self._task is None and not self._shutdown
        if started:
            self._task = self._coordinator.hass.async_create_background_task(
                self._async_run(), "tuya_peephole live view"
            )
        viewer = LiveViewer(self, self._task, self._count if fresh else -1)
        self._viewers.add(viewer)
        if started:
            self._coordinator.async_update_listeners()
        return viewer

    def warm_up(self, duration: float) -> None:
        """Open the stream now and keep it for a while without a viewer.

        Again while it is still kept open: starts the duration over. Unlike a
        viewer this does not wake a sleeping camera, and ends with the video.
        """
        if self._shutdown:
            return
        if self._warm_handle is not None:
            self._warm_handle.cancel()
        if self._warm is None:
            # Set before the stream's task first runs
            self._warm = self.open()
        self._warm_handle = asyncio.get_running_loop().call_later(
            duration, self._end_warm_up
        )

    def _end_warm_up(self) -> None:
        """Stop keeping the stream open without a viewer."""
        if self._warm_handle is not None:
            self._warm_handle.cancel()
            self._warm_handle = None
        viewer, self._warm = self._warm, None
        if viewer is not None:
            self._release(viewer)

    @property
    def _only_warm(self) -> bool:
        """Return True if only warm_up() keeps the stream open."""
        return self._warm is not None and self._viewers == {self._warm}

    def _release(self, viewer: LiveViewer) -> None:
        """Remove a viewer; disconnect soon if it was the last one."""
        self._viewers.discard(viewer)
        if not self._viewers and self.active and self._idle_handle is None:
            self._idle_handle = asyncio.get_running_loop().call_later(
                LIVE_IDLE_TIMEOUT, self.stop
            )

    def _notify(self) -> None:
        """Wake up all waiting viewers."""
        changed, self._changed = self._changed, asyncio.Event()
        changed.set()

    def stop(self) -> asyncio.Task[None] | None:
        """End the stream for all viewers and cancel its task.

        The task still needs a moment to hang up. It holds the coordinator's
        camera_lock until then, so whoever connects next waits for it.
        Returns the task, or None if the stream was not running.
        """
        if self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            self._finish()
        return task

    def _finish(self) -> None:
        """Reset after the stream ended."""
        self._jpeg = None
        self.settled = False
        self._end_warm_up()
        self._notify()
        self._coordinator.async_update_listeners()

    async def async_shutdown(self) -> None:
        """Stop for good and wait for the hang-up (integration unload)."""
        self._shutdown = True
        task = self.stop()
        if task is not None:
            await asyncio.wait({task})

    @property
    def _camera_awake(self) -> bool:
        return self._coordinator.camera_state is CameraState.AWAKE

    @property
    def _mqtt_connected(self) -> bool:
        client = self._coordinator.mqtt_client
        return client is not None and client.is_connected

    async def _async_run(self) -> None:
        """Keep a session open until the camera stops delivering video."""
        failed = 0
        use_relays = connected = False
        try:
            # Waits for a running snapshot: the camera serves one stream
            async with self._coordinator.camera_lock:
                while self._mqtt_connected and failed < LIVE_ATTEMPTS:
                    if self._only_warm and not self._camera_awake:
                        _LOGGER.debug("Live view: asleep and nobody watches")
                        break
                    # Also when it seems awake: its sleep message may be lost
                    if not await self._coordinator.async_wake_camera(force=True):
                        _LOGGER.debug("Live view: wake not confirmed, trying anyway")
                    session = LiveSession(self._coordinator, use_relays)
                    if await self._async_run_session(session, first=failed == 0):
                        if self._only_warm:
                            # Reconnecting would wake the camera for nobody
                            _LOGGER.debug("Live view: ended, nobody watches")
                            break
                        failed = 0
                        continue
                    failed += 1
                    connected = connected or session.connected
                    if not session.connected:
                        use_relays = True
            if failed >= LIVE_ATTEMPTS:
                _LOGGER.warning("Live view: no video in %d attempts", failed)
                if connected:
                    # A sleeping camera still answers but sends no video, and
                    # its sleep message sometimes never arrives
                    self._coordinator.mark_camera_asleep("connected without video")
        except Exception:
            _LOGGER.exception("Live view failed")
        finally:
            if self._task is asyncio.current_task():
                self._task = None
                self._finish()

    async def _async_run_session(self, session: LiveSession, first: bool) -> bool:
        """Run one session to its end. Returns whether it delivered video.

        Args:
            session: The session to run.
            first: Whether this is the first try since there was video.
        """
        await self._coordinator.async_prepare_webrtc_config()
        silence = (
            SNAPSHOT_RELAY_SILENCE_TIMEOUT
            if session.use_relays
            else LIVE_SILENCE_TIMEOUT
        )
        start_silence = (
            LIVE_FIRST_SILENCE_TIMEOUT
            if first and not session.use_relays
            else silence
        )
        loop = asyncio.get_running_loop()
        delivered = False
        self.settled = False
        try:
            if not await session.async_start():
                return False
            packets = 0
            last_packet = last_frame = loop.time()
            was_awake = False  # stays False if the wake was not confirmed
            while not session.ended:
                was_awake = was_awake or self._camera_awake
                frame = await session.async_next_frame(timeout=1)
                if frame is not None:
                    settled = session.decoded > SNAPSHOT_SKIP_FRAMES
                    # Frames arriving meanwhile replace each other, so a slow
                    # host skips some instead of falling behind
                    self._jpeg = (
                        await self._coordinator.hass.async_add_executor_job(
                            frame_to_jpeg, frame
                        )
                    )
                    self.settled = settled
                    self._count += 1
                    self._notify()
                    delivered = True
                    last_packet = last_frame = loop.time()
                    continue
                now = loop.time()
                count = await session.async_video_packets()
                if count != packets:
                    packets, last_packet = count, now
                fell_asleep = was_awake and not self._camera_awake
                if fell_asleep:
                    max_silence = LIVE_ASLEEP_SILENCE_TIMEOUT
                elif packets or delivered:
                    max_silence = silence
                else:
                    max_silence = start_silence
                if (
                    now - last_packet >= max_silence
                    or now - last_frame >= SNAPSHOT_NO_FRAME_TIMEOUT
                ):
                    _LOGGER.debug(
                        "Live view: video stopped, reconnecting (camera asleep: %s)",
                        fell_asleep,
                    )
                    break
            return delivered
        finally:
            await session.async_stop()
