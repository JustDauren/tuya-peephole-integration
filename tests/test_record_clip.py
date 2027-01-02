"""Standby, wake, camera sharing and asynchronous clip lifecycle."""

from __future__ import annotations

import asyncio
import threading
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from custom_components.tuya_peephole import live_stream as ls
from custom_components.tuya_peephole import recorder, snapshot
from custom_components.tuya_peephole.camera import TuyaPeepholeCamera
from custom_components.tuya_peephole.const import (
    EVENT_RECORDING_FAILED,
    EVENT_RECORDING_SAVED,
)
from custom_components.tuya_peephole.preroll import AccessUnitParser

_PICTURES = AccessUnitParser().feed(
    (Path(__file__).parent / "fixtures" / "camera_hevc.h265").read_bytes(), 0
)
_WAIT = 3


class _Session:
    """Expose the two independent outputs of the shared receiver."""

    def __init__(self, coordinator, use_relays, datachannel=False):
        self.live = coordinator.live_stream
        self.use_relays = use_relays
        self.datachannel = datachannel
        self.frames = asyncio.Queue()
        self.ended = self.stopped = self.connected = self.decoding = False
        self.decoded = 10
        self._coord = coordinator

    async def async_start(self):
        assert self._coord.camera_lock.locked()
        assert all(previous.stopped for previous in self._coord.sessions)
        self._coord.sessions.append(self)
        self.connected = self._coord.connect
        return self.connected

    def send(self, index=0, offset=0):
        unit = replace(
            _PICTURES[index], time=asyncio.get_running_loop().time() + offset
        )
        self.live.on_packet()
        self.live.on_unit(unit)
        self.frames.put_nowait(index if self.decoding else None)
        return unit

    def disconnect(self):
        self.ended = True
        self.frames.put_nowait(None)

    async def async_next_frame(self, timeout):
        return await self.frames.get()

    async def async_video_packets(self):
        return 1

    async def async_stop(self):
        await asyncio.sleep(0)
        self.stopped = True


@pytest.fixture
def coord(mock_recording_coordinator, monkeypatch):
    coordinator = mock_recording_coordinator
    coordinator.connect = True
    coordinator.sessions = []
    coordinator.hass.async_create_background_task = lambda coro, name: (
        asyncio.create_task(coro, name=name)
    )
    coordinator.hass.async_add_executor_job = asyncio.to_thread
    coordinator.live_stream = ls.LiveStream(coordinator)
    monkeypatch.setattr(ls, "LiveSession", _Session)
    monkeypatch.setattr(ls, "frame_to_jpeg", MagicMock(return_value=b"jpeg"))
    monkeypatch.setattr(ls, "LIVE_IDLE_TIMEOUT", 0.01)
    # The pause after a connection that was cut short has its own tests
    monkeypatch.setattr(ls, "SHORT_SESSION", 0)
    # Pictures here are few and seconds apart. Whether a clip holds enough
    # video has its own tests, which set this themselves.
    monkeypatch.setattr(recorder, "MIN_VIDEO", 0)
    return coordinator


async def _until(predicate):
    async with asyncio.timeout(_WAIT):
        while not predicate():
            await asyncio.sleep(0.001)


async def _standby(coord):
    coord.live_stream.configure(True, 15)
    await _until(lambda: coord.sessions)
    return coord.sessions[0]


async def _event(coord, name):
    await _until(lambda: coord.live_stream._recording is None)
    fire = coord.hass.bus.async_fire
    fire.assert_called_once()
    event, data = fire.call_args.args
    assert event == name
    return data


