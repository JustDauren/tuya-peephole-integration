"""Tests for the shared live view (live_stream.py)."""

from __future__ import annotations

import asyncio
import json
from typing import ClassVar
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.tuya_peephole import live_stream as ls
from custom_components.tuya_peephole import snapshot
from custom_components.tuya_peephole.coordinator import TuyaPeepholeCoordinator
from custom_components.tuya_peephole.models import CameraState, TuyaMQTTMessage

_WAIT = 2  # fails a test that would otherwise hang


class _FakeSession:
    """Stands in for LiveSession; tests feed it frames."""

    created: ClassVar[list[_FakeSession]] = []
    starts = True
    connects = True
    preset: ClassVar[list[list[str]]] = []  # frames for each new session

    def __init__(self, coordinator, use_relays=False, datachannel=False):
        self.use_relays = use_relays
        self.datachannel = datachannel
        self.connected = False
        self.ended = False
        self.stopped = False
        self.decoded = 100
        self.frames: asyncio.Queue = asyncio.Queue()
        for frame in self.preset.pop(0) if self.preset else []:
            self.frames.put_nowait(frame)
        self.created.append(self)

    async def async_start(self):
        self.connected = self.connects
        return self.starts

    async def async_next_frame(self, timeout):
        try:
            return await asyncio.wait_for(self.frames.get(), 0.01)
        except TimeoutError:
            return None

    async def async_video_packets(self):
        return 0

    async def async_stop(self):
        await asyncio.sleep(0)
        self.stopped = True


@pytest.fixture
def sessions():
    _FakeSession.created = []
    _FakeSession.preset = []
    _FakeSession.starts = _FakeSession.connects = True
    with (
        patch.object(ls, "LiveSession", _FakeSession),
        patch.object(ls, "frame_to_jpeg", lambda frame: f"jpeg-{frame}".encode()),
        patch.object(ls, "LIVE_SILENCE_TIMEOUT", 0.05),
        patch.object(ls, "LIVE_START_SILENCE_TIMEOUT", 0.05),
        patch.object(ls, "LIVE_FIRST_SILENCE_TIMEOUT", 0.05),
        patch.object(ls, "SNAPSHOT_RELAY_SILENCE_TIMEOUT", 0.05),
        patch.object(ls, "LIVE_IDLE_TIMEOUT", 0.03),
    ):
        yield _FakeSession.created


@pytest.fixture
def coordinator(mock_recording_coordinator):
    coord = mock_recording_coordinator
    coord.hass.async_create_background_task = (
        lambda coro, name: asyncio.get_running_loop().create_task(coro)
    )
    coord.live_stream = ls.LiveStream(coord)
    return coord


async def _next(viewer):
    return await asyncio.wait_for(viewer.async_next_jpeg(), _WAIT)


async def _until(condition):
    async with asyncio.timeout(_WAIT):
        while not condition():
            await asyncio.sleep(0.005)


@pytest.mark.asyncio
async def test_viewers_share_one_session(coordinator, sessions) -> None:
    live = coordinator.live_stream
    _FakeSession.preset = [["a"]]
    with live.open() as first:
        assert await _next(first) == b"jpeg-a"
        with live.open() as second:  # starts with the newest picture
            assert await _next(second) == b"jpeg-a"
            sessions[0].frames.put_nowait("b")
            assert await _next(first) == b"jpeg-b"
            assert await _next(second) == b"jpeg-b"
        assert live.active
    assert len(sessions) == 1
    await live.async_shutdown()
    assert sessions[0].stopped
    coordinator.async_wake_camera.assert_awaited_once_with(force=True)


@pytest.mark.asyncio
async def test_disconnects_after_the_last_viewer(
    coordinator, sessions, monkeypatch
) -> None:
    monkeypatch.setattr(ls, "LIVE_SILENCE_TIMEOUT", 10)
    live = coordinator.live_stream
    _FakeSession.preset = [["a"]]
    with live.open() as viewer:
        await _next(viewer)
    assert live.active  # for a moment, so reloading a page is quick
    with live.open() as viewer:
        assert await _next(viewer) == b"jpeg-a"
        await asyncio.sleep(0.06)
        assert live.active
    await _until(lambda: sessions[0].stopped)
    assert not live.active
    assert live.last_jpeg is None
    assert len(sessions) == 1


