"""One camera connection shared by viewers, snapshots, standby and clips."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Self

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
from .live_session import LiveSession
from .models import CameraState
from .preroll import AccessUnit, Preroll
from .recorder import Clip
from .snapshot import frame_to_jpeg

if TYPE_CHECKING:
    from .coordinator import TuyaPeepholeCoordinator

_LOGGER = logging.getLogger(__name__)

RETRY_MIN = 5
RETRY_MAX = 300
VIDEO_FRESH = 3  # seconds since the last complete encoded picture
WAKE_HEAD_START = 1  # continue the wake schedule alongside negotiation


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
    """Manage the lifetime of the camera independently of JPEG demand."""

    def __init__(self, coordinator: TuyaPeepholeCoordinator) -> None:
        self._coordinator = coordinator
        self._viewers: set[LiveViewer] = set()
        self._task: asyncio.Task[None] | None = None
        self._closing: set[asyncio.Task[None]] = set()
        self._idle_handle: asyncio.TimerHandle | None = None
        self._shutdown = False
        self._jpeg: bytes | None = None
        self._count = 0  # pictures so far, tells viewers about new ones
        self._changed = asyncio.Event()  # replaced on every change
        self._warm: LiveViewer | None = None
        self._warm_handle: asyncio.TimerHandle | None = None
        self.settled = False  # past the first, sometimes grey pictures
        self._session: LiveSession | None = None
        self._retry_now = asyncio.Event()
        self._ring = Preroll()
        self._clip: Clip | None = None
        self._recording: asyncio.Task[None] | None = None

        self.standby = False
        self._last_video: float | None = None
        self.last_video_packet: datetime | None = None
        self.last_session_seconds: float | None = None
        self.reconnects = 0
        self._reported_video = False
        self._last_report = 0.0

    @property
    def active(self) -> bool:
        """Return True while the stream is connecting or connected."""
        return self._task is not None

    @property
    def persistent(self) -> bool:
        """A snapshot must never take over a standby or recording session."""
        return self.standby or self._clip is not None

    @property
    def video_arriving(self) -> bool:
        """Require recent intact pictures, not just a connected peer."""
        return (
            self._last_video is not None
            and asyncio.get_running_loop().time() - self._last_video <= VIDEO_FRESH
        )

    @property
    def last_jpeg(self) -> bytes | None:
        """Return the newest picture, or None while not decoding."""
        return self._jpeg

    def configure(self, standby: bool, preroll_seconds: int) -> None:
        """Apply options in place, retaining live viewers and active clips."""
        self._ring.resize(preroll_seconds)
        if self.standby == standby or self._shutdown:
            return
        self.standby = standby
        if standby:
            self._end_warm_up()
            if not self._viewers:
                self._jpeg = None
                self.settled = False
            self._ensure_running()
        elif not self._viewers and not self.persistent:
            self.stop()
        else:
            self._retry_now.set()
        self._coordinator.async_update_listeners()

    def on_packet(self) -> None:
        """Timestamp RTP arrival even while waiting for a complete keyframe."""
        self.last_video_packet = datetime.now(UTC)

    def on_unit(self, unit: AccessUnit) -> None:
        """Fan out encoded video from the receiver on the event loop."""
        if self._session is None:
            return  # late packet during hang-up
        self._last_video = unit.time
        self._ring.append(unit)
        if self._clip is not None:
            self._clip.feed(unit)
        self._report_video(unit.time)

    def _report_video(self, now: float) -> None:
        """Update HA on transitions and periodically, never per picture."""
        arriving = self.video_arriving
        if arriving != self._reported_video or now - self._last_report >= 30:
            self._reported_video = arriving
            self._last_report = now
            self._coordinator.async_update_listeners()

    def record_clip(self, filename: str, duration: int, lookback: int) -> None:
        """Take a point-in-time snapshot of the ring before returning to HA."""
        now = asyncio.get_running_loop().time()
        if self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None
        if self._clip is not None:
            self._clip.extend(now, duration)
            return
        history = self._ring.snapshot(now - lookback) if self.video_arriving else []
        clip = self._clip = Clip(
            self._coordinator.hass, filename, now, duration, history
        )
        self._recording = self._coordinator.hass.async_create_background_task(
            self._async_record(clip), "tuya_peephole record clip"
        )

    async def _async_record(self, clip: Clip) -> None:
        try:
            await clip.async_run(self._ensure_running)
        finally:
            self._clip = None
            self._recording = None
            if not self._viewers and not self.standby:
                self.stop()

    def _ensure_running(self) -> None:
        """Start the shared task or let a new consumer interrupt backoff."""
        if self._shutdown:
            return
        if self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None
        if self._task is None:
            self._task = self._coordinator.hass.async_create_background_task(
                self._async_run(), "tuya_peephole live view"
            )
            self._coordinator.async_update_listeners()
        else:
            self._retry_now.set()

    def mqtt_reconnected(self) -> None:
        """An offline camera can be tried as soon as signaling returns."""
        self._retry_now.set()

    def open(self, fresh: bool = False) -> LiveViewer:
        """Add a viewer. Snapshots request a picture taken after opening."""
        self._ensure_running()
        viewer = LiveViewer(self, self._task, self._count if fresh else -1)
        self._viewers.add(viewer)
        if self._session is not None:
            self._session.decoding = True
        return viewer

    def warm_up(self, duration: float) -> None:
        """Keep an already awake camera open for a while on motion."""
        if self._shutdown or self.persistent:
            return
        if self._warm_handle is not None:
            self._warm_handle.cancel()
        if self._warm is None:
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
        return (
            not self.persistent
            and self._warm is not None
            and self._viewers == {self._warm}
        )

    def _release(self, viewer: LiveViewer) -> None:
        """Suspend decoding immediately, even during the disconnect grace period."""
        self._viewers.discard(viewer)
        if self._viewers or not self.active:
            return
        if self._session is not None:
            self._session.decoding = False
        if self.persistent:
            self._jpeg = None
            self.settled = False
        elif self._idle_handle is None:
            self._idle_handle = asyncio.get_running_loop().call_later(
                LIVE_IDLE_TIMEOUT, self.stop
            )

    def _notify(self) -> None:
        """Wake up all waiting viewers."""
        changed, self._changed = self._changed, asyncio.Event()
        changed.set()

    def stop(self) -> asyncio.Task[None] | None:
        """Cancel the stream. The camera lock is held until hang-up completes."""
        if self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None
        task, self._task = self._task, None
        if task is not None:
            self._closing.add(task)
            task.add_done_callback(self._closing.discard)
            task.cancel()
            self._finish()
        return task

    def _finish(self) -> None:
        """Reset after the stream ended."""
        self._jpeg = None
        self.settled = False
        self._session = None
        self._ring.clear()
        self._last_video = None
        self._end_warm_up()
        self._viewers.clear()
        self._notify()
        self._coordinator.async_update_listeners()

    async def async_shutdown(self) -> None:
        """Wait for the receiver and any pending file cleanup before teardown."""
        self._shutdown = True
        self.stop()
        pending = self._closing.copy()
        if self._clip is not None and self._recording is not None:
            self._clip.fail("Integration unloaded")
            pending.add(self._recording)
        if pending:
            await asyncio.wait(pending)

    @property
    def _camera_awake(self) -> bool:
        return self._coordinator.camera_state is CameraState.AWAKE

    @property
    def _mqtt_connected(self) -> bool:
        client = self._coordinator.mqtt_client
        return client is not None and client.is_connected

    async def _async_backoff(self, delay: float) -> None:
        """Wait between failed batches unless a viewer or clip needs video now."""
        try:
            await asyncio.wait_for(self._retry_now.wait(), delay)
        except TimeoutError:
            pass
        finally:
            self._retry_now.clear()

    async def _async_run(self) -> None:
        """Retry in batches for standby and for the bounded life of a clip."""
        # HA starts background tasks eagerly. Let open() register its viewer
        # and store the task before the first attempt (or an immediate exit).
        await asyncio.sleep(0)
        delay = RETRY_MIN
        attempted = False
        try:
            async with self._coordinator.camera_lock:
                while True:
                    failed = 0
                    use_relays = connected = False
                    while self._mqtt_connected and failed < LIVE_ATTEMPTS:
                        self._retry_now.clear()
                        if self._only_warm and not self._camera_awake:
                            return
                        if attempted:
                            self.reconnects += 1
                        attempted = True
                        try:
                            delivered, reached = await self._async_attempt(
                                use_relays, failed == 0
                            )
                        except Exception as err:  # noqa: BLE001 - retry transient failures
                            _LOGGER.debug(
                                "Live view attempt failed (%s)", type(err).__name__
                            )
                            delivered = reached = False
                        if delivered:
                            if self._only_warm:
                                return
                            delay = RETRY_MIN
                            failed = 0
                            connected = False
                            continue
                        failed += 1
                        connected = connected or reached
                        if not reached:
                            use_relays = True
                    if connected:
                        self._coordinator.mark_camera_asleep("connected without video")
                    if not self.persistent:
                        return
                    _LOGGER.debug("No video, retrying in %ds", delay)
                    await self._async_backoff(delay)
                    delay = min(delay * 2, RETRY_MAX)
        finally:
            if self._task is asyncio.current_task():
                self._task = None
                self._finish()

    async def _async_attempt(self, use_relays: bool, first: bool) -> tuple[bool, bool]:
        """Overlap negotiation with wake retries when no confirmation arrives."""
        wake = asyncio.create_task(self._coordinator.async_wake_camera(force=True))
        loop = asyncio.get_running_loop()
        session = None
        started = None
        try:
            await asyncio.wait({wake}, timeout=WAKE_HEAD_START)
            if wake.done() and not wake.result():
                _LOGGER.debug("Wake not confirmed, trying anyway")
            await self._coordinator.async_prepare_webrtc_config()
            session = LiveSession(self._coordinator, use_relays)
            self._session = session
            session.decoding = bool(self._viewers)
            self.settled = False
            if not await session.async_start():
                return False, session.connected
            started = loop.time()
            delivered = await self._async_receive(session, first, wake)
            return delivered, session.connected
        finally:
            self._session = None
            wake.cancel()
            self._jpeg = None
            self.settled = False
            if started is not None:
                self.last_session_seconds = round(loop.time() - started, 2)
            # Never splice stale history into a new trigger. The active clip
            # retains its own references and waits for a matching keyframe.
            self._ring.clear()
            self._last_video = None
            self._report_video(loop.time())
            # Even when stop() races a reconnect, finish hanging up before
            # releasing camera_lock to the next session.
            jobs = [wake]
            if session is not None:
                jobs.append(session.async_stop())
            cleanup = asyncio.gather(*jobs, return_exceptions=True)
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
                raise

    async def _async_receive(
        self, session: LiveSession, first: bool, wake: asyncio.Task[bool]
    ) -> bool:
        """Monitor encoded picture and packet progress, with JPEGs on demand."""
        silence = (
            SNAPSHOT_RELAY_SILENCE_TIMEOUT
            if session.use_relays
            else LIVE_SILENCE_TIMEOUT
        )
        start_silence = (
            LIVE_FIRST_SILENCE_TIMEOUT if first and not session.use_relays else silence
        )
        loop = asyncio.get_running_loop()
        packets = 0
        last_packet = last_frame = loop.time()
        was_awake = delivered = False
        while not session.ended:
            was_awake = was_awake or self._camera_awake
            frame = await session.async_next_frame(timeout=1)
            if self._last_video is not None:
                delivered = True
                last_frame = max(last_frame, self._last_video)
                last_packet = max(last_packet, self._last_video)
                if not wake.done():
                    wake.cancel()
            if frame is not None and self._viewers:
                settled = session.decoded > SNAPSHOT_SKIP_FRAMES
                jpeg = await self._coordinator.hass.async_add_executor_job(
                    frame_to_jpeg, frame
                )
                if self._viewers:
                    self._jpeg = jpeg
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
            self._report_video(now)
            if was_awake and not self._camera_awake:
                max_silence = LIVE_ASLEEP_SILENCE_TIMEOUT
            elif packets or delivered:
                max_silence = silence
            else:
                max_silence = start_silence
            if (
                now - last_packet >= max_silence
                or now - last_frame >= SNAPSHOT_NO_FRAME_TIMEOUT
            ):
                _LOGGER.debug("Live view: video stopped, reconnecting")
                break
        return delivered or self._last_video is not None