@pytest.mark.asyncio
async def test_standby_demand_and_diagnostics(coord):
    live = coord.live_stream
    camera = TuyaPeepholeCamera(coord)
    assert not live.active
    first = await _standby(coord)
    assert not first.decoding
    live.warm_up(10)
    first.send()
    await asyncio.sleep(0)
    ls.frame_to_jpeg.assert_not_called()
    attrs = camera.extra_state_attributes
    assert attrs["standby_stream"] and attrs["video_arriving"]
    assert attrs["last_video_packet"].endswith("+00:00")
    assert attrs["reconnects"] == 0
    with live.open() as viewer:
        assert first.decoding
        first.send(1)
        assert await asyncio.wait_for(viewer.async_next_jpeg(), _WAIT) == b"jpeg"
    assert not first.decoding and live.last_jpeg is None
    snap = asyncio.create_task(snapshot.async_capture_snapshot(coord))
    await _until(lambda: first.decoding)
    first.send(2)
    assert await asyncio.wait_for(snap, _WAIT) == b"jpeg"
    assert not first.decoding and len(coord.sessions) == 1
    first.disconnect()
    await _until(lambda: len(coord.sessions) == 2)
    # The pictures from before the reconnect stay available to a clip
    assert not live.video_arriving and live._ring.snapshot(0)
    attrs = camera.extra_state_attributes
    assert attrs["reconnects"] == 1 and attrs["last_session_seconds"] >= 0
    assert attrs["last_result"] == "video"
    assert attrs["last_video_packet"] is not None
    live.configure(False, 15)
    await _until(lambda: coord.sessions[-1].stopped)
    assert not live.active
    await live.async_shutdown()


@pytest.mark.asyncio
async def test_disabling_standby_keeps_viewer(coord):
    live = coord.live_stream
    first = await _standby(coord)
    with live.open() as viewer:
        live.configure(False, 15)
        first.send()
        assert await asyncio.wait_for(viewer.async_next_jpeg(), _WAIT) == b"jpeg"
        assert len(coord.sessions) == 1
    await _until(lambda: first.stopped)


@pytest.mark.asyncio
async def test_standby_backoff_caps_and_resets_on_encoded_video(coord, monkeypatch):
    live = coord.live_stream
    delays = []

    async def backoff(delay):
        delays.append(delay)
        if len(delays) == 8:
            coord.connect = True
        if len(delays) == 9:
            await asyncio.Event().wait()

    monkeypatch.setattr(live, "_async_backoff", backoff)
    coord.connect = False
    live.configure(True, 15)
    await _until(lambda: coord.sessions and coord.sessions[-1].connected)
    assert delays == [5, 10, 20, 40, 80, 160, 320, 640]
    assert len(coord.sessions) == 8 * ls.LIVE_ATTEMPTS + 1
    session = coord.sessions[-1]
    session.send()
    coord.connect = False
    session.disconnect()
    await _until(lambda: len(delays) == 9)
    assert delays[-1] == 5
    assert coord.async_wake_camera.await_count == len(coord.sessions)
    await live.async_shutdown()
    assert not coord.camera_lock.locked()


@pytest.mark.asyncio
async def test_backoff_survives_mqtt_loss_and_clip_interrupts_wait(coord, tmp_path):
    live = coord.live_stream
    coord.mqtt_client.is_connected = False
    live.configure(True, 15)
    await asyncio.sleep(0.02)
    assert live.active and not coord.sessions
    coord.mqtt_client.is_connected = True
    live.record_clip(str(tmp_path / "wake.mp4"), 0.05, 0)
    await _until(lambda: coord.sessions)
    coord.sessions[0].send()
    assert (await _event(coord, EVENT_RECORDING_SAVED))["cold"]
    await live.async_shutdown()


