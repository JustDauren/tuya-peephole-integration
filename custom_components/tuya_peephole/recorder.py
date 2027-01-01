"""Server-side WebRTC recording via aiortc.

Creates an independent RTCPeerConnection to the camera (separate from
the SDP proxy camera entity) and writes the received video to MP4 using
the existing MQTT protocol 302 signaling (see
webrtc_session.ServerWebRTCSession).

The encoded stream is remuxed as is: frames are taken from aiortc before
its decoder and handed to a writer thread that muxes them into the MP4.
Nothing is decoded or re-encoded. Decoding 1080p video and re-encoding it
with libx264 (aiortc's MediaRecorder) cost ~3 MB per frame, and frames
piled up in aiortc's unbounded track queue whenever the encoder fell
behind, growing Home Assistant by 1-2 GB per one-minute recording.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import queue
import shutil
import threading
from collections.abc import Callable
from datetime import timedelta
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from homeassistant.core import HomeAssistant
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.util import dt as dt_util

from .const import (
    CONTINUOUS_RECONNECT_MAX,
    CONTINUOUS_RECONNECT_MIN,
    EVENT_RECORDING_FAILED,
    EVENT_RECORDING_SAVED,
    MIN_FREE_SPACE_MB,
    RECORDING_DURATION,
    RECORDING_SETTLE_TIME,
    RECORDING_START_ATTEMPTS,
    RECORDING_WATCHDOG_MULTIPLIER,
    RETENTION_DAYS,
    recordings_root,
)
from .models import CameraState
from .webrtc_session import (
    AIORTC_AVAILABLE,
    ServerWebRTCSession,
    install_encoded_frame_tap,
    split_annexb,
    split_hevc_access_units,
)

if TYPE_CHECKING:
    from .coordinator import TuyaPeepholeCoordinator

_LOGGER = logging.getLogger(__name__)

# Encoded frames waiting for the writer thread. The camera sends ~6-15
# frames/s of a few KB each, so this is seconds of slack, a few MB at most.
# Frames beyond it are dropped instead of growing memory.
WRITER_QUEUE_MAX_FRAMES = 300

_VIDEO_TIME_BASE = Fraction(1, 90000)  # RTP video clock
_HEVC_VPS_MARKER = b"\x00\x00\x00\x01\x40\x01"
_HEVC_IRAP_TYPES = range(16, 22)  # BLA, IDR, CRA
_H264_IDR_TYPE = 5


def _is_keyframe(unit: bytes, codec: str) -> bool:
    """Return True if an Annex-B access unit holds a random access picture."""
    for nal in split_annexb(unit):
        if not nal:
            continue
        if codec == "hevc":
            if ((nal[0] >> 1) & 0x3F) in _HEVC_IRAP_TYPES:
                return True
        elif nal[0] & 0x1F == _H264_IDR_TYPE:
            return True
    return False


def keyframe_is_whole(unit: bytes, codec: str) -> bool:
    """Return False if a keyframe's data was cut short.

    Blocking: decodes one picture. A camera waking from sleep can
    open its stream with a keyframe that stops partway down the
    picture. No packet is missing, so nothing reports it, and the
    decoder does not complain either: it leaves the rest of the
    picture empty, which shows as a green band (luma and chroma all
    zero) until the next keyframe, seconds later. A camera picture
    never has such rows, so an empty last chroma row gives a cut
    keyframe away.
    """
    import av  # pylint: disable=import-outside-toplevel

    try:
        decoder = av.CodecContext.create(codec, "r")
        frames = decoder.decode(av.Packet(unit))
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


class RecordingStats(NamedTuple):
    """What a finished recording holds."""

    frames: int
    seconds: float
    codec: str | None
    width: int
    height: int


class EncodedVideoMp4Writer:
    """Mux the camera's encoded video (HEVC or H.264) into an MP4 file.

    put() is cheap and non-blocking (event loop); a dedicated thread owns
    the PyAV container and does all file I/O. Writing starts at the first
    keyframe, whose parameter sets describe the stream for the MP4 header.
    close() blocks until the file is finalized; run it in an executor.
    """

    def __init__(self, output_path: str) -> None:
        """Initialize the writer (the thread starts on start())."""
        self._output_path = output_path
        self._queue: queue.Queue[tuple[bytes, int] | None] = queue.Queue(
            maxsize=WRITER_QUEUE_MAX_FRAMES
        )
        self._thread = threading.Thread(
            target=self._run, name="tuya_peephole_recorder", daemon=True
        )
        self._closed = False
        self._dropped = 0
        self._first_pts: int | None = None
        self._last_pts = 0
        self.frames_written = 0
        self.codec: str | None = None
        self.width = 0
        self.height = 0
        # The keyframe the file starts with, kept for one check
        self.first_keyframe: bytes | None = None

    @property
    def stats(self) -> RecordingStats:
        """Return what has been written so far."""
        seconds = (
            0.0
            if self._first_pts is None
            else float((self._last_pts - self._first_pts) * _VIDEO_TIME_BASE)
        )
        return RecordingStats(
            self.frames_written, seconds, self.codec, self.width, self.height
        )

    def start(self) -> None:
        """Start the writer thread."""
        self._thread.start()

    def put(self, data: bytes, timestamp: int) -> None:
        """Queue one encoded frame (Annex-B, 90 kHz timestamp)."""
        if self._closed:
            return
        try:
            self._queue.put_nowait((data, timestamp))
        except queue.Full:
            self._dropped += 1
            if self._dropped == 1:
                _LOGGER.warning(
                    "Recording writer is falling behind; dropping frames"
                )

    def close(self) -> None:
        """Flush queued frames, finalize the MP4 and stop the thread."""
        if self._closed:
            return
        self._closed = True
        if self._thread.is_alive():
            self._queue.put(None)  # blocks only while the queue is full
            self._thread.join()
        if self._dropped:
            _LOGGER.warning(
                "Recording dropped %d frames (writer too slow)", self._dropped
            )

    def _run(self) -> None:
        """Writer thread: mux frames until the stop marker arrives."""
        import av  # pylint: disable=import-outside-toplevel

        container: Any = None
        stream: Any = None
        codec: str | None = None
        last_pts = -1
        try:
            while (item := self._queue.get()) is not None:
                data, timestamp = item
                if codec is None:
                    # Decide at a keyframe; frames before one are useless.
                    # (An HEVC NAL header byte is even, so it never reads
                    # as an H.264 IDR, type 5.)
                    if _HEVC_VPS_MARKER in data:
                        codec = "hevc"
                    elif _is_keyframe(data, "h264"):
                        codec = "h264"
                    else:
                        continue
                units = (
                    split_hevc_access_units(data) if codec == "hevc" else [data]
                )
                for unit in units:
                    keyframe = _is_keyframe(unit, codec)
                    if container is None:
                        if not keyframe:
                            continue  # nothing is decodable before one
                        container, stream = self._open(av, codec, unit)
                        self.first_keyframe = unit
                        self.codec = codec
                        self.width, self.height = stream.width, stream.height
                    # The camera's first burst carries several pictures
                    # under one RTP timestamp; MP4 needs increasing ones.
                    pts = max(timestamp, last_pts + 1)
                    last_pts = pts
                    packet = av.Packet(unit)
                    packet.pts = packet.dts = pts
                    packet.time_base = _VIDEO_TIME_BASE
                    packet.is_keyframe = keyframe
                    packet.stream = stream
                    container.mux(packet)
                    if self._first_pts is None:
                        self._first_pts = pts
                    self._last_pts = pts
                    self.frames_written += 1
        except Exception:
            _LOGGER.exception("Recording writer failed")
            # Keep draining so put()/close() never block on a full queue
            while self._queue.get() is not None:
                pass
        finally:
            if container is not None:
                try:
                    container.close()
                except Exception:
                    _LOGGER.exception("Error finalizing recording")

    def _open(self, av: Any, codec: str, keyframe_unit: bytes) -> tuple[Any, Any]:
        """Create the MP4 with a stream described by the first keyframe."""
        # Probing the keyframe as a raw elementary stream yields the codec
        # parameters (size, profile, parameter sets) the MP4 header needs.
        with av.open(io.BytesIO(keyframe_unit), format=codec) as probe:
            template = probe.streams.video[0]
            # The folder was made when the clip was requested; the
            # retention cleanup removes empty ones and may have run since
            os.makedirs(os.path.dirname(self._output_path), exist_ok=True)
            container = av.open(
                self._output_path,
                mode="w",
                format="mp4",
                options={"movflags": "+faststart"},
            )
            stream = container.add_stream_from_template(template)
        stream.time_base = _VIDEO_TIME_BASE
        if codec == "hevc":
            stream.codec_tag = "hvc1"  # the tag Safari and Chrome expect
        _LOGGER.debug(
            "Recording %s %dx%d to %s",
            codec,
            stream.width,
            stream.height,
            self._output_path,
        )
        return container, stream


class RecordingSession(ServerWebRTCSession):
    """Server-side aiortc WebRTC session recording camera video to MP4.

    Negotiates the stream via ServerWebRTCSession and remuxes the camera's
    encoded video into MP4 via EncodedVideoMp4Writer, without decoding.
    """

    _label = "Recording"

    def __init__(
        self, coordinator: TuyaPeepholeCoordinator, output_path: str
    ) -> None:
        """Initialize recording session.

        Args:
            coordinator: The Tuya Peephole coordinator instance.
            output_path: File path for the MP4 output (typically .tmp suffix).
        """
        super().__init__(coordinator)
        self._output_path = output_path
        self._writer: EncodedVideoMp4Writer | None = None
        self._receiver: Any = None
        self._final_stats = RecordingStats(0, 0.0, None, 0, 0)

    @property
    def stats(self) -> RecordingStats:
        """Return what the recording holds (final once stopped)."""
        writer = self._writer
        return writer.stats if writer is not None else self._final_stats

    @property
    def frames_written(self) -> int:
        """Return the number of pictures written so far."""
        return self.stats.frames

    @property
    def is_stopped(self) -> bool:
        """Return True once the session has ended."""
        return self._stopped

    @property
    def waiting_for_keyframe(self) -> bool:
        """Return True while pictures are being dropped after lost packets.

        aiortc 1.18+ stops passing frames on after a lost packet until
        the camera's next keyframe. Older versions have no such state;
        there this is always False.
        """
        return bool(
            getattr(
                self._receiver, "_RTCRtpReceiver__keyframe_required", False
            )
        )

    async def async_wait_clean_start(
        self, timeout: float, settle: float
    ) -> bool:
        """Wait until the recording has begun with an undamaged picture.

        Returns False if no picture was written within `timeout` seconds,
        the session ended, the opening keyframe was cut short, or
        packets were lost within `settle` seconds of the first picture
        (pictures are then missing until the next keyframe).
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while self.frames_written == 0:
            if self._stopped or loop.time() >= deadline:
                return False
            await asyncio.sleep(0.1)

        writer = self._writer
        if writer is not None and writer.first_keyframe and writer.codec:
            keyframe, writer.first_keyframe = writer.first_keyframe, None
            whole = await self._coordinator.hass.async_add_executor_job(
                keyframe_is_whole, keyframe, writer.codec
            )
            if not whole:
                _LOGGER.debug("Recording: the opening keyframe is cut short")
                return False

        await asyncio.sleep(settle)
        return not self._stopped and not self.waiting_for_keyframe

    def _setup_media(self) -> None:
        """Start the MP4 writer thread."""
        self._writer = EncodedVideoMp4Writer(self._output_path)
        self._writer.start()

    def _setup_video_receiver(self, receiver: Any) -> None:
        """Send the receiver's encoded frames to the writer, undecoded."""
        writer = self._writer
        if writer is None or not install_encoded_frame_tap(receiver, writer.put):
            # Never fall back to decoding: that is what exhausted memory.
            raise RuntimeError("cannot tap the camera's encoded video")
        self._receiver = receiver

    async def _async_close_media(self) -> None:
        """Finalize the MP4 (blocking file I/O, so in an executor)."""
        writer = self._writer
        if writer is not None:
            await self._coordinator.hass.async_add_executor_job(writer.close)
            self._final_stats = writer.stats
            self._writer = None
            _LOGGER.debug(
                "Recording writer closed: %d frames", writer.frames_written
            )