@pytest.mark.asyncio
async def test_reconnects_when_video_stops(coordinator, sessions) -> None:
    live = coordinator.live_stream
    _FakeSession.preset = [["a"], ["b"]]
    with live.open() as viewer:
        assert await _next(viewer) == b"jpeg-a"
        assert await _next(viewer) == b"jpeg-b"
    assert sessions[0].stopped
    assert not sessions[1].use_relays
    await live.async_shutdown()


@pytest.mark.asyncio
async def test_video_that_has_begun_is_not_given_the_time_of_a_start(
    coordinator, sessions, monkeypatch
) -> None:
    """Video that goes on pauses for a second or two. A longer silence is
    the end of the session, and waiting it out as long as a start only
    keeps the viewer on a still picture."""
    monkeypatch.setattr(ls, "LIVE_START_SILENCE_TIMEOUT", 10)
    monkeypatch.setattr(ls, "LIVE_FIRST_SILENCE_TIMEOUT", 10)
    live = coordinator.live_stream
    _FakeSession.preset = [["a"], ["b"]]
    with live.open() as viewer:
        assert await _next(viewer) == b"jpeg-a"
        assert await _next(viewer) == b"jpeg-b"
    await live.async_shutdown()


@pytest.mark.asyncio
async def test_retries_sooner_when_first_stream_is_silent(
    coordinator, sessions, monkeypatch
) -> None:
    monkeypatch.setattr(ls, "LIVE_SILENCE_TIMEOUT", 10)
    monkeypatch.setattr(ls, "LIVE_START_SILENCE_TIMEOUT", 10)
    _FakeSession.preset = [[], ["a"]]
    with coordinator.live_stream.open() as viewer:
        assert await _next(viewer) == b"jpeg-a"
    assert len(sessions) == 2
    await coordinator.live_stream.async_shutdown()


@pytest.mark.asyncio
async def test_second_silent_stream_gets_more_time(
    coordinator, sessions, monkeypatch
) -> None:
    """More than the first one, and more than a pause in video that has
    begun: on weak Wi-Fi video can take that long to start."""
    monkeypatch.setattr(ls, "LIVE_START_SILENCE_TIMEOUT", 10)
    with coordinator.live_stream.open() as viewer:
        await _until(lambda: len(sessions) == 2)
        await asyncio.sleep(0.15)
        assert len(sessions) == 2
        sessions[1].frames.put_nowait("late")
        assert await _next(viewer) == b"jpeg-late"
    await coordinator.live_stream.async_shutdown()


@pytest.mark.asyncio
async def test_no_early_retry_once_packets_came_in(
    coordinator, sessions, monkeypatch
) -> None:
    monkeypatch.setattr(ls, "LIVE_SILENCE_TIMEOUT", 10)

    async def packets(self):
        return 5

    monkeypatch.setattr(_FakeSession, "async_video_packets", packets)
    with coordinator.live_stream.open():
        await _until(lambda: sessions)
        await asyncio.sleep(0.15)
        assert len(sessions) == 1
    await coordinator.live_stream.async_shutdown()


@pytest.mark.asyncio
async def test_no_video_marks_camera_asleep(coordinator, sessions) -> None:
    with coordinator.live_stream.open() as viewer:
        assert await _next(viewer) is None
    assert len(sessions) == ls.LIVE_ATTEMPTS
    coordinator.mark_camera_asleep.assert_called_once()
    assert not coordinator.live_stream.active


@pytest.mark.asyncio
async def test_failed_connection_uses_relays_and_does_not_blame_sleep(
    coordinator, sessions
) -> None:
    _FakeSession.starts = _FakeSession.connects = False
    with coordinator.live_stream.open() as viewer:
        assert await _next(viewer) is None
    assert [s.use_relays for s in sessions] == [False, True, True]
    coordinator.mark_camera_asleep.assert_not_called()