@pytest.mark.asyncio
async def test_hot_clip_extends_once_and_survives_reconnect(
    coord, tmp_path, monkeypatch
):
    av = pytest.importorskip("av")
    path = tmp_path / "hot.mp4"
    live = coord.live_stream
    session = await _standby(coord)
    session.send(0, -14)
    session.send(0, -8)
    session.send(1, -6)
    session.send(6, -2)
    session.send(7, -0.1)
    live.record_clip(str(path), 0.12, 5)
    assert not path.exists()
    session.send(8)
    live.record_clip(str(tmp_path / "ignored.mp4"), 0.35, 10)
    live.record_clip(str(tmp_path / "also-ignored.mp4"), 0.01, 0)
    # Neither a timed-out snapshot nor the last viewer should steal the lock.
    monkeypatch.setattr(snapshot, "SNAPSHOT_NO_FRAME_TIMEOUT", 0.02)
    with live.open():
        live.configure(False, 15)
    assert await asyncio.wait_for(snapshot.async_capture_snapshot(coord), _WAIT) is None
    assert live.active and not session.stopped and not session.decoding
    session.disconnect()
    await _until(lambda: len(coord.sessions) == 2)
    coord.sessions[-1].send(0)
    data = await _event(coord, EVENT_RECORDING_SAVED)
    assert list(tmp_path.iterdir()) == [path]
    assert data["path"] == str(path)
    assert data["size"] == path.stat().st_size
    assert data["cold"] is False and data["delay"] == 0
    assert data["lookback"] == pytest.approx(8, abs=0.1)
    assert data["duration"] == pytest.approx(data["lookback"] + 0.35, abs=0.05)
    with av.open(path) as clip:
        frames = list(clip.decode(video=0))
        assert len(frames) == 6
        assert all(not frame.is_corrupt for frame in frames)
    await live.async_shutdown()
    assert not live.active and not coord.camera_lock.locked()


@pytest.mark.asyncio
async def test_cold_waits_for_key_and_negotiates_during_wake(
    coord, tmp_path, monkeypatch
):
    monkeypatch.setattr(ls, "WAKE_HEAD_START", 0.01)
    waiting = asyncio.Event()

    async def unconfirmed(force):
        assert force
        waiting.set()
        await asyncio.Event().wait()

    coord.async_wake_camera.side_effect = unconfirmed
    live = coord.live_stream
    live.record_clip(str(tmp_path / "cold.mp4"), 0.1, 10)
    await _until(lambda: waiting.is_set() and coord.sessions)
    session = coord.sessions[0]
    session.send(2)
    await asyncio.sleep(0.12)
    assert live._recording is not None and not session.decoding
    session.send(0)
    session.send(1)
    data = await _event(coord, EVENT_RECORDING_SAVED)
    assert data["lookback"] == 0 and data["cold"] is True
    assert data["delay"] >= 0.12 and data["duration"] == pytest.approx(0.1)
    ls.frame_to_jpeg.assert_not_called()
    await live.async_shutdown()


@pytest.mark.asyncio
async def test_overflow_fails_instead_of_growing(coord, tmp_path, monkeypatch):
    monkeypatch.setattr(recorder, "MAX_PENDING_UNITS", 1)
    live = coord.live_stream
    path = tmp_path / "overflow.mp4"
    live.record_clip(str(path), 20, 0)
    await _until(lambda: coord.sessions)
    coord.sessions[0].send()
    coord.sessions[0].send(1)
    data = await _event(coord, EVENT_RECORDING_FAILED)
    assert data == {"path": str(path), "reason": "Recording writer fell behind"}
    assert not list(tmp_path.iterdir())
    await live.async_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["timeout", "denied", "unload", "existing"])
async def test_failure_event_and_cleanup(coord, tmp_path, monkeypatch, reason):
    live = coord.live_stream
    path = tmp_path / "clip.mp4"
    if reason == "timeout":
        monkeypatch.setattr(recorder, "COLD_TIMEOUT", 0.05)
    elif reason == "denied":
        coord.hass.config.is_allowed_path.return_value = False
    elif reason == "existing":
        path.write_bytes(b"keep")
    live.record_clip(str(path), 1, 0)
    if reason == "unload":
        await _until(lambda: coord.sessions)
        coord.sessions[0].send()
        await live.async_shutdown()
    data = await _event(coord, EVENT_RECORDING_FAILED)
    assert data["path"] == str(path) and data["reason"]
    if reason in ("denied", "existing"):
        coord.async_wake_camera.assert_not_called()
    if reason == "existing":
        assert path.read_bytes() == b"keep"
    else:
        assert not list(tmp_path.iterdir())
    await live.async_shutdown()
    assert not live.active and not coord.camera_lock.locked()


