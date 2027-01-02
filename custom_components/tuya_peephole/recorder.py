"""One non-blocking, extendable clip from the shared camera stream."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from homeassistant.core import HomeAssistant

from .const import EVENT_RECORDING_FAILED, EVENT_RECORDING_SAVED
from .mp4 import Mp4Writer
from .preroll import AccessUnit

COLD_TIMEOUT = 60
MAX_DURATION = 300
# A camera on weak power sends its first keyframe and stops. A clip with
# less video than this and a hole at least this long (between two pictures,
# or from the last one to the end) has failed.
MIN_VIDEO = 1.0
# Video is counted picture to picture, and a step longer than this counts
# as this much: lone pictures seconds apart are not seconds of video. A step
# that is a hole counts as none, or enough lone pictures would add up.
STEP = 0.2
# A step shorter than this counts as this much. Pictures are timed by their
# arrival, and those held up on the way (a reliable channel on weak Wi-Fi)
# arrive all at once: each of them is still a picture of video. They can
# have been held up only for as long as the hole before them lasted, so
# the pictures between two holes stand for no more than that hole and the
# time they took to arrive.
PICTURE = 0.04
# When the video stops before the clip ends, the file ends this long after
# the last picture instead of holding it for the seconds that are missing.
TAIL = 1.0
# At most one live batch being muxed and one waiting, independent of the
# initial history (shared references to the bounded ring, never copied).
MAX_PENDING_BYTES = 8 * 1024 * 1024
MAX_PENDING_UNITS = 512


def _video(step: float) -> float:
    """Seconds of video that the step from one picture to the next stands for."""
    if step >= MIN_VIDEO:
        return 0.0  # a hole
    return min(max(step, PICTURE), STEP)


class Clip:
    """Collect on the event loop and serialize all file operations off it."""

    def __init__(
        self,
        hass: HomeAssistant,
        filename: str,
        now: float,
        duration: int,
        history: list[AccessUnit],
        resume_at_keyframe: bool = False,
    ) -> None:
        self._hass = hass
        self._filename = filename
        self._called = now
        self._duration = duration
        self._history = history
        self._cold = not history
        # History that ends in a gap (reconnect, lost packet) continues
        # only from the next keyframe.
        self._need_key = self._cold or resume_at_keyframe
        self._finalizing = False
        self._first = history[0] if history else None
        self._last: float | None = None  # newest picture
        self._pictures = len(history)
        self._video = 0.0  # seconds of it, see _note()
        self._hole = 0.0  # longest time without a picture
        self._run = 0.0  # video counted since the last hole
        self._room = 0.0  # the most that it can be
        for unit in history:
            self._note(unit.time)
        self._end = now + duration
        if self._first is not None:
            self._end = min(self._end, self._first.time + MAX_DURATION)
        self._pending: list[AccessUnit] = []
        self._bytes = 0
        self._changed = asyncio.Event()
        self._failure: str | None = None
        self._live = 0  # pictures accepted since the call
        self._restart = False

    def extend(self, now: float, duration: int) -> bool:
        """Keep the original path and start, never shorten a recording.

        Returns False once the file is being published: the caller then
        starts a clip of its own instead of losing the request.
        """
        if self._finalizing or self._failure:
            return False
        if self._first is not None and now >= self._first.time + MAX_DURATION:
            # As long as it may be. Its last pictures may still be on their
            # way to the file, but it takes no more.
            return False
        if self._first is None and now >= self._called + COLD_TIMEOUT:
            # About to fail for the lack of a keyframe: it takes none now
            return False
        self._end = max(self._end, now + duration)
        if self._first is not None:
            self._end = min(self._end, self._first.time + MAX_DURATION)
        return True

    def _note(self, time: float) -> None:
        """Count the video and the holes up to the picture that came at `time`."""
        if self._last is not None:
            step = time - self._last
            self._hole = max(self._hole, step)
            if step >= MIN_VIDEO:
                # A hole. What comes after it may have been held up for as
                # long as it lasted.
                self._run, self._room = 0.0, step
            else:
                self._room += max(step, 0.0)
                run = min(self._run + _video(step), self._room)
                self._video += run - self._run
                self._run = run
        self._last = time

    def fail(self, reason: str) -> None:
        """Wake the writer for an orderly abort, including during unload."""
        self._failure = reason
        self._changed.set()

    def feed(self, unit: AccessUnit) -> None:
        """Accept live pictures even while preparing or writing the history."""
        if self._failure or self._finalizing:
            return
        if self._first is None:
            if not unit.keyframe or unit.time > self._called + COLD_TIMEOUT:
                return
            self._first = unit
            self._end = max(self._end, unit.time + self._duration)
        if unit.time > self._end:
            self._need_key = True
            return
        # The parser restarts at a self-contained keyframe per connection.
        # An MP4 track has just one codec configuration. Leave a gap if a
        # reconnect delivers a different one instead of corrupting the file.
        if unit.config != self._first.config or unit.codec != self._first.codec:
            if self._live or not unit.keyframe or self._cold:
                self._need_key = True
                return
            # All the file holds is history from before a reconnect, and the
            # camera came back with another format, which one MP4 track
            # cannot continue. Rather than save only the past, start the
            # clip over from here, as if there had been no history.
            self._restart = self._cold = True
            self._history = []  # not yet written, or already in the file
            self._last = None
            self._pictures = 0
            self._video = self._hole = self._run = self._room = 0.0
            self._first = unit
            self._end = max(self._end, unit.time + self._duration)
        if self._need_key and not unit.keyframe:
            return
        self._need_key = False
        self._live += 1
        self._bytes += len(unit.data)
        if self._bytes > MAX_PENDING_BYTES or len(self._pending) >= MAX_PENDING_UNITS:
            self.fail("Recording writer fell behind")
            return
        self._pending.append(unit)
        self._note(unit.time)
        self._pictures += 1
        self._changed.set()

    async def _job(self, func: Callable[..., Any], *args: Any) -> Any:
        """Never race cleanup against an executor job during cancellation."""
        # HA cancels its tracked executor futures directly at shutdown.
        # Keep this future private so shield also protects the actual I/O.
        job = asyncio.get_running_loop().run_in_executor(None, func, *args)
        try:
            return await asyncio.shield(job)
        except asyncio.CancelledError:
            if self._finalizing:
                # Atomic publication may already have succeeded. The file's
                # actual outcome determines which event to send.
                return await job
            await asyncio.gather(job, return_exceptions=True)
            raise

    async def _write(self, writer: Mp4Writer) -> None:
        """Drain bounded batches until the current (possibly extended) end."""
        loop = asyncio.get_running_loop()
        if self._history:
            await self._job(writer.write, self._history)
            self._history = []
        while not self._failure:
            if self._restart:
                self._restart = False
                await self._job(writer.restart)
                continue
            if self._pending:
                batch, self._pending = self._pending, []
                self._bytes = 0
                await self._job(writer.write, batch)
                del batch
                continue
            deadline = self._end if self._first else self._called + COLD_TIMEOUT
            if loop.time() >= deadline:
                if self._first is None:
                    self.fail("Timed out waiting for a complete keyframe")
                return
            self._changed.clear()
            try:
                async with asyncio.timeout_at(deadline):
                    await self._changed.wait()
            except TimeoutError:
                # A second call may have extended the deadline.
                continue

    async def async_run(self, start: Callable[[], None]) -> None:
        """Validate the path before waking a cold camera, then publish one event."""
        writer = Mp4Writer(self._hass, self._filename)
        try:
            await self._job(writer.prepare)
            if not self._failure:
                start()
                await self._write(writer)
            if self._failure:
                return
            first = self._first
            assert first is not None
            end = self._end
            last = first.time if self._last is None else self._last
            if self._video < MIN_VIDEO and max(self._hole, end - last) >= MIN_VIDEO:
                count = self._pictures
                self.fail(
                    f"Video stopped after {count} picture{'' if count == 1 else 's'}"
                )
                return
            end = min(end, last + TAIL)
            self._finalizing = True
            size = await self._job(writer.finish, end)
        except asyncio.CancelledError:
            self.fail("Recording cancelled")
            raise
        except FileExistsError:
            self.fail("File already exists")
        except PermissionError:
            self.fail("Path is not allowed or not writable")
        except Exception as err:  # noqa: BLE001 - report muxer and filesystem failures
            self.fail(f"Recording failed ({type(err).__name__})")
        else:
            self._failure = None  # success wins over unload during finish()
            self._hass.bus.async_fire(
                EVENT_RECORDING_SAVED,
                {
                    "path": self._filename,
                    "duration": end - first.time,
                    "lookback": max(0.0, self._called - first.time),
                    "size": size,
                    "cold": self._cold,
                    "delay": max(0.0, first.time - self._called),
                    "pictures_after_call": self._live,
                },
            )
        finally:
            if self._failure:
                try:
                    await self._job(writer.abort)
                finally:
                    self._hass.bus.async_fire(
                        EVENT_RECORDING_FAILED,
                        {"path": self._filename, "reason": self._failure},
                    )