@pytest.mark.asyncio
async def test_wakes_the_camera_before_connecting(coordinator, sessions) -> None:
    coordinator.camera_state = CameraState.SLEEPING

    async def wake(force):
        assert sessions == []
        coordinator.camera_state = CameraState.AWAKE
        return True

    coordinator.async_wake_camera.side_effect = wake
    _FakeSession.preset = [["a"]]
    with coordinator.live_stream.open() as viewer:
        assert await _next(viewer) == b"jpeg-a"
    await coordinator.live_stream.async_shutdown()


@pytest.mark.asyncio
async def test_connects_when_wake_is_not_confirmed(coordinator, sessions) -> None:
    coordinator.camera_state = CameraState.SLEEPING
    coordinator.async_wake_camera.return_value = False
    _FakeSession.preset = [["a"]]
    with coordinator.live_stream.open() as viewer:
        assert await _next(viewer) == b"jpeg-a"
    await coordinator.live_stream.async_shutdown()


@pytest.mark.asyncio
async def test_wakes_again_when_camera_sleeps_while_watched(
    coordinator, sessions, monkeypatch
) -> None:
    monkeypatch.setattr(ls, "LIVE_SILENCE_TIMEOUT", 10)
    monkeypatch.setattr(ls, "LIVE_ASLEEP_SILENCE_TIMEOUT", 0.03)

    async def wake(force):
        coordinator.camera_state = CameraState.AWAKE
        return True

    coordinator.async_wake_camera.side_effect = wake
    _FakeSession.preset = [["a"], ["b"]]
    with coordinator.live_stream.open() as viewer:
        assert await _next(viewer) == b"jpeg-a"
        coordinator.camera_state = CameraState.SLEEPING
        assert await _next(viewer) == b"jpeg-b"
    assert sessions[0].stopped
    assert coordinator.async_wake_camera.await_count == 2
    await coordinator.live_stream.async_shutdown()


@pytest.mark.asyncio
async def test_sleep_message_does_not_interrupt_running_video(
    coordinator, sessions, monkeypatch
) -> None:
    """A reported link change only suggests that the camera sleeps."""
    monkeypatch.setattr(ls, "LIVE_SILENCE_TIMEOUT", 10)
    monkeypatch.setattr(ls, "LIVE_ASLEEP_SILENCE_TIMEOUT", 0.2)
    _FakeSession.preset = [["a"]]
    with coordinator.live_stream.open() as viewer:
        await _next(viewer)
        coordinator.camera_state = CameraState.SLEEPING
        for i in range(10):
            await asyncio.sleep(0.03)
            sessions[0].frames.put_nowait(i)
            assert await _next(viewer) == f"jpeg-{i}".encode()
    assert len(sessions) == 1
    await coordinator.live_stream.async_shutdown()


@pytest.mark.asyncio
async def test_no_wake_after_the_viewer_left(coordinator, sessions) -> None:
    started = asyncio.Event()

    async def wake(force):
        started.set()
        await asyncio.sleep(_WAIT)

    coordinator.async_wake_camera.side_effect = wake
    live = coordinator.live_stream
    with live.open():
        await asyncio.wait_for(started.wait(), _WAIT)
    await _until(lambda: not live.active)
    await _until(lambda: not coordinator.camera_lock.locked())
    assert sessions == []


@pytest.mark.asyncio
async def test_ends_without_mqtt(coordinator, sessions) -> None:
    coordinator.mqtt_client.is_connected = False
    with coordinator.live_stream.open() as viewer:
        assert await _next(viewer) is None
    assert sessions == []
    coordinator.async_wake_camera.assert_not_called()


@pytest.mark.asyncio
async def test_shutdown_ends_viewers_for_good(coordinator, sessions) -> None:
    live = coordinator.live_stream
    _FakeSession.preset = [["a"]]
    with live.open() as viewer:
        await _next(viewer)
        await live.async_shutdown()
        assert await _next(viewer) is None
    with live.open() as viewer:
        assert await _next(viewer) is None
    assert len(sessions) == 1


# --- Sharing the camera with snapshots ---


@pytest.mark.asyncio
async def test_snapshot_uses_a_new_live_picture(coordinator, sessions) -> None:
    live = coordinator.live_stream
    _FakeSession.preset = [["old"]]
    with live.open() as viewer:
        await _next(viewer)
        with patch.object(snapshot, "AIORTC_AVAILABLE", True):
            task = asyncio.create_task(snapshot.async_capture_snapshot(coordinator))
            await asyncio.sleep(0.01)
            assert not task.done()
            sessions[0].frames.put_nowait("new")
            assert await asyncio.wait_for(task, _WAIT) == b"jpeg-new"
    assert len(sessions) == 1
    await live.async_shutdown()