def test_duration_cap_includes_actual_preroll(mock_hass):
    clip = recorder.Clip(mock_hass, "/media/clip.mp4", 50, 10, [_PICTURES[0]])
    clip.extend(55, 300)
    assert clip._end == 300


@pytest.mark.asyncio
async def test_unload_during_atomic_publication_emits_only_saved(
    coord, tmp_path, monkeypatch
):
    finishing, release = asyncio.Event(), threading.Event()
    finish = recorder.Mp4Writer.finish
    loop = asyncio.get_running_loop()

    def delayed(writer, end):
        loop.call_soon_threadsafe(finishing.set)
        assert release.wait(_WAIT)
        return finish(writer, end)

    monkeypatch.setattr(recorder.Mp4Writer, "finish", delayed)
    live = coord.live_stream
    session = await _standby(coord)
    session.send()
    live.record_clip(str(tmp_path / "final.mp4"), 0.02, 1)
    await asyncio.wait_for(finishing.wait(), _WAIT)
    unload = asyncio.create_task(live.async_shutdown())
    await asyncio.sleep(0)
    live._recording.cancel()
    release.set()
    await asyncio.wait_for(unload, _WAIT)
    assert (await _event(coord, EVENT_RECORDING_SAVED))["size"] > 0


@pytest.mark.asyncio
async def test_snapshot_shares_clip_even_while_path_check_is_pending(
    coord, tmp_path, monkeypatch
):
    live = coord.live_stream
    standalone = MagicMock()
    monkeypatch.setattr(snapshot, "_async_capture_from_stream", standalone)
    live.record_clip(str(tmp_path / "shared.mp4"), 0.1, 0)
    image = asyncio.create_task(snapshot.async_capture_snapshot(coord))
    await _until(lambda: coord.sessions and coord.sessions[0].decoding)
    session = coord.sessions[0]
    session.send()
    assert await asyncio.wait_for(image, _WAIT) == b"jpeg"
    assert not session.decoding
    session.send(1)
    assert (await _event(coord, EVENT_RECORDING_SAVED))["cold"]
    standalone.assert_not_called()
    assert len(coord.sessions) == 1
    await live.async_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("disabled", [False, True])
async def test_stale_or_disabled_history_waits_for_another_key(
    coord, tmp_path, disabled
):
    live = coord.live_stream
    session = await _standby(coord)
    session.send(0, -10)
    if disabled:
        live.configure(True, 0)
        session.send()
    else:
        assert not live.video_arriving
    live.record_clip(str(tmp_path / "new-key.mp4"), 0.05, 10)
    session.send(1)
    session.send(6)
    data = await _event(coord, EVENT_RECORDING_SAVED)
    assert data["cold"] and data["lookback"] == 0
    await live.async_shutdown()


def test_incompatible_video_leaves_gap_until_matching_key(mock_hass):
    clip = recorder.Clip(mock_hass, "/media/clip.mp4", 0, 10, [_PICTURES[0]])
    clip.feed(_PICTURES[1])
    clip.feed(replace(_PICTURES[0], config=(b"changed",)))
    clip.feed(_PICTURES[2])
    clip.feed(_PICTURES[6])
    assert clip._pending == [_PICTURES[1], _PICTURES[6]]


@pytest.mark.asyncio
async def test_mqtt_recovery_resumes_standby_without_viewers(coord):
    live = coord.live_stream
    coord.mqtt_client.is_connected = False
    live.configure(True, 15)
    await _until(lambda: coord.camera_lock.locked())
    coord.mqtt_client.is_connected = True
    live.mqtt_reconnected()
    await _until(lambda: coord.sessions)
    assert not coord.sessions[0].decoding
    await live.async_shutdown()