class RecordingManager:
    """Manages recording lifecycle: motion triggers, file management, retention, and continuous mode.

    Owns the full lifecycle from motion trigger through file cleanup.
    Enforces single active session, disk space checks, and duration limits.
    Continuous recording while the camera is on its charger is opt-in.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: TuyaPeepholeCoordinator,
    ) -> None:
        """Initialize the recording manager.

        Args:
            hass: Home Assistant instance.
            coordinator: The Tuya Peephole coordinator instance.
        """
        self._hass = hass
        self._coordinator = coordinator
        self._active_session: RecordingSession | None = None
        self._starting = False
        self._start_task: asyncio.Task[Any] | None = None
        self._closed = False
        self._continuous_session: RecordingSession | None = None
        self._wake_task: asyncio.Task[Any] | None = None
        self._recording_task: asyncio.Task[Any] | None = None
        self._watchdog_unsub: Callable[..., None] | None = None
        self._stop_timer_unsub: Callable[..., None] | None = None
        self._cleanup_unsub: Callable[..., None] | None = None
        self._motion_unsub: Callable[..., None] | None = None
        self._continuous_task: asyncio.Task[Any] | None = None
        self._continuous_reconnect_delay = CONTINUOUS_RECONNECT_MIN
        self._storage_path = recordings_root(hass) / coordinator.device_id
        self._retention_days = RETENTION_DAYS
        self._duration = RECORDING_DURATION
        self._recording_enabled = True
        self._continuous_enabled = False

    @property
    def is_recording(self) -> bool:
        """Return True while a recording is being started or is running."""
        return self._starting or self._active_session is not None

    @property
    def continuous_enabled(self) -> bool:
        """Return True if continuous recording on the charger is allowed.

        It is off unless the user turned it on, and turning automatic
        recording off disables it too.
        """
        return self._recording_enabled and self._continuous_enabled

    async def async_setup(self) -> None:
        """Set up the recording manager: create storage, register callbacks, schedule cleanup."""
        if not AIORTC_AVAILABLE:
            _LOGGER.warning(
                "aiortc not installed -- recording manager disabled"
            )
            return

        # Create storage directory
        await self._hass.async_add_executor_job(
            lambda: self._storage_path.mkdir(parents=True, exist_ok=True)
        )

        # Register motion callback
        self._motion_unsub = self._coordinator.register_motion_callback(
            self._on_motion_event
        )

        # Schedule daily retention cleanup
        self._cleanup_unsub = async_track_time_interval(
            self._hass,
            self._async_cleanup_recordings,
            timedelta(hours=24),
        )

        # Run initial cleanup
        self._hass.async_create_task(self._async_cleanup_recordings())

        _LOGGER.debug(
            "Recording manager set up, storage: %s", self._storage_path
        )

    def update_options(
        self,
        retention_days: int,
        duration: int,
        enabled: bool,
        continuous: bool = False,
    ) -> None:
        """Update recording options from OptionsFlow.

        Args:
            retention_days: Number of days to retain recordings.
            duration: Recording duration in seconds.
            enabled: Whether automatic recording (on motion, and
                continuous if allowed) is enabled.
            continuous: Whether to record continuously while the
                camera is on its charger.
        """
        self._retention_days = retention_days
        self._duration = duration
        self._recording_enabled = enabled
        self._continuous_enabled = continuous

    def _on_motion_event(self) -> None:
        """Handle motion event from coordinator -- schedule recording start."""
        if not self._recording_enabled or self.is_recording or self._closed:
            return
        self._hass.async_create_task(self.async_start_recording())

    def _fire_failed(self, reason: str, path: Path | str | None = None) -> None:
        """Tell automations that a requested clip will not appear."""
        data: dict[str, Any] = {
            "device_id": self._coordinator.device_id,
            "reason": reason,
        }
        if path is not None:
            data["path"] = str(path)
        self._hass.bus.async_fire(EVENT_RECORDING_FAILED, data)

    async def async_start_recording(
        self, duration: int | None = None, filename: str | None = None
    ) -> bool:
        """Record one clip.

        Opens a stream to the camera, waking it if needed, and returns once
        the camera delivers pictures. The clip is finalized `duration`
        seconds later and announced with EVENT_RECORDING_SAVED; a clip that
        cannot be made is announced with EVENT_RECORDING_FAILED.

        Args:
            duration: Clip length in seconds (defaults to the configured one).
            filename: Full path of the MP4 to write. Defaults to a dated
                file under the recordings directory; only those are removed
                by the retention cleanup.

        Returns:
            True if recording started.
        """
        if self._closed:
            return False
        if self.is_recording:
            _LOGGER.debug("Already recording, skipping")
            self._fire_failed("already_recording", filename)
            return False
        self._starting = True
        self._start_task = asyncio.current_task()
        try:
            return await self._async_start_recording(duration, filename)
        finally:
            self._starting = False
            self._start_task = None

    async def _async_wake(self) -> None:
        """Wake the camera; a failure only delays its answer."""
        try:
            await self._coordinator.async_wake_camera(force=True)
        except Exception:  # noqa: BLE001 - never breaks a recording
            _LOGGER.debug("Wake before recording failed", exc_info=True)

    async def _async_start_recording(
        self, duration: int | None, filename: str | None
    ) -> bool:
        """Prepare the file, open a stream and schedule the end of the clip."""
        now = dt_util.now()
        if filename:
            final_path = Path(filename)
        else:
            final_path = (
                self._storage_path
                / now.strftime("%Y-%m-%d")
                / (
                    f"{self._coordinator.device_id}"
                    f"_{now.strftime('%Y%m%d_%H%M%S')}.mp4"
                )
            )
        target_dir = final_path.parent
        # .tmp suffix until finalized, for crash safety
        tmp_path = str(final_path) + ".tmp"

        def _prepare() -> int | None:
            if final_path.exists():
                return None
            target_dir.mkdir(parents=True, exist_ok=True)
            return shutil.disk_usage(str(target_dir)).free

        try:
            free = await self._hass.async_add_executor_job(_prepare)
        except OSError:
            _LOGGER.warning(
                "Cannot record to %s", target_dir, exc_info=True
            )
            self._fire_failed("storage_error", final_path)
            return False
        if free is None:
            _LOGGER.warning("Not recording over %s", final_path)
            self._fire_failed("file_exists", final_path)
            return False
        if free < MIN_FREE_SPACE_MB * 1024 * 1024:
            _LOGGER.warning(
                "Insufficient disk space for recording: %dMB free (need %dMB)",
                free // (1024 * 1024),
                MIN_FREE_SPACE_MB,
            )
            self._fire_failed("disk_full", final_path)
            return False

        # Wake the camera in the background and offer a stream straight
        # away. The wake confirmation can come late, or not at all, from a
        # camera that already answers, so waiting for it only delays the
        # clip; the offer is repeated below until the camera answers.
        if self._coordinator.camera_state != CameraState.AWAKE and (
            self._wake_task is None or self._wake_task.done()
        ):
            self._wake_task = self._hass.async_create_task(self._async_wake())
        # The cached stream config holds auth tokens that expire
        self._coordinator.api.invalidate_cache()

        loop = asyncio.get_running_loop()
        started_at = loop.time()
        session: RecordingSession | None = None
        reason = "no_answer"
        attempts = len(RECORDING_START_ATTEMPTS)
        attempt = 0
        for attempt, (answer_timeout, frame_timeout) in enumerate(
            RECORDING_START_ATTEMPTS, start=1
        ):
            candidate = RecordingSession(self._coordinator, tmp_path)
            try:
                started = await candidate.async_start(
                    answer_timeout=answer_timeout
                )
                clean = started and await candidate.async_wait_clean_start(
                    frame_timeout, RECORDING_SETTLE_TIME
                )
            except BaseException as err:
                # Cancelled (unload, shutdown, continuous mode switched
                # off) or failed: leave no stream and no partial file
                await self._async_discard(candidate, tmp_path)
                self._fire_failed(
                    "cancelled"
                    if isinstance(err, asyncio.CancelledError)
                    else "error",
                    final_path,
                )
                raise
            if not started:
                reason = "no_answer"
                _LOGGER.debug(
                    "Recording: no stream from the camera (attempt %d of %d)",
                    attempt,
                    attempts,
                )
                continue
            if clean:
                session = candidate
                break
            if (
                attempt == attempts
                and candidate.frames_written
                and not candidate.is_stopped
            ):
                # Better a clip with a damaged start than no clip
                _LOGGER.warning(
                    "Recording starts with damaged pictures: every "
                    "stream opened with a cut keyframe or lost packets"
                )
                session = candidate
                break
            reason = "damaged_start" if candidate.frames_written else "no_video"
            _LOGGER.debug(
                "Recording: %s (attempt %d of %d)", reason, attempt, attempts
            )
            await self._async_discard(candidate, tmp_path)

        if session is None:
            _LOGGER.warning("Recording did not start: %s", reason)
            self._fire_failed(reason, final_path)
            return False

        self._active_session = session
        dur = duration or self._duration

        # Schedule stop after duration
        self._stop_timer_unsub = async_call_later(
            self._hass,
            dur,
            self._async_stop_recording_cb,
        )

        # Schedule watchdog at 2x duration to kill stale sessions
        self._watchdog_unsub = async_call_later(
            self._hass,
            dur * RECORDING_WATCHDOG_MULTIPLIER,
            self._async_watchdog_cb,
        )

        _LOGGER.info(
            "Recording started: %s (duration=%ds, stream ready after "
            "%.1fs, attempt %d)",
            final_path.name,
            dur,
            loop.time() - started_at,
            attempt,
        )
        return True

    async def _async_discard(
        self, session: RecordingSession, tmp_path: str
    ) -> None:
        """Stop a stream that will not be used and remove its file."""
        await session.async_stop()
        await self._hass.async_add_executor_job(
            lambda: Path(tmp_path).unlink(missing_ok=True)
        )

    async def _async_stop_recording_cb(self, _now: Any = None) -> None:
        """Stop the active recording session (called by timer)."""
        # Cancel watchdog timer
        if self._watchdog_unsub is not None:
            self._watchdog_unsub()
            self._watchdog_unsub = None

        # Cancel stop timer (in case called manually)
        if self._stop_timer_unsub is not None:
            self._stop_timer_unsub()
            self._stop_timer_unsub = None

        session = self._active_session
        if session is None:
            return

        self._active_session = None
        await session.async_stop()
        stats = session.stats

        # Rename .tmp to .mp4 for crash safety (via executor for disk I/O)
        tmp_path = Path(session._output_path)
        final_path = Path(str(tmp_path).removesuffix(".tmp"))

        def _finalize() -> int | None:
            if not tmp_path.exists():
                return None
            if not stats.frames:
                tmp_path.unlink()
                return None
            tmp_path.rename(final_path)
            return final_path.stat().st_size

        try:
            size = await self._hass.async_add_executor_job(_finalize)
        except OSError:
            _LOGGER.warning(
                "Cannot finalize recording %s", final_path, exc_info=True
            )
            self._fire_failed("storage_error", final_path)
            return
        if size is None:
            _LOGGER.warning("Recording holds no video: %s", final_path.name)
            self._fire_failed("no_video", final_path)
            return

        _LOGGER.info(
            "Recording saved: %s (%s %dx%d, %d frames, %.1f s, %d KB)",
            final_path.name,
            stats.codec,
            stats.width,
            stats.height,
            stats.frames,
            stats.seconds,
            size // 1024,
        )
        # Lets automations pick the clip up (add it to a gallery, send a
        # notification) without polling the directory.
        self._hass.bus.async_fire(
            EVENT_RECORDING_SAVED,
            {
                "device_id": self._coordinator.device_id,
                "path": str(final_path),
                "filename": final_path.name,
                "duration": round(stats.seconds, 1),
                "size": size,
                "frames": stats.frames,
                "codec": stats.codec,
            },
        )

    async def _async_watchdog_cb(self, _now: Any = None) -> None:
        """Kill stale recording session (watchdog timer expired)."""
        if self._active_session is not None:
            _LOGGER.warning(
                "Recording watchdog triggered, killing stale session"
            )
            await self._async_stop_recording_cb()

    async def _async_cleanup_recordings(self, _now: Any = None) -> None:
        """Delete recordings older than retention period and remove empty date directories."""
        cutoff = dt_util.now() - timedelta(days=self._retention_days)
        storage = self._storage_path

        def _cleanup() -> int:
            deleted = 0
            if not storage.exists():
                return 0
            # Delete expired recordings
            for mp4 in storage.rglob("*.mp4"):
                try:
                    if mp4.stat().st_mtime < cutoff.timestamp():
                        mp4.unlink()
                        deleted += 1
                        _LOGGER.debug(
                            "Deleted expired recording: %s", mp4.name
                        )
                except OSError:
                    _LOGGER.debug(
                        "Error deleting recording: %s",
                        mp4,
                        exc_info=True,
                    )
            # Also clean up partial .tmp files older than cutoff
            for tmp in storage.rglob("*.tmp"):
                try:
                    if tmp.stat().st_mtime < cutoff.timestamp():
                        tmp.unlink()
                        _LOGGER.debug(
                            "Deleted partial recording: %s", tmp.name
                        )
                except OSError:
                    pass
            # Remove empty date directories
            for d in storage.iterdir():
                if d.is_dir():
                    try:
                        if not any(d.iterdir()):
                            d.rmdir()
                    except OSError:
                        pass
            return deleted

        deleted = await self._hass.async_add_executor_job(_cleanup)
        if deleted > 0:
            _LOGGER.info(
                "Retention cleanup: deleted %d expired recordings",
                deleted,
            )

    async def async_start_continuous(self) -> None:
        """Start continuous recording mode (charging camera, opt-in).

        Creates a background task that maintains a persistent recording
        session with exponential backoff reconnect on failures.
        """
        if self._continuous_task is not None:
            _LOGGER.debug("Continuous recording already running")
            return

        self._continuous_task = self._hass.async_create_task(
            self._continuous_recording_loop()
        )
        _LOGGER.info("Continuous recording mode started")

    async def _continuous_recording_loop(self) -> None:
        """Background loop for continuous recording with reconnect.

        Records in 1-hour segments to avoid huge files. Reconnects with
        exponential backoff on failures. Stops when camera is unplugged.
        """
        try:
            while self._coordinator.is_charging and self.continuous_enabled:
                try:
                    if self.is_recording:
                        # A requested clip is being made: wait for it
                        await asyncio.sleep(5)
                        continue
                    # Start a long recording session (1-hour segments)
                    started = await self.async_start_recording(
                        duration=3600
                    )
                    if started:
                        self._continuous_session = self._active_session
                        # Reset reconnect delay on success
                        self._continuous_reconnect_delay = (
                            CONTINUOUS_RECONNECT_MIN
                        )
                        # Wait for session to complete (timer will stop it)
                        while self._active_session is not None:
                            await asyncio.sleep(5)
                    else:
                        # Recording failed to start -- backoff and retry
                        _LOGGER.debug(
                            "Continuous recording: session failed, "
                            "retrying in %ds",
                            self._continuous_reconnect_delay,
                        )
                        await asyncio.sleep(
                            self._continuous_reconnect_delay
                        )
                        # Exponential backoff
                        self._continuous_reconnect_delay = min(
                            self._continuous_reconnect_delay * 2,
                            CONTINUOUS_RECONNECT_MAX,
                        )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    _LOGGER.exception(
                        "Continuous recording loop error, "
                        "retrying in %ds",
                        self._continuous_reconnect_delay,
                    )
                    await asyncio.sleep(
                        self._continuous_reconnect_delay
                    )
                    self._continuous_reconnect_delay = min(
                        self._continuous_reconnect_delay * 2,
                        CONTINUOUS_RECONNECT_MAX,
                    )
        except asyncio.CancelledError:
            _LOGGER.debug("Continuous recording cancelled")
            # Finalize its own segment, not a clip somebody asked for
            if (
                self._active_session is not None
                and self._active_session is self._continuous_session
            ):
                await self._async_stop_recording_cb()
        finally:
            self._continuous_session = None
            self._continuous_task = None
            _LOGGER.info("Continuous recording mode stopped")

    async def async_stop_continuous(self) -> None:
        """Stop continuous recording mode.

        Its current segment is finalized; a clip requested through the
        button, the action or motion goes on.
        """
        if self._continuous_task is not None:
            self._continuous_task.cancel()
            try:
                await self._continuous_task
            except asyncio.CancelledError:
                pass
            self._continuous_task = None

    async def async_teardown(self) -> None:
        """Clean up all recording manager resources.

        A clip being recorded is finalized and announced as saved; one
        that is still starting is dropped and announced as failed.
        """
        # Accept nothing new
        self._closed = True
        if self._motion_unsub is not None:
            self._motion_unsub()
            self._motion_unsub = None

        # Stop continuous mode
        if self._continuous_task is not None:
            self._continuous_task.cancel()
            try:
                await self._continuous_task
            except asyncio.CancelledError:
                pass
            self._continuous_task = None

        # Stop a clip that is still starting
        start_task = self._start_task
        if start_task is not None and start_task is not asyncio.current_task():
            start_task.cancel()
            try:
                await start_task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001 - reported by its caller
                pass

        # Stop active session
        if self._active_session is not None:
            await self._async_stop_recording_cb()

        # Stop waking the camera
        if self._wake_task is not None:
            self._wake_task.cancel()
            self._wake_task = None

        # Cancel cleanup timer
        if self._cleanup_unsub is not None:
            self._cleanup_unsub()
            self._cleanup_unsub = None

        # Cancel watchdog
        if self._watchdog_unsub is not None:
            self._watchdog_unsub()
            self._watchdog_unsub = None

        # Cancel stop timer
        if self._stop_timer_unsub is not None:
            self._stop_timer_unsub()
            self._stop_timer_unsub = None

        _LOGGER.debug("Recording manager teardown complete")