@pytest.mark.asyncio
async def test_snapshot_goes_before_a_reconnecting_viewer(
    coordinator, sessions
) -> None:
    """Without a live picture the snapshot takes over the camera, even if a
    viewer reconnects at once; the viewer connects afterwards."""
    live = coordinator.live_stream
    order = []

    async def capture(_coordinator):
        assert sessions[0].stopped
        order.append(len(sessions))
        return b"own"

    with (
        patch.object(snapshot, "AIORTC_AVAILABLE", True),
        patch.object(snapshot, "SNAPSHOT_NO_FRAME_TIMEOUT", 0.02),
        patch.object(snapshot, "_async_capture_from_stream", capture),
        live.open() as viewer,
    ):
        await _until(lambda: sessions)
        task = asyncio.create_task(snapshot.async_capture_snapshot(coordinator))
        assert await _next(viewer) is None
        _FakeSession.preset = [["again"]]
        with live.open() as again:
            assert await asyncio.wait_for(task, _WAIT) == b"own"
            assert await _next(again) == b"jpeg-again"
    assert order == [1]
    await live.async_shutdown()


@pytest.mark.asyncio
async def test_live_view_waits_for_a_snapshot(coordinator, sessions) -> None:
    live = coordinator.live_stream
    _FakeSession.preset = [["a"]]
    await coordinator.camera_lock.acquire()  # a snapshot is running
    with live.open() as viewer:
        await asyncio.sleep(0.02)
        assert sessions == []
        coordinator.camera_lock.release()
        assert await _next(viewer) == b"jpeg-a"
    await live.async_shutdown()


# --- LiveSession ---


class _Track:
    def __init__(self, frames):
        self._frames = list(frames)

    async def recv(self):
        if self._frames:
            return self._frames.pop(0)
        raise ConnectionError("track ended")


@pytest.mark.asyncio
async def test_session_keeps_newest_frame(mock_recording_coordinator) -> None:
    session = ls.LiveSession(mock_recording_coordinator)
    await session._async_on_video_track(_Track(["a", "b", "c"]))
    await asyncio.sleep(0)
    assert await session.async_next_frame(1) == "c"
    assert await session.async_next_frame(0.01) is None
    assert session.ended


# --- Missed sleep messages ---


def _online(**extra) -> TuyaMQTTMessage:
    data = {"online": True, "lastOnlineChangeTime": 1, **extra}
    return TuyaMQTTMessage.parse(
        "t", json.dumps({"protocol": 1, "data": data}).encode()
    )


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (_online(), CameraState.SLEEPING),
        (_online(lowPowerConnect=False), CameraState.AWAKE),
    ],
)
def test_link_change_ends_awake_state(
    mock_hass_with_loop, message, expected
) -> None:
    coord = TuyaPeepholeCoordinator(mock_hass_with_loop, None, "dev", "key")
    coord._camera_state = CameraState.AWAKE
    coord._handle_mqtt_message(message)
    assert coord.camera_state is expected


def test_link_change_does_not_interrupt_waking(mock_hass_with_loop) -> None:
    coord = TuyaPeepholeCoordinator(mock_hass_with_loop, None, "dev", "key")
    coord._camera_state = CameraState.WAKING
    coord._handle_mqtt_message(_online())
    assert coord.camera_state is CameraState.WAKING


@pytest.mark.asyncio
async def test_cancelled_wake_resets_the_state(mock_hass_with_loop) -> None:
    """A viewer that leaves during the wake must not leave it WAKING."""
    api = MagicMock(cached_webrtc_config=None)
    coord = TuyaPeepholeCoordinator(mock_hass_with_loop, api, "dev", "key")
    coord.mqtt_client = MagicMock(is_connected=True)
    with patch(
        "custom_components.tuya_peephole.coordinator.async_call_later"
    ) as call_later:
        task = asyncio.create_task(coord.async_wake_camera(force=True))
        await asyncio.sleep(0.01)
        assert coord.camera_state is CameraState.WAKING
        task.cancel()
        await asyncio.wait({task})
    assert coord.camera_state is CameraState.SLEEPING
    call_later.assert_called_once()  # ends the wake cooldown