@pytest.mark.asyncio
async def test_peer_failure_and_cancellation_share_hangup(mock_recording_coordinator):
    session = ls.LiveSession(mock_recording_coordinator)
    closing, release = asyncio.Event(), asyncio.Event()

    async def close():
        closing.set()
        await release.wait()

    session._pc = MagicMock()
    session._pc.close = MagicMock(side_effect=close)
    peer_failed = asyncio.create_task(session.async_stop())
    await asyncio.wait_for(closing.wait(), _WAIT)
    owner = asyncio.create_task(session.async_stop())
    await asyncio.sleep(0)
    owner.cancel()
    await asyncio.sleep(0)
    assert not owner.done()
    release.set()
    await asyncio.wait_for(peer_failed, _WAIT)
    with pytest.raises(asyncio.CancelledError):
        await owner
    session._pc.close.assert_called_once()


@pytest.mark.asyncio
async def test_clip_that_gets_one_picture_and_no_more_fails(
    coord, tmp_path, monkeypatch
):
    """A camera on weak power sends its first keyframe and stops. A file that
    holds that one picture, stretched over the seconds asked for, is not a
    recording."""
    monkeypatch.setattr(recorder, "MIN_VIDEO", 0.05)
    path = tmp_path / "one.mp4"
    live = coord.live_stream
    live.record_clip(str(path), 0.3, 10)
    await _until(lambda: coord.sessions)
    coord.sessions[0].send(0)
    data = await _event(coord, EVENT_RECORDING_FAILED)
    assert data == {"path": str(path), "reason": "Video stopped after 1 picture"}
    assert list(tmp_path.iterdir()) == []
    await live.async_shutdown()


@pytest.mark.asyncio
async def test_clip_whose_video_stops_early_says_how_much_it_holds(
    coord, tmp_path, monkeypatch
):
    """The event and the file tell the length of the video that is there,
    not of the time that was asked for."""
    av = pytest.importorskip("av")
    monkeypatch.setattr(recorder, "MIN_VIDEO", 0.05)
    monkeypatch.setattr(recorder, "TAIL", 0.02)
    path = tmp_path / "short.mp4"
    live = coord.live_stream
    live.record_clip(str(path), 0.6, 10)
    await _until(lambda: coord.sessions)
    session = coord.sessions[0]
    # Steps shorter than MIN_VIDEO, as in real video, and more than
    # MIN_VIDEO of them in all
    first = session.send(0)
    session.send(1, offset=0.03)
    last = session.send(1, offset=0.06)
    data = await _event(coord, EVENT_RECORDING_SAVED)
    held = last.time - first.time + 0.02
    assert held < 0.5
    assert data["duration"] == pytest.approx(held, abs=0.001)
    with av.open(str(path)) as clip:
        assert clip.duration / av.time_base == pytest.approx(held, abs=0.01)
    await live.async_shutdown()


@pytest.mark.asyncio
async def test_lone_pictures_seconds_apart_are_not_a_recording(
    coord, tmp_path, monkeypatch
):
    """Each new connection to a camera on weak power brings one more
    keyframe. The time between them is not video."""
    monkeypatch.setattr(recorder, "MIN_VIDEO", 0.05)
    monkeypatch.setattr(recorder, "STEP", 0.01)
    path = tmp_path / "lone.mp4"
    live = coord.live_stream
    live.record_clip(str(path), 0.6, 10)
    await _until(lambda: coord.sessions)
    session = coord.sessions[0]
    session.send(0)
    await asyncio.sleep(0.1)
    session.send(0)
    data = await _event(coord, EVENT_RECORDING_FAILED)
    assert data == {"path": str(path), "reason": "Video stopped after 2 pictures"}
    assert list(tmp_path.iterdir()) == []
    await live.async_shutdown()


