"""One camera connection shared by viewers, snapshots, standby and clips."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Self

from .const import (
    DEFAULT_VIDEO_TRANSPORT,
    LIVE_ASLEEP_SILENCE_TIMEOUT,
    LIVE_ATTEMPTS,
    LIVE_FIRST_SILENCE_TIMEOUT,
    LIVE_IDLE_TIMEOUT,
    LIVE_LIMIT_MIN,
    LIVE_LIMIT_SILENCE_TIMEOUT,
    LIVE_LIMIT_WINDOW,
    LIVE_SILENCE_TIMEOUT,
    LIVE_START_SILENCE_TIMEOUT,
    SNAPSHOT_NO_FRAME_TIMEOUT,
    SNAPSHOT_RELAY_SILENCE_TIMEOUT,
    SNAPSHOT_SKIP_FRAMES,
    WAKE_HEAD_START,
)
from .live_session import LiveSession
from .models import CameraState
from .mp4 import keyframe_is_whole
from .preroll import AccessUnit, Preroll
from .recorder import Clip
from .snapshot import frame_to_jpeg
from .webrtc_session import CLOSE_REASON_BUSY, declared_text, declared_video

if TYPE_CHECKING:
    from .coordinator import TuyaPeepholeCoordinator

_LOGGER = logging.getLogger(__name__)

RETRY_MIN = 5
RETRY_MAX = 300
# With nobody waiting for a picture, a camera that stays silent is asked less
# and less often: every attempt wakes it and costs a request to the cloud.
RETRY_IDLE_MAX = 1800
# A connection that gave video for less than this counts as the camera
# hanging up early, and the next one waits (5 s, 10 s, ... RETRY_MAX).
SHORT_SESSION = 30
# An "awake" report this soon into a pause answers our own wake packets.
WAKE_ECHO = 60
# The camera refuses a call that comes too soon after the previous one ended
# and takes calls again some 30-40 s later (measured by the author of this
# integration on this kind of peephole). Nothing shortens this pause: a call
# inside it is refused whoever is waiting.
BUSY_DELAY = 40
BUSY_DELAY_MAX = 160
# "auto" leaves the way that last gave pictures (at first, the video track)
# only after this many calls in a row without any, and comes back to it
# after one such call the other way.
WAY_FAILURES = 2
VIDEO_FRESH = 3  # seconds since the last complete encoded picture


@dataclass(slots=True)
class _Delivery:
    """What one connection delivered, for the session report."""

    began: float
    first_packet: float | None = None
    first_picture: float | None = None
    codec: str = ""
    pictures: int = 0
    keyframes: int = 0
    checked: int = 0
    damaged: int = 0
    last: float | None = None
    last_key: float | None = None
    key_gap: float = 0.0
    gap: float = 0.0
    grouped: int = 0  # pictures that arrived together with the one before
    ended: str = ""

    def add(self, unit: AccessUnit) -> None:
        """Count one complete encoded picture."""
        if self.first_picture is None:
            self.first_picture = unit.time
            self.codec = unit.codec
        if self.last is not None:
            self.gap = max(self.gap, unit.time - self.last)
            if unit.time == self.last:
                self.grouped += 1
        self.last = unit.time
        self.pictures += 1
        if unit.keyframe:
            if self.last_key is not None:
                self.key_gap = max(self.key_gap, unit.time - self.last_key)
            self.last_key = unit.time
            self.keyframes += 1

    def text(self) -> str:
        """Timings and counts only."""
        if self.first_packet is None:
            found = "no video packet"
        elif self.first_picture is None:
            found = (
                f"first packet after {self.first_packet - self.began:.1f} s, "
                "no complete keyframe"
            )
        else:
            found = (
                f"first packet after {self.first_packet - self.began:.1f} s, "
                f"first picture after {self.first_picture - self.began:.1f} s, "
                f"{self.codec}, {self.pictures} pictures, "
                f"{self.keyframes} keyframes"
            )
            if self.keyframes > 1:
                found += f" at most {self.key_gap:.1f} s apart"
            if self.checked:
                found += f" ({self.damaged} of {self.checked} checked were cut short)"
            found += f", longest pause {self.gap:.1f} s, {self.grouped} in groups"
        return f"{found}; ended: {self.ended}" if self.ended else found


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


_FIXED_WAYS = {"track": False, "data_channel": True}  # by option: data channel?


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
        # Clips replaced while their file was being published
        self._finishing: set[asyncio.Task[None]] = set()

        self.standby = False
        self._last_video: float | None = None
        self.last_video_packet: datetime | None = None
        self.last_session_seconds: float | None = None
        self.reconnects = 0
        self._reported_video = False
        self._last_report = 0.0
        self._delivery: _Delivery | None = None
        self._new_session = False
        self._checking = False
        self._waiting_since: float | None = None
        self.last_result: str | None = None
        self.keyframe_interval: float | None = None
        self._video_seconds = 0.0  # how long the last connection gave pictures
        # Seconds of video after which the camera ended a session by itself
        self._session_limit: float | None = None  # seen twice in a row
        # Seen once, by the last session that had video
        self._limit_candidate: float | None = None
        self._busy = False  # the camera refused the last call as too early
        self._transport = DEFAULT_VIDEO_TRANSPORT
        self._use_channel = False  # what "auto" asks for next
        self._home_channel = False  # the way "auto" prefers
        self._way_failures = 0  # calls in a row without pictures, this way
        self._reconnect = False  # end the connection to apply an option
        self.video_transport: str | None = None  # what last delivered video
        self.camera_declares: str | None = None

    @property
    def active(self) -> bool:
        """Return True while the stream is connecting or connected."""
        return self._task is not None

    @property
    def persistent(self) -> bool:
        """A snapshot must never take over a standby or recording session."""
        return self.standby or self._clip is not None

    @property
    def prefers_channel(self) -> bool:
        """Video is set, or known, to come through the data channel.

        A snapshot's own session receives the video track only, so such a
        snapshot is taken from a short live view instead.
        """
        return _FIXED_WAYS.get(self._transport, self._home_channel)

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

    def configure(
        self,
        standby: bool,
        preroll_seconds: int,
        transport: str = DEFAULT_VIDEO_TRANSPORT,
    ) -> None:
        """Apply options in place, retaining live viewers and active clips."""
        self._ring.resize(preroll_seconds)
        if transport != self._transport:
            self._transport = transport
            self._way_failures = 0
            wanted = _FIXED_WAYS.get(transport)
            session = self._session
            if (
                wanted is not None
                and session is not None
                and bool(getattr(session, "datachannel", False)) != wanted
            ):
                self._reconnect = True  # the open connection asks the other way
            self._retry_now.set()  # and a pause need not run its course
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
        delivery = self._delivery
        if delivery is not None and delivery.first_packet is None:
            delivery.first_packet = asyncio.get_running_loop().time()
            # A session with video, even if it ends before the receive loop
            # has looked: what the one before it left was read at its start
            self._limit_candidate = None

    def note_other_video(self) -> None:
        """A session that is not the live view's (a snapshot's) brought video.

        It came between two live sessions: the silent end before it is not
        one that the next silent end can confirm as the camera's limit.
        """
        self._limit_candidate = None

    def on_unit(self, unit: AccessUnit) -> None:
        """Fan out encoded video from the receiver on the event loop."""
        if self._session is None:
            return  # late packet during hang-up
        if self._new_session:
            if not unit.keyframe:
                return  # must not continue the last connection's pictures
            self._new_session = False
        delivery = self._delivery
        if delivery is not None:
            delivery.add(unit)
            if unit.keyframe and not self._checking:
                self._check_keyframe(unit, delivery)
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

    def _check_keyframe(self, unit: AccessUnit, delivery: _Delivery) -> None:
        """Count keyframes that lost their tail (one check at a time)."""

        async def check() -> None:
            try:
                whole = await self._coordinator.hass.async_add_executor_job(
                    keyframe_is_whole, unit.data, unit.codec
                )
            except Exception:  # noqa: BLE001 - only a statistic
                return
            finally:
                self._checking = False
            delivery.checked += 1
            if not whole:
                delivery.damaged += 1

        self._checking = True
        self._coordinator.hass.async_create_background_task(
            check(), "tuya_peephole keyframe check"
        )

    def camera_woke(self, motion: bool = False) -> None:
        """The camera woke or saw motion by itself: end a pause.

        A wake report early in a pause may answer our own wake packets;
        a motion report never does.
        """
        try:
            now = asyncio.get_running_loop().time()
        except RuntimeError:  # called from the MQTT client's thread
            self._coordinator.hass.loop.call_soon_threadsafe(self.camera_woke, motion)
            return
        since = self._waiting_since
        if not self.standby or since is None:
            return
        if motion or now - since >= WAKE_ECHO:
            self._retry_now.set()

    def record_clip(self, filename: str, duration: int, lookback: int) -> None:
        """Take a point-in-time snapshot of the ring before returning to HA."""
        now = asyncio.get_running_loop().time()
        if self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None
        if self._clip is not None and self._clip.extend(now, duration):
            return
        # No clip, or one whose file is already being published: this
        # request gets a clip of its own, and the earlier one ends by itself
        # The pictures from before a reconnect, or from before the receiver
        # began waiting for a keyframe after a lost packet, are still what
        # happened in the seconds asked for. Leave out only history that
        # ends before those seconds begin.
        history = self._ring.snapshot(now - lookback)
        fresh = self.video_arriving
        if history and not fresh and history[-1].time < now - lookback:
            history = []
        clip = self._clip = Clip(
            self._coordinator.hass,
            filename,
            now,
            duration,
            history,
            resume_at_keyframe=not fresh,
        )
        if self._recording is not None:
            self._finishing.add(self._recording)  # awaited at shutdown
        self._recording = self._coordinator.hass.async_create_background_task(
            self._async_record(clip), "tuya_peephole record clip"
        )

    def _note_silent_end(self, video_age: float, previous: float | None) -> None:
        """Learn the camera's session limit from silences that were waited out.

        Two sessions with video in a row that went silent at the same age
        set it; previous is the age at which the one before this went
        silent, if it did. One that broke off at another age (weak Wi-Fi, a
        power dip) neither becomes the limit nor erases it, and counts only
        for the session right after it: short sessions never outlive it,
        and it must not wait through them for a second stop that happens to
        fall at the same age. A join that brought not one video packet is
        not a session here: it says nothing about how long sessions last. A
        session cut short at the limit sets nothing: it only repeats what is
        already believed.
        """
        if previous is not None and abs(video_age - previous) <= LIVE_LIMIT_WINDOW:
            self._session_limit = (previous + video_age) / 2
            self._limit_candidate = None
        else:
            self._limit_candidate = video_age

    async def _async_record(self, clip: Clip) -> None:
        try:
            await clip.async_run(self._ensure_running)
        finally:
            self._finishing.discard(asyncio.current_task())
            if self._clip is clip:  # not replaced while its file was published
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
        pending = self._closing | self._finishing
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
        self._waiting_since = asyncio.get_running_loop().time()
        try:
            await asyncio.wait_for(self._retry_now.wait(), delay)
        except TimeoutError:
            pass
        finally:
            self._waiting_since = None
            self._retry_now.clear()

    async def _async_busy_pause(self, delay: float) -> None:
        """Wait out a refusal. A viewer, a clip or motion does not end it."""
        await asyncio.sleep(delay)

    @property
    def _in_demand(self) -> bool:
        """Someone is waiting for video right now."""
        return bool(self._viewers) or self._clip is not None

    async def _async_run(self) -> None:
        """Retry in batches for standby and for the bounded life of a clip."""
        # HA starts background tasks eagerly. Let open() register its viewer
        # and store the task before the first attempt (or an immediate exit).
        await asyncio.sleep(0)
        delay = brief_delay = RETRY_MIN
        busy_delay = BUSY_DELAY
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
                            busy_delay = BUSY_DELAY
                            failed = 0
                            connected = False
                            if self._video_seconds >= SHORT_SESSION or self._in_demand:
                                brief_delay = RETRY_MIN
                            else:
                                # A camera that keeps hanging up is not
                                # called back at once, over and over.
                                await self._async_backoff(brief_delay)
                                brief_delay = min(brief_delay * 2, RETRY_MAX)
                            continue
                        failed += 1
                        connected = connected or reached
                        if self._busy:
                            if failed < LIVE_ATTEMPTS:
                                await self._async_busy_pause(busy_delay)
                            busy_delay = min(busy_delay * 2, BUSY_DELAY_MAX)
                        elif not reached:
                            use_relays = True
                    if connected:
                        self._coordinator.mark_camera_asleep("connected without video")
                    if not self.persistent:
                        return
                    _LOGGER.debug("No video, retrying in %ds", delay)
                    # A viewer or clip that arrived during the batch had its
                    # request to hurry cleared by the attempts that followed.
                    wait = min(delay, RETRY_MAX) if self._in_demand else delay
                    if self._busy:
                        await self._async_busy_pause(busy_delay)
                        wait = max(wait - busy_delay, 0)
                    await self._async_backoff(wait)
                    delay = min(
                        delay * 2, RETRY_MAX if self._in_demand else RETRY_IDLE_MAX
                    )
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
        delivery = self._delivery = _Delivery(loop.time())
        # The age at which the session with video before this one went
        # silent; this session confirms it or it is forgotten. Read before
        # the first packet can arrive.
        previous = self._limit_candidate
        self._busy = False
        self._reconnect = False
        try:
            await asyncio.wait({wake}, timeout=WAKE_HEAD_START)
            if wake.done() and not wake.result():
                _LOGGER.debug("Wake not confirmed, trying anyway")
            await self._coordinator.async_prepare_webrtc_config()
            declared = declared_video(self._coordinator.api.cached_webrtc_config)
            self.camera_declares = declared_text(declared) or None
            session = LiveSession(
                self._coordinator,
                use_relays,
                _FIXED_WAYS.get(self._transport, self._use_channel),
            )
            session.report_extra = delivery.text
            self._session = session
            self._new_session = True
            session.decoding = bool(self._viewers)
            self.settled = False
            if not await session.async_start():
                delivery.ended = "no stream"
                return False, session.connected
            started = loop.time()
            delivered = await self._async_receive(session, first, wake, previous)
            return delivered, session.connected
        finally:
            self._session = None
            wake.cancel()
            self._jpeg = None
            self.settled = False
            if started is not None:
                self.last_session_seconds = round(loop.time() - started, 2)
            self._delivery = None
            if session is not None:
                try:
                    self._conclude(session, delivery)
                except Exception:
                    # A summary must not delay the hang-up
                    _LOGGER.debug("Could not summarize the session", exc_info=True)
            # The ring keeps its pictures: a clip asked for during the
            # reconnect still gets the seconds before it (record_clip drops
            # history that has grown too old).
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

    def _conclude(self, session: LiveSession, delivery: _Delivery) -> None:
        """Keep what the connection showed and hand it to the session report."""
        channel = bool(getattr(session, "datachannel", False))
        hung_up = bool(getattr(session, "hung_up", False))
        self._busy = (
            hung_up
            and not delivery.pictures
            and getattr(session, "close_reason", None) == CLOSE_REASON_BUSY
        )
        if delivery.pictures:
            self.last_result = "video"
            self.video_transport = "data_channel" if channel else "track"
            self._home_channel = self._use_channel = channel
            self._way_failures = 0
        elif self._busy:
            self.last_result = "camera_busy"
        elif hung_up:
            self.last_result = "camera_hung_up"
        elif delivery.first_packet is not None:
            self.last_result = "packets_without_keyframe"
        elif session.connected:
            self.last_result = "connected_without_packets"
        elif getattr(session, "answer_after", None) is not None:
            self.last_result = "answered_not_connected"
        elif getattr(session, "offered", True):
            self.last_result = "no_answer"
        else:
            self.last_result = "not_started"
        if delivery.keyframes > 1:
            self.keyframe_interval = round(delivery.key_gap, 1)
        if delivery.first_picture is not None and delivery.last is not None:
            self._video_seconds = delivery.last - delivery.first_picture
        else:
            self._video_seconds = 0.0
        # A call that was cut short (a viewer left, a snapshot took over,
        # an option changed) says nothing about the way it asked.
        ran_its_course = bool(delivery.ended)
        if not delivery.ended:
            delivery.ended = "stopped"
        if (
            ran_its_course
            and not delivery.pictures
            and not self._busy
            and getattr(session, "offered", True)
            and self._transport not in _FIXED_WAYS
        ):
            self._way_failures += 1
            limit = WAY_FAILURES if channel == self._home_channel else 1
            if self._way_failures >= limit:
                self._use_channel = not channel
                self._way_failures = 0
        # The periodic update may be up to 30 s away, and a long pause next
        self._coordinator.async_update_listeners()

    async def _async_receive(
        self,
        session: LiveSession,
        first: bool,
        wake: asyncio.Task[bool],
        previous: float | None,
    ) -> bool:
        """Monitor encoded picture and packet progress, with JPEGs on demand."""
        silence = (
            SNAPSHOT_RELAY_SILENCE_TIMEOUT
            if session.use_relays
            else LIVE_SILENCE_TIMEOUT
        )
        if session.use_relays:
            start_silence = silence
        elif first:
            start_silence = LIVE_FIRST_SILENCE_TIMEOUT
        else:
            start_silence = LIVE_START_SILENCE_TIMEOUT
        loop = asyncio.get_running_loop()
        packets = 0
        last_packet = last_frame = loop.time()
        first_video: float | None = None
        was_awake = delivered = False
        while not session.ended:
            if self._reconnect:
                break  # an option asks for the other way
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
                if first_video is None:
                    first_video = last_packet
                    self._limit_candidate = None
                continue
            now = loop.time()
            count = await session.async_video_packets()
            if count != packets:
                packets, last_packet = count, now
            self._report_video(now)
            if first_video is None and (packets or delivered):
                first_video = last_packet
                self._limit_candidate = None
            video_age = 0.0 if first_video is None else last_packet - first_video
            limit = self._session_limit
            at_limit = (
                limit is not None and abs(video_age - limit) <= LIVE_LIMIT_WINDOW
            )
            asleep = was_awake and not self._camera_awake
            if asleep:
                max_silence = LIVE_ASLEEP_SILENCE_TIMEOUT
            elif at_limit:
                max_silence = LIVE_LIMIT_SILENCE_TIMEOUT
            elif packets or delivered:
                max_silence = silence
            else:
                max_silence = start_silence
            if (
                now - last_packet >= max_silence
                or now - last_frame >= SNAPSHOT_NO_FRAME_TIMEOUT
            ):
                _LOGGER.debug("Live view: video stopped, reconnecting")
                silent = now - last_packet >= max_silence
                if self._delivery is not None:
                    self._delivery.ended = (
                        f"no packet for {now - last_packet:.0f} s"
                        if silent
                        else f"no complete picture for {now - last_frame:.0f} s"
                    )
                    if silent and at_limit:
                        self._delivery.ended += (
                            f" after {video_age:.0f} s of video, as before"
                        )
                if (
                    silent
                    and not asleep
                    and not at_limit
                    and video_age >= LIVE_LIMIT_MIN
                ):
                    self._note_silent_end(video_age, previous)
                break
        else:
            if self._delivery is not None:
                self._delivery.ended = (
                    "camera hung up"
                    if getattr(session, "hung_up", False)
                    else "connection closed"
                )
        return delivered or self._last_video is not None