# --- Opening the stream on motion ---


@pytest.mark.asyncio
async def test_warm_up_is_ready_for_a_viewer(
    coordinator, sessions, monkeypatch
) -> None:
    monkeypatch.setattr(ls, "LIVE_SILENCE_TIMEOUT", 10)
    live = coordinator.live_stream
    _FakeSession.preset = [["a"]]
    live.warm_up(10)
    await _until(lambda: live.last_jpeg)
    with live.open() as viewer:
        assert await _next(viewer) == b"jpeg-a"
        live._end_warm_up()
        await asyncio.sleep(0.06)
        assert live.active  # the viewer keeps it
    await _until(lambda: not live.active)
    assert len(sessions) == 1


@pytest.mark.asyncio
async def test_warm_up_ends_by_itself(coordinator, sessions, monkeypatch) -> None:
    monkeypatch.setattr(ls, "LIVE_SILENCE_TIMEOUT", 10)
    live = coordinator.live_stream
    _FakeSession.preset = [["a"]]
    live.warm_up(0.05)
    await asyncio.sleep(0.03)
    live.warm_up(0.05)  # more motion
    await asyncio.sleep(0.04)
    assert live._warm is not None
    await _until(lambda: not live.active)
    await _until(lambda: sessions[0].stopped)
    assert len(sessions) == 1
    assert live._viewers == set()


@pytest.mark.asyncio
async def test_warm_up_does_not_wake_a_sleeping_camera(coordinator, sessions) -> None:
    coordinator.camera_state = CameraState.SLEEPING
    live = coordinator.live_stream
    live.warm_up(10)
    await _until(lambda: not live.active)
    coordinator.async_wake_camera.assert_not_called()
    assert sessions == []
    assert live._warm is None


@pytest.mark.asyncio
async def test_warm_up_does_not_reconnect_for_nobody(coordinator, sessions) -> None:
    """Also when the sleep message was lost, so the camera seems awake."""
    live = coordinator.live_stream
    _FakeSession.preset = [["a"]]
    live.warm_up(10)
    await _until(lambda: not live.active)
    assert len(sessions) == 1
    coordinator.async_wake_camera.assert_awaited_once()


@pytest.mark.asyncio
async def test_warm_up_after_shutdown_does_nothing(coordinator, sessions) -> None:
    live = coordinator.live_stream
    live.warm_up(10)
    await live.async_shutdown()
    assert live._warm is None
    assert live._warm_handle is None
    live.warm_up(10)
    assert not live.active


@pytest.mark.asyncio
async def test_snapshot_skips_the_first_frames_of_a_warm_stream(
    coordinator, sessions, monkeypatch
) -> None:
    monkeypatch.setattr(ls, "LIVE_SILENCE_TIMEOUT", 10)
    live = coordinator.live_stream
    live.warm_up(10)
    await _until(lambda: sessions)
    session = sessions[0]
    with patch.object(snapshot, "AIORTC_AVAILABLE", True):
        task = asyncio.create_task(snapshot.async_capture_snapshot(coordinator))
        session.decoded = 1
        session.frames.put_nowait("grey")
        await asyncio.sleep(0.05)
        assert not task.done()
        session.decoded = 6
        session.frames.put_nowait("good")
        assert await asyncio.wait_for(task, _WAIT) == b"jpeg-good"
    assert len(sessions) == 1
    await live.async_shutdown()


@pytest.mark.asyncio
async def test_snapshot_takes_the_newest_picture_when_video_stalls(
    coordinator, sessions, monkeypatch
) -> None:
    monkeypatch.setattr(ls, "LIVE_SILENCE_TIMEOUT", 10)
    monkeypatch.setattr(snapshot, "SNAPSHOT_STALL_TIMEOUT", 0.05)
    live = coordinator.live_stream
    live.warm_up(10)
    await _until(lambda: sessions)
    sessions[0].decoded = 2
    with patch.object(snapshot, "AIORTC_AVAILABLE", True):
        task = asyncio.create_task(snapshot.async_capture_snapshot(coordinator))
        await asyncio.sleep(0.01)
        sessions[0].frames.put_nowait("only")
        assert await asyncio.wait_for(task, _WAIT) == b"jpeg-only"
    await live.async_shutdown()