@pytest.mark.asyncio
async def test_two_lone_pictures_late_in_a_clip_are_not_a_recording(
    coord, tmp_path, monkeypatch
):
    """The second lone picture may come near the end of the clip: what is
    left after it is short, but the clip still holds no video."""
    monkeypatch.setattr(recorder, "MIN_VIDEO", 0.05)
    monkeypatch.setattr(recorder, "STEP", 0.01)
    path = tmp_path / "late.mp4"
    live = coord.live_stream
    live.record_clip(str(path), 0.6, 10)
    await _until(lambda: coord.sessions)
    session = coord.sessions[0]
    session.send(0)
    await asyncio.sleep(0.57)  # the rest of the clip is shorter than MIN_VIDEO
    session.send(0)
    data = await _event(coord, EVENT_RECORDING_FAILED)
    assert data == {"path": str(path), "reason": "Video stopped after 2 pictures"}
    assert list(tmp_path.iterdir()) == []
    await live.async_shutdown()


@pytest.mark.asyncio
async def test_saved_event_counts_the_pictures_recorded_after_the_call(
    coord, tmp_path
):
    """With standby a clip can hold only the seconds before the call, when
    the camera stopped sending right then. The event must let an automation
    tell that from a clip that shows what happened next."""
    live = coord.live_stream
    session = await _standby(coord)
    session.send(0, -3)
    session.send(1, -2)
    session.send(2, -1)
    live.record_clip(str(tmp_path / "past.mp4"), 0.2, 5)
    data = await _event(coord, EVENT_RECORDING_SAVED)
    assert data["pictures_after_call"] == 0
    assert data["lookback"] == pytest.approx(3, abs=0.1)
    coord.hass.bus.async_fire.reset_mock()

    live.record_clip(str(tmp_path / "both.mp4"), 0.2, 5)
    session.send(3)
    session.send(4)
    data = await _event(coord, EVENT_RECORDING_SAVED)
    assert data["pictures_after_call"] == 2
    await live.async_shutdown()


@pytest.mark.asyncio
async def test_a_call_while_the_previous_clip_is_being_published_gets_its_own_clip(
    coord, tmp_path, monkeypatch
):
    """The finished clip can no longer be extended. The new request (a second
    visitor) must not vanish without a file and without an event."""
    finishing, release = asyncio.Event(), threading.Event()
    finish = recorder.Mp4Writer.finish
    loop = asyncio.get_running_loop()

    def delayed(writer, end):
        if not release.is_set():
            loop.call_soon_threadsafe(finishing.set)
            assert release.wait(_WAIT)
        return finish(writer, end)

    monkeypatch.setattr(recorder.Mp4Writer, "finish", delayed)
    live = coord.live_stream
    session = await _standby(coord)
    session.send(0)
    first, second = tmp_path / "first.mp4", tmp_path / "second.mp4"
    live.record_clip(str(first), 0.02, 1)
    await asyncio.wait_for(finishing.wait(), _WAIT)

    live.record_clip(str(second), 0.2, 1)
    release.set()
    await _until(lambda: coord.hass.bus.async_fire.call_count == 1)
    await asyncio.sleep(0.01)  # the first clip's task is over
    # The first clip, on its way out, must not take the second one with it
    session.send(0)
    session.send(1)

    await _until(lambda: coord.hass.bus.async_fire.call_count == 2)
    await _until(lambda: live._recording is None)
    saved = {
        call.args[1]["path"]: call.args[1]["pictures_after_call"]
        for call in coord.hass.bus.async_fire.call_args_list
        if call.args[0] == EVENT_RECORDING_SAVED
    }
    assert saved == {str(first): 0, str(second): 2}
    assert first.exists() and second.exists()
    assert live.active  # standby goes on
    await live.async_shutdown()


@pytest.mark.asyncio
async def test_unload_waits_for_a_replaced_clip_that_is_still_being_published(
    coord, tmp_path, monkeypatch
):
    """Unload must not return while a worker thread still writes a file."""
    finishing, release = asyncio.Event(), threading.Event()
    finish = recorder.Mp4Writer.finish
    loop = asyncio.get_running_loop()

    def delayed(writer, end):
        if not release.is_set():
            loop.call_soon_threadsafe(finishing.set)
            assert release.wait(_WAIT)
        return finish(writer, end)

    monkeypatch.setattr(recorder.Mp4Writer, "finish", delayed)
    live = coord.live_stream
    session = await _standby(coord)
    session.send(0)
    first = tmp_path / "first.mp4"
    live.record_clip(str(first), 0.02, 1)
    await asyncio.wait_for(finishing.wait(), _WAIT)
    live.record_clip(str(tmp_path / "second.mp4"), 5, 1)

    unload = asyncio.create_task(live.async_shutdown())
    await asyncio.sleep(0.05)
    assert not unload.done()  # the first file is not published yet
    release.set()
    await asyncio.wait_for(unload, _WAIT)
    assert first.exists()
    events = {
        call.args[0]: call.args[1]["path"]
        for call in coord.hass.bus.async_fire.call_args_list
    }
    assert events == {
        EVENT_RECORDING_SAVED: str(first),
        EVENT_RECORDING_FAILED: str(tmp_path / "second.mp4"),
    }


@pytest.mark.asyncio
async def test_many_lone_pictures_do_not_add_up_to_video(
    coord, tmp_path, monkeypatch
):
    """Standby on weak power joins again and again, and every join brings
    one keyframe. However many of them a long clip collects, the holes
    between them are not video."""
    monkeypatch.setattr(recorder, "MIN_VIDEO", 0.05)
    monkeypatch.setattr(recorder, "STEP", 0.01)
    path = tmp_path / "many.mp4"
    live = coord.live_stream
    live.record_clip(str(path), 0.8, 10)
    await _until(lambda: coord.sessions)
    session = coord.sessions[0]
    for _ in range(6):  # five holes, each a whole MIN_VIDEO of "video" before
        session.send(0)
        await asyncio.sleep(0.08)
    data = await _event(coord, EVENT_RECORDING_FAILED)
    assert data == {"path": str(path), "reason": "Video stopped after 6 pictures"}
    assert list(tmp_path.iterdir()) == []
    await live.async_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [0, 1])
async def test_one_burst_and_then_nothing_is_a_failed_recording(
    coord, tmp_path, monkeypatch, late
):
    """Eight pictures arrive at one moment and nothing follows, or one more
    picture after a hole. Counted one by one they would pass for video; the
    file would play an instant."""
    monkeypatch.setattr(recorder, "MIN_VIDEO", 0.05)
    monkeypatch.setattr(recorder, "STEP", 0.01)
    path = tmp_path / "burst.mp4"
    live = coord.live_stream
    live.record_clip(str(path), 0.8, 10)
    await _until(lambda: coord.sessions)
    for _ in range(8):
        coord.sessions[0].send(0)
    for _ in range(late):
        await asyncio.sleep(0.2)
        coord.sessions[0].send(0)
    data = await _event(coord, EVENT_RECORDING_FAILED)
    assert data == {
        "path": str(path),
        "reason": f"Video stopped after {8 + late} pictures",
    }
    assert list(tmp_path.iterdir()) == []
    await live.async_shutdown()


def test_a_clip_at_its_longest_cannot_be_extended(mock_hass):
    """Its last pictures may still be on their way to the file, but it takes
    no more: a request that comes now needs a clip of its own."""
    clip = recorder.Clip(mock_hass, "/media/clip.mp4", 50, 10, [_PICTURES[0]])
    assert clip.extend(299, 20) is True
    assert clip._end == 300
    assert clip.extend(300, 20) is False
    assert clip.extend(310, 20) is False
    assert clip._end == 300


def test_video_is_counted_step_by_step():
    assert recorder._video(0.066) == pytest.approx(0.066)  # 15 pictures a second
    assert recorder._video(0.5) == recorder.STEP  # a slow step: not all of it
    assert recorder._video(1.0) == 0.0  # a hole
    assert recorder._video(15.0) == 0.0
    # Pictures held up on the way arrive all at once: each is still a picture
    assert recorder._video(0.0) == recorder.PICTURE
    assert recorder._video(-0.001) == recorder.PICTURE