_WAKE_T = 1794740288


def _motion() -> TuyaMQTTMessage:
    value = "eyJjbWQiOiJpcGNfbW90aW9uIiwiYWxhcm0iOnRydWV9"
    payload = {"protocol": 4, "t": _WAKE_T, "data": {"dps": {"212": value}}}
    return TuyaMQTTMessage.parse("t", json.dumps(payload).encode())


@pytest.mark.parametrize("enabled", [True, False])
def test_motion_opens_the_stream_if_enabled(mock_hass_with_loop, enabled) -> None:
    coord = TuyaPeepholeCoordinator(mock_hass_with_loop, None, "dev", "key")
    coord._camera_state = CameraState.AWAKE
    coord.stream_on_motion = enabled
    coord.live_stream = MagicMock()
    coord._handle_mqtt_message(_motion())
    assert coord.live_stream.warm_up.called is enabled


@pytest.mark.parametrize(
    ("changed_at", "expected"),
    [(_WAKE_T - 1, CameraState.AWAKE), (_WAKE_T + 40, CameraState.SLEEPING)],
)
def test_late_link_change_is_not_a_sleep(
    mock_hass_with_loop, changed_at, expected
) -> None:
    coord = TuyaPeepholeCoordinator(mock_hass_with_loop, None, "dev", "key")
    coord._camera_state = CameraState.AWAKE
    coord._handle_mqtt_message(_motion())
    coord._handle_mqtt_message(_online(lastOnlineChangeTime=changed_at * 1000 + 388))
    assert coord.camera_state is expected


# --- WebRTC config fetched on wake ---


@pytest.fixture
def real_coordinator(mock_hass_with_loop):
    hass = mock_hass_with_loop
    hass.async_create_background_task = (
        lambda coro, name: asyncio.get_running_loop().create_task(coro)
    )
    api = MagicMock()
    api.async_get_webrtc_config = AsyncMock(return_value={})
    return TuyaPeepholeCoordinator(hass, api, "dev", "key")


@pytest.mark.asyncio
async def test_config_is_fetched_on_wake_for_one_stream(real_coordinator) -> None:
    coord = real_coordinator
    coord.hass.loop = asyncio.get_running_loop()
    coord._handle_mqtt_message(_motion())
    coord._handle_mqtt_message(_motion())  # already awake
    await coord.async_prepare_webrtc_config()
    coord.api.async_get_webrtc_config.assert_awaited_once_with("dev")
    assert coord.api.invalidate_cache.call_count == 1  # by the early fetch
    await coord.async_prepare_webrtc_config()
    assert coord.api.invalidate_cache.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["failed", "old"])
async def test_unusable_early_config_is_dropped(
    real_coordinator, monkeypatch, problem
) -> None:
    coord = real_coordinator
    coord.hass.loop = asyncio.get_running_loop()
    if problem == "failed":
        coord.api.async_get_webrtc_config.side_effect = OSError
    coord._handle_mqtt_message(_motion())
    await asyncio.wait({coord._config_task})
    if problem == "old":
        coord._config_requested -= 61
    await coord.async_prepare_webrtc_config()
    assert coord.api.invalidate_cache.call_count == 2


async def _feed(session, seconds) -> None:
    """Keep a fake session delivering pictures for a while.

    Faster than the fake session's wait for a picture, as a real camera is:
    while video flows the receive loop never finds itself without one.
    """
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while loop.time() < end:
        session.frames.put_nowait("f")
        await asyncio.sleep(0.004)


@pytest.fixture
def limits(monkeypatch):
    """A long general silence timeout and a short one at the learned limit.

    Real time, so the steps are far apart: a stall of the event loop has to
    last 0.2 s to be mistaken for the camera's stop, and the ages compared
    differ by more than twice the window.
    """
    monkeypatch.setattr(ls, "LIVE_SILENCE_TIMEOUT", 2.0)
    monkeypatch.setattr(ls, "LIVE_FIRST_SILENCE_TIMEOUT", 2.0)
    monkeypatch.setattr(ls, "LIVE_START_SILENCE_TIMEOUT", 2.0)
    monkeypatch.setattr(ls, "LIVE_LIMIT_MIN", 0.3)
    monkeypatch.setattr(ls, "LIVE_LIMIT_WINDOW", 0.25)
    monkeypatch.setattr(ls, "LIVE_LIMIT_SILENCE_TIMEOUT", 0.2)


async def _session_count(sessions, count) -> None:
    """Wait for a session to be opened; the general timeout is 2 s here."""
    async with asyncio.timeout(5):
        while len(sessions) != count:
            await asyncio.sleep(0.005)


async def _learn_limit(sessions, seconds) -> None:
    """Let two sessions in a row deliver for a while and go silent for good."""
    for number in (1, 2):
        await _session_count(sessions, number)
        await _feed(sessions[number - 1], seconds)
    await _session_count(sessions, 3)


@pytest.mark.asyncio
async def test_silence_at_the_learned_session_limit_is_not_waited_out(
    coordinator, sessions, limits
) -> None:
    """A battery peephole stops sending after the same time in every session,
    without a word. Once that has been seen, the next stop at that age is
    taken for what it is instead of waiting out the general silence timeout."""
    loop = asyncio.get_running_loop()
    with coordinator.live_stream.open():
        await _learn_limit(sessions, 0.6)
        await _feed(sessions[2], 0.6)
        stopped_sending = loop.time()
        await _session_count(sessions, 4)
        assert loop.time() - stopped_sending < 1.0
    await coordinator.live_stream.async_shutdown()


@pytest.mark.asyncio
async def test_pause_long_before_the_learned_limit_is_waited_out(
    coordinator, sessions, limits
) -> None:
    """Away from the learned limit a pause is still a pause (weak Wi-Fi)."""
    with coordinator.live_stream.open():
        await _learn_limit(sessions, 0.6)
        await _feed(sessions[2], 0.1)
        await asyncio.sleep(0.6)
        assert len(sessions) == 3
        assert not sessions[2].stopped
    await coordinator.live_stream.async_shutdown()


@pytest.mark.asyncio
async def test_session_that_outlives_the_limit_is_not_cut_after_it(
    coordinator, sessions, limits
) -> None:
    """On other power the camera may not end its sessions at all: a pause
    long after the learned limit is waited out like any other."""
    with coordinator.live_stream.open():
        await _learn_limit(sessions, 0.6)
        await _feed(sessions[2], 1.2)
        await asyncio.sleep(0.6)
        assert len(sessions) == 3
        assert not sessions[2].stopped
    await coordinator.live_stream.async_shutdown()


def test_the_limit_takes_two_sessions_in_a_row_and_one_odd_one_does_not_undo_it(
    coordinator,
) -> None:
    """One session that broke off early (weak Wi-Fi, a power dip) must
    neither become the limit nor erase the one that was seen twice."""
    live = coordinator.live_stream
    live._note_silent_end(369.0, None)
    assert live._session_limit is None  # once is not a habit
    assert live._limit_candidate == 369.0
    live._note_silent_end(372.0, 369.0)
    assert live._session_limit == pytest.approx(370.5)

    live._note_silent_end(99.0, None)  # the odd one
    assert live._session_limit == pytest.approx(370.5)
    live._note_silent_end(240.0, 99.0)  # the camera's limit really changed
    assert live._session_limit == pytest.approx(370.5)
    live._note_silent_end(243.0, 240.0)
    assert live._session_limit == pytest.approx(241.5)


async def _sessions_in_turn(sessions, videos) -> None:
    """Sessions one after another: video for so long each, then silence."""
    for number, seconds in enumerate(videos, 1):
        await _session_count(sessions, number)
        if seconds:
            await _feed(sessions[number - 1], seconds)
    await _session_count(sessions, len(videos) + 1)