def test_video_that_arrives_in_bursts_after_stalls_is_a_recording(mock_hass):
    """A reliable channel on weak Wi-Fi stalls for a second and then hands
    over everything it held. By arrival times alone that is almost no video."""
    history = [
        replace(_PICTURES[0], time=cycle * 1.24 + picture * 0.005)
        for cycle in range(16)
        for picture in range(8)
    ]
    clip = recorder.Clip(mock_hass, "/media/clip.mp4", 20, 10, history)
    assert clip._hole >= recorder.MIN_VIDEO
    # Each burst after a stall stands for its seven steps; the first one,
    # with no stall before it in the history, for no more than it took
    assert clip._video == pytest.approx(15 * 7 * recorder.PICTURE + 0.035)


def test_one_burst_and_nothing_after_it_is_not_a_second_of_video(mock_hass):
    """Pictures that came within an eighth of a second, with no stall before
    them, are an eighth of a second in the file, however many they are."""
    history = [replace(_PICTURES[0], time=picture * 0.005) for picture in range(26)]
    clip = recorder.Clip(mock_hass, "/media/clip.mp4", 1, 10, history)
    assert clip._video == pytest.approx(0.125)


def test_a_lone_picture_long_after_a_burst_adds_no_video(mock_hass):
    """Nor does a picture five seconds later make the burst a second of
    video: the time between them is a hole."""
    history = [replace(_PICTURES[0], time=picture * 0.005) for picture in range(26)]
    history.append(replace(_PICTURES[0], time=5.125))
    clip = recorder.Clip(mock_hass, "/media/clip.mp4", 6, 10, history)
    assert clip._video == pytest.approx(0.125)
    assert clip._hole == pytest.approx(5.0)


def test_held_up_pictures_stand_for_no_more_than_the_stall_before_them(mock_hass):
    """Sixty pictures handed over at once after a stall of 1.2 seconds are
    1.2 seconds of video, not 2.4."""
    history = [replace(_PICTURES[0], time=0.0)]
    history += [replace(_PICTURES[0], time=1.2 + n * 0.001) for n in range(60)]
    clip = recorder.Clip(mock_hass, "/media/clip.mp4", 6, 10, history)
    assert clip._video == pytest.approx(1.2 + 0.059)


def test_a_clip_started_over_counts_its_video_from_nothing(mock_hass):
    """The camera came back with another format and the clip starts over
    from that picture. The stall its discarded history ended with is no
    stall before the new pictures."""
    history = [replace(_PICTURES[0], time=0.0), replace(_PICTURES[1], time=1.2)]
    clip = recorder.Clip(mock_hass, "/media/clip.mp4", 1.3, 10, history)
    changed = (b"changed",)
    clip.feed(replace(_PICTURES[0], config=changed, time=2.0))
    for n in range(1, 26):
        clip.feed(replace(_PICTURES[1], config=changed, time=2.0 + n * 0.005))
    assert clip._pictures == 26
    assert clip._video == pytest.approx(0.125)


def test_a_cold_clip_past_its_wait_for_a_keyframe_cannot_be_extended(mock_hass):
    """It is about to fail for the lack of a keyframe and takes no pictures
    any more: a request that comes now needs a clip of its own."""
    clip = recorder.Clip(mock_hass, "/media/clip.mp4", 50, 10, [])
    assert clip.extend(109, 20) is True
    assert clip.extend(110, 20) is False


def test_lone_pictures_in_the_history_are_no_video_however_many(mock_hass):
    history = [replace(_PICTURES[0], time=join * 15.0) for join in range(20)]
    clip = recorder.Clip(mock_hass, "/media/clip.mp4", 290, 10, history)
    assert clip._video == 0.0