@pytest.mark.asyncio
async def test_a_session_between_two_stops_at_one_age_breaks_the_row(
    coordinator, sessions, limits, monkeypatch
) -> None:
    """Stops after 100, 40 and 104 s are not two in a row at 100 s. Short
    sessions never outlive an odd stop, so without this it would wait for
    days for a second stop that happens to fall at the same age."""
    monkeypatch.setattr(ls, "LIVE_SILENCE_TIMEOUT", 1.0)
    monkeypatch.setattr(ls, "LIVE_FIRST_SILENCE_TIMEOUT", 1.0)
    monkeypatch.setattr(ls, "LIVE_START_SILENCE_TIMEOUT", 1.0)
    live = coordinator.live_stream
    with live.open():
        await _sessions_in_turn(sessions, (0.9, 0.1, 0.9))
        assert live._session_limit is None
        assert live._limit_candidate == pytest.approx(0.9, abs=0.2)
    await live.async_shutdown()


@pytest.mark.asyncio
async def test_a_join_that_brought_no_video_does_not_break_the_row(
    coordinator, sessions, limits, monkeypatch
) -> None:
    """A join without video says nothing about how long the camera's
    sessions last. Were it counted, a camera whose first join after every
    cut fails would never show its limit."""
    monkeypatch.setattr(ls, "LIVE_SILENCE_TIMEOUT", 1.0)
    monkeypatch.setattr(ls, "LIVE_FIRST_SILENCE_TIMEOUT", 1.0)
    monkeypatch.setattr(ls, "LIVE_START_SILENCE_TIMEOUT", 1.0)
    live = coordinator.live_stream
    with live.open():
        await _sessions_in_turn(sessions, (0.6, 0, 0.6))
        assert live._session_limit == pytest.approx(0.6, abs=0.2)
        assert live._limit_candidate is None
    await live.async_shutdown()


@pytest.mark.asyncio
async def test_a_session_ended_right_after_its_first_packet_breaks_the_row(
    coordinator, sessions, limits, monkeypatch
) -> None:
    """The session after an odd stop got video, and the viewer left before
    the receive loop had looked at it. It was a session with video all the
    same: the odd stop is not confirmed by the one after."""
    monkeypatch.setattr(ls, "LIVE_SILENCE_TIMEOUT", 1.0)
    monkeypatch.setattr(ls, "LIVE_FIRST_SILENCE_TIMEOUT", 1.0)
    monkeypatch.setattr(ls, "LIVE_START_SILENCE_TIMEOUT", 1.0)
    live = coordinator.live_stream
    with live.open():
        await _sessions_in_turn(sessions, (0.9,))
        assert live._limit_candidate == pytest.approx(0.9, abs=0.2)
        live.on_packet()  # the second session's first RTP packet
    await _until(lambda: not live.active)
    with live.open():
        await _session_count(sessions, 3)
        await _feed(sessions[2], 0.9)
        await _session_count(sessions, 4)
        assert live._session_limit is None
    await live.async_shutdown()


@pytest.mark.asyncio
async def test_two_stops_at_one_age_are_learned_with_the_packets_seen_first(
    coordinator, sessions, limits, monkeypatch
) -> None:
    """A session's first packet can be seen while the session is still being
    set up, before the receive loop runs. What the session before left must
    have been read by then, or no limit would ever be learned."""
    monkeypatch.setattr(ls, "LIVE_SILENCE_TIMEOUT", 1.0)
    monkeypatch.setattr(ls, "LIVE_FIRST_SILENCE_TIMEOUT", 1.0)
    monkeypatch.setattr(ls, "LIVE_START_SILENCE_TIMEOUT", 1.0)
    live = coordinator.live_stream

    async def start(session) -> bool:
        session.connected = True
        live.on_packet()
        return True

    monkeypatch.setattr(_FakeSession, "async_start", start)
    with live.open():
        await _sessions_in_turn(sessions, (0.9, 0.9))
        assert live._session_limit == pytest.approx(0.9, abs=0.2)
    await live.async_shutdown()


def test_video_of_another_session_breaks_the_row(coordinator) -> None:
    """A snapshot's own session brought a picture after a live session went
    silent: the next silent end does not confirm that one."""
    live = coordinator.live_stream
    live._note_silent_end(75.0, None)
    live.note_other_video()
    live._note_silent_end(80.0, live._limit_candidate)
    assert live._session_limit is None
    assert live._limit_candidate == 80.0
