"""Tests for what may start a recording and where recordings are stored.

Covers: continuous recording being opt-in, the start sequence (wake in
the background, fresh streams until one starts cleanly), the saved and
failed events, the Record Clip button, and storage under HA's local
media directory.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def _sync_executor(hass: MagicMock) -> None:
    hass.async_add_executor_job = AsyncMock(
        side_effect=lambda fn, *args: fn(*args) if args else fn()
    )


# ---------------------------------------------------------------------------
# Storage location
# ---------------------------------------------------------------------------


class TestRecordingsRoot:
    """Recordings go under the local media directory, not under /config."""

    def test_uses_local_media_dir(self, tmp_path) -> None:
        from custom_components.tuya_peephole.const import recordings_root

        hass = MagicMock()
        hass.config.media_dirs = {"local": str(tmp_path / "hamedia")}

        assert recordings_root(hass) == tmp_path / "hamedia" / "tuya_peephole"
        hass.config.path.assert_not_called()

    def test_falls_back_to_config_media(self, tmp_path) -> None:
        from custom_components.tuya_peephole.const import recordings_root

        hass = MagicMock()
        hass.config.media_dirs = {}
        hass.config.path = MagicMock(
            side_effect=lambda *args: str(tmp_path / Path(*args))
        )

        assert recordings_root(hass) == tmp_path / "media" / "tuya_peephole"

    def test_manager_stores_per_device_under_media_dir(
        self, mock_recording_coordinator, tmp_path
    ) -> None:
        from custom_components.tuya_peephole.recorder import RecordingManager

        coord = mock_recording_coordinator
        coord.hass.config.media_dirs = {"local": str(tmp_path)}

        manager = RecordingManager(coord.hass, coord)

        assert manager._storage_path == (
            tmp_path / "tuya_peephole" / "test_device_id_abc123"
        )


# ---------------------------------------------------------------------------
# Continuous recording is opt-in
# ---------------------------------------------------------------------------


class TestContinuousIsOptIn:
    """A camera on its charger is not recorded around the clock by default."""

    def test_off_by_default(self, mock_recording_coordinator) -> None:
        from custom_components.tuya_peephole.recorder import RecordingManager

        coord = mock_recording_coordinator
        manager = RecordingManager(coord.hass, coord)

        assert manager.continuous_enabled is False

    @pytest.mark.parametrize(
        ("enabled", "continuous", "expected"),
        [
            (True, True, True),
            (True, False, False),
            (False, True, False),  # automatic recording off wins
            (False, False, False),
        ],
    )
    def test_needs_both_options(
        self, mock_recording_coordinator, enabled, continuous, expected
    ) -> None:
        from custom_components.tuya_peephole.recorder import RecordingManager

        coord = mock_recording_coordinator
        manager = RecordingManager(coord.hass, coord)
        manager.update_options(
            retention_days=7, duration=60, enabled=enabled, continuous=continuous
        )

        assert manager.continuous_enabled is expected

    @pytest.mark.asyncio
    async def test_loop_records_nothing_when_option_is_off(
        self, mock_recording_coordinator
    ) -> None:
        from custom_components.tuya_peephole.recorder import RecordingManager

        coord = mock_recording_coordinator
        coord.is_charging = True
        manager = RecordingManager(coord.hass, coord)
        manager.async_start_recording = AsyncMock(return_value=True)

        await asyncio.wait_for(manager._continuous_recording_loop(), timeout=1)

        manager.async_start_recording.assert_not_awaited()
        assert manager._continuous_task is None


class TestSetupFollowsTheOption:
    """async_setup_entry starts continuous mode only for a user who opted in."""

    async def _setup(self, mock_hass, mock_config_entry, mock_rm):
        from custom_components.tuya_peephole import async_setup_entry

        mock_api = MagicMock()
        mock_api.async_login = AsyncMock(return_value={"sid": "test_sid"})
        mock_coord = MagicMock()
        mock_coord.async_connect_mqtt = AsyncMock()
        mock_coord.async_config_entry_first_refresh = AsyncMock()
        mock_coord.is_charging = False
        mock_coord.async_add_listener = MagicMock(return_value=MagicMock())
        options_listeners: list = []
        mock_config_entry.add_update_listener = (
            lambda listener: options_listeners.append(listener) or listener
        )

        with (
            patch(
                "custom_components.tuya_peephole.async_create_clientsession",
                return_value=MagicMock(),
            ),
            patch(
                "custom_components.tuya_peephole.TuyaSmartAPI",
                return_value=mock_api,
            ),
            patch(
                "custom_components.tuya_peephole.TuyaPeepholeCoordinator",
                return_value=mock_coord,
            ),
            patch(
                "custom_components.tuya_peephole.async_track_time_interval",
                return_value=MagicMock(),
            ),
            patch(
                "custom_components.tuya_peephole.RecordingManager",
                return_value=mock_rm,
            ),
        ):
            await async_setup_entry(mock_hass, mock_config_entry)

        mock_hass.async_create_task = MagicMock(
            side_effect=lambda coro: coro.close()
        )
        listener = mock_coord.async_add_listener.call_args_list[-1].args[0]
        return mock_coord, listener, options_listeners[-1]

    @staticmethod
    def _recording_manager(continuous_enabled: bool) -> MagicMock:
        mock_rm = MagicMock()
        mock_rm.async_setup = AsyncMock()
        mock_rm.async_start_continuous = AsyncMock()
        mock_rm.async_stop_continuous = AsyncMock()
        mock_rm.continuous_enabled = continuous_enabled
        return mock_rm

    @pytest.mark.asyncio
    async def test_charging_alone_starts_nothing(
        self, mock_hass: MagicMock, mock_config_entry: object
    ) -> None:
        mock_rm = self._recording_manager(continuous_enabled=False)
        mock_coord, listener, _ = await self._setup(
            mock_hass, mock_config_entry, mock_rm
        )

        mock_coord.is_charging = True
        listener()
        listener()

        mock_rm.async_start_continuous.assert_not_called()
        mock_rm.async_stop_continuous.assert_not_called()

    @pytest.mark.asyncio
    async def test_options_are_passed_with_continuous_off_by_default(
        self, mock_hass: MagicMock, mock_config_entry: object
    ) -> None:
        mock_config_entry.options = {"recording_enabled": True}
        mock_rm = self._recording_manager(continuous_enabled=False)

        await self._setup(mock_hass, mock_config_entry, mock_rm)

        assert mock_rm.update_options.call_args.kwargs["continuous"] is False

    @pytest.mark.asyncio
    async def test_switching_the_option_starts_and_stops(
        self, mock_hass: MagicMock, mock_config_entry: object
    ) -> None:
        mock_rm = self._recording_manager(continuous_enabled=False)
        mock_coord, listener, options_listener = await self._setup(
            mock_hass, mock_config_entry, mock_rm
        )
        mock_coord.is_charging = True
        listener()

        # The user turns the option on while the camera is on the charger
        mock_config_entry.options = {
            "recording_enabled": True,
            "continuous_recording": True,
        }
        mock_rm.continuous_enabled = True
        await options_listener(mock_hass, mock_config_entry)

        assert mock_rm.update_options.call_args.kwargs["continuous"] is True
        assert mock_rm.async_start_continuous.call_count == 1

        # ...and off again
        mock_config_entry.options = {"recording_enabled": True}
        mock_rm.continuous_enabled = False
        await options_listener(mock_hass, mock_config_entry)

        assert mock_rm.update_options.call_args.kwargs["continuous"] is False
        assert mock_rm.async_stop_continuous.call_count == 1


# ---------------------------------------------------------------------------
# Start sequence
# ---------------------------------------------------------------------------


def _manager(coord, tmp_path):
    """A recording manager that stores under tmp_path and runs tasks."""
    from custom_components.tuya_peephole.recorder import RecordingManager

    hass = coord.hass
    _sync_executor(hass)
    hass.async_create_task = MagicMock(
        side_effect=lambda coro: asyncio.ensure_future(coro)
    )
    hass.config.media_dirs = {"local": str(tmp_path)}
    return RecordingManager(hass, coord)


def _session(start: bool = True, clean: bool = True, frames: int = 1) -> MagicMock:
    """A stand-in RecordingSession."""
    session = MagicMock()
    session.async_start = AsyncMock(return_value=start)
    session.async_wait_clean_start = AsyncMock(return_value=clean)
    session.async_stop = AsyncMock()
    session.frames_written = frames
    session.is_stopped = False
    return session


async def _start(manager, sessions: list[MagicMock], **kwargs):
    """Start a recording with the given sessions, one per attempt."""
    created: list[tuple[MagicMock, str]] = []

    def factory(_coordinator, path):
        session = sessions[len(created)]
        session._output_path = path
        created.append((session, path))
        return session

    with (
        patch(
            "custom_components.tuya_peephole.recorder.RecordingSession",
            side_effect=factory,
        ),
        patch(
            "custom_components.tuya_peephole.recorder.async_call_later",
            return_value=MagicMock(),
        ) as call_later,
    ):
        result = await manager.async_start_recording(**kwargs)
    return result, created, call_later


def _events(hass, name: str) -> list[dict]:
    return [
        call.args[1]
        for call in hass.bus.async_fire.call_args_list
        if call.args[0] == name
    ]


class TestStartSequence:
    """A clip starts on the first stream that delivers clean pictures."""

    @pytest.mark.asyncio
    async def test_first_clean_stream_is_used(
        self, mock_recording_coordinator, tmp_path
    ) -> None:
        from custom_components.tuya_peephole.const import (
            RECORDING_SETTLE_TIME,
            RECORDING_START_ATTEMPTS,
        )

        coord = mock_recording_coordinator
        manager = _manager(coord, tmp_path)
        session = _session()

        result, created, call_later = await _start(manager, [session], duration=45)

        assert result is True
        assert len(created) == 1
        answer_timeout, frame_timeout = RECORDING_START_ATTEMPTS[0]
        session.async_start.assert_awaited_once_with(answer_timeout=answer_timeout)
        session.async_wait_clean_start.assert_awaited_once_with(
            frame_timeout, RECORDING_SETTLE_TIME
        )
        assert manager._active_session is session
        assert manager.is_recording is True
        # the clip ends `duration` seconds after pictures started
        assert call_later.call_args_list[0].args[1] == 45
        # auth tokens in the cached stream config expire
        coord.api.invalidate_cache.assert_called_once()
        assert _events(coord.hass, "tuya_peephole_recording_failed") == []

    @pytest.mark.asyncio
    async def test_default_file_is_dated_under_the_device_folder(
        self, mock_recording_coordinator, tmp_path
    ) -> None:
        coord = mock_recording_coordinator
        manager = _manager(coord, tmp_path)

        _, created, _ = await _start(manager, [_session()])

        path = Path(created[0][1])
        device_dir = tmp_path / "tuya_peephole" / "test_device_id_abc123"
        assert path.parent.parent == device_dir
        assert path.name.startswith("test_device_id_abc123_")
        assert path.name.endswith(".mp4.tmp")
        assert path.parent.is_dir()

    @pytest.mark.asyncio
    async def test_requested_file_is_used(
        self, mock_recording_coordinator, tmp_path
    ) -> None:
        coord = mock_recording_coordinator
        manager = _manager(coord, tmp_path)
        target = tmp_path / "gallery" / "door_2027-01-02_03-04-05.mp4"

        result, created, _ = await _start(
            manager, [_session()], filename=str(target)
        )

        assert result is True
        assert created[0][1] == str(target) + ".tmp"
        assert target.parent.is_dir()

    @pytest.mark.asyncio
    async def test_camera_that_answers_late_gets_a_new_offer(
        self, mock_recording_coordinator, tmp_path
    ) -> None:
        from custom_components.tuya_peephole.const import RECORDING_START_ATTEMPTS

        coord = mock_recording_coordinator
        manager = _manager(coord, tmp_path)
        silent, answering = _session(start=False), _session()

        result, created, _ = await _start(manager, [silent, answering])

        assert result is True
        assert len(created) == 2
        answering.async_start.assert_awaited_once_with(
            answer_timeout=RECORDING_START_ATTEMPTS[1][0]
        )
        silent.async_wait_clean_start.assert_not_awaited()
        assert manager._active_session is answering

    @pytest.mark.asyncio
    async def test_stream_with_a_damaged_start_is_replaced(
        self, mock_recording_coordinator, tmp_path
    ) -> None:
        coord = mock_recording_coordinator
        manager = _manager(coord, tmp_path)
        damaged, clean = _session(clean=False, frames=3), _session()

        async def leave_partial_file() -> None:
            Path(damaged._output_path).write_bytes(b"partial")

        damaged.async_stop = AsyncMock(side_effect=leave_partial_file)

        result, created, _ = await _start(manager, [damaged, clean])

        assert result is True
        damaged.async_stop.assert_awaited_once()
        assert not Path(created[0][1]).exists()  # the partial file is gone
        assert manager._active_session is clean

    @pytest.mark.asyncio
    async def test_silent_stream_is_replaced(
        self, mock_recording_coordinator, tmp_path
    ) -> None:
        coord = mock_recording_coordinator
        manager = _manager(coord, tmp_path)
        silent, clean = _session(clean=False, frames=0), _session()

        result, _, _ = await _start(manager, [silent, clean])

        assert result is True
        silent.async_stop.assert_awaited_once()
        assert manager._active_session is clean

    @pytest.mark.asyncio
    async def test_last_attempt_keeps_a_clip_with_a_damaged_start(
        self, mock_recording_coordinator, tmp_path
    ) -> None:
        coord = mock_recording_coordinator
        manager = _manager(coord, tmp_path)
        sessions = [_session(clean=False, frames=5) for _ in range(3)]

        result, created, _ = await _start(manager, sessions)

        assert result is True
        assert len(created) == 3
        assert manager._active_session is sessions[2]
        sessions[2].async_stop.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("sessions", "reason"),
        [
            ([_session(start=False) for _ in range(3)], "no_answer"),
            ([_session(clean=False, frames=0) for _ in range(3)], "no_video"),
        ],
    )
    async def test_failure_is_announced(
        self, mock_recording_coordinator, tmp_path, sessions, reason
    ) -> None:
        coord = mock_recording_coordinator
        manager = _manager(coord, tmp_path)
        target = tmp_path / "clip.mp4"

        result, created, call_later = await _start(
            manager, sessions, filename=str(target)
        )

        assert result is False
        assert len(created) == 3
        assert manager.is_recording is False
        call_later.assert_not_called()
        assert _events(coord.hass, "tuya_peephole_recording_failed") == [
            {
                "device_id": "test_device_id_abc123",
                "reason": reason,
                "path": str(target),
            }
        ]

    @pytest.mark.asyncio
    async def test_offer_does_not_wait_for_the_wake_confirmation(
        self, mock_recording_coordinator, tmp_path
    ) -> None:
        """Seen on a real camera: it answers the offer while its wake
        confirmation comes much later."""
        from custom_components.tuya_peephole.models import CameraState

        coord = mock_recording_coordinator
        coord.camera_state = CameraState.SLEEPING
        never = asyncio.get_running_loop().create_future()
        coord.async_wake_camera = MagicMock(return_value=never)
        manager = _manager(coord, tmp_path)

        result, _, _ = await asyncio.wait_for(
            _start(manager, [_session()]), timeout=2
        )

        await asyncio.sleep(0)  # the wake runs in the background
        assert result is True
        coord.async_wake_camera.assert_called_once_with(force=True)
        assert not never.done()
        await manager.async_teardown()  # stops waking
        never.cancel()

    @pytest.mark.asyncio
    async def test_awake_camera_is_not_woken(
        self, mock_recording_coordinator, tmp_path
    ) -> None:
        coord = mock_recording_coordinator  # fixture state: AWAKE
        coord.async_wake_camera = AsyncMock(return_value=True)
        manager = _manager(coord, tmp_path)

        await _start(manager, [_session()])

        coord.async_wake_camera.assert_not_called()

    @pytest.mark.asyncio
    async def test_second_request_while_starting_is_refused(
        self, mock_recording_coordinator, tmp_path
    ) -> None:
        coord = mock_recording_coordinator
        manager = _manager(coord, tmp_path)
        gate = asyncio.Event()
        slow = _session()

        async def wait_for_gate(**_kwargs) -> bool:
            await gate.wait()
            return True

        slow.async_start = AsyncMock(side_effect=wait_for_gate)
        first = asyncio.ensure_future(_start(manager, [slow]))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert manager.is_recording is True

        second = await manager.async_start_recording(filename="/x/second.mp4")

        assert second is False
        assert _events(coord.hass, "tuya_peephole_recording_failed") == [
            {
                "device_id": "test_device_id_abc123",
                "reason": "already_recording",
                "path": "/x/second.mp4",
            }
        ]
        gate.set()
        result, _, _ = await first
        assert result is True

    @pytest.mark.asyncio
    async def test_motion_while_recording_starts_nothing(
        self, mock_recording_coordinator, tmp_path
    ) -> None:
        coord = mock_recording_coordinator
        manager = _manager(coord, tmp_path)
        manager._active_session = MagicMock()
        manager.async_start_recording = MagicMock()

        manager._on_motion_event()

        manager.async_start_recording.assert_not_called()
        coord.hass.bus.async_fire.assert_not_called()

    @pytest.mark.asyncio
    async def test_unwritable_folder_is_announced(
        self, mock_recording_coordinator, tmp_path
    ) -> None:
        coord = mock_recording_coordinator
        manager = _manager(coord, tmp_path)
        blocker = tmp_path / "file"
        blocker.write_text("not a folder")

        result, created, _ = await _start(
            manager, [_session()], filename=str(blocker / "clip.mp4")
        )

        assert result is False
        assert created == []
        failed = _events(coord.hass, "tuya_peephole_recording_failed")
        assert [event["reason"] for event in failed] == ["storage_error"]


class TestCleanStart:
    """RecordingSession.async_wait_clean_start judges a new stream."""

    def _session(self, coord, frames: int, waiting: bool = False):
        from custom_components.tuya_peephole.recorder import (
            RecordingSession,
            RecordingStats,
        )

        session = RecordingSession(coord, "/tmp/clean_start.mp4.tmp")
        session._writer = MagicMock()
        session._writer.stats = RecordingStats(frames, 0.0, "h264", 1280, 720)
        session._writer.first_keyframe = None
        session._receiver = MagicMock()
        session._receiver._RTCRtpReceiver__keyframe_required = waiting
        return session

    @pytest.mark.asyncio
    async def test_pictures_and_no_lost_packets(
        self, mock_recording_coordinator
    ) -> None:
        session = self._session(mock_recording_coordinator, frames=4)

        assert await session.async_wait_clean_start(1, 0.01) is True

    @pytest.mark.asyncio
    async def test_no_picture_in_time(self, mock_recording_coordinator) -> None:
        session = self._session(mock_recording_coordinator, frames=0)

        assert await session.async_wait_clean_start(0.2, 0.01) is False

    @pytest.mark.asyncio
    async def test_packets_lost_after_the_first_picture(
        self, mock_recording_coordinator
    ) -> None:
        session = self._session(
            mock_recording_coordinator, frames=4, waiting=True
        )

        assert session.waiting_for_keyframe is True
        assert await session.async_wait_clean_start(1, 0.01) is False

    @pytest.mark.asyncio
    async def test_stream_that_ended(self, mock_recording_coordinator) -> None:
        session = self._session(mock_recording_coordinator, frames=4)
        session._stopped = True

        assert await session.async_wait_clean_start(1, 0.01) is False

    def test_old_aiortc_has_no_keyframe_state(
        self, mock_recording_coordinator
    ) -> None:
        from custom_components.tuya_peephole.recorder import RecordingSession

        session = RecordingSession(
            mock_recording_coordinator, "/tmp/clean_start.mp4.tmp"
        )
        session._receiver = object()

        assert session.waiting_for_keyframe is False


class TestCutKeyframe:
    """A stream that opens with a cut keyframe is not a clean start."""

    def _session(self, coord, whole: bool):
        from custom_components.tuya_peephole.recorder import (
            RecordingSession,
            RecordingStats,
        )

        _sync_executor(coord.hass)
        session = RecordingSession(coord, "/tmp/cut_keyframe.mp4.tmp")
        session._writer = MagicMock()
        session._writer.stats = RecordingStats(3, 0.2, "h264", 1280, 720)
        session._writer.first_keyframe = b"keyframe"
        session._writer.codec = "h264"
        session._receiver = MagicMock()
        session._receiver._RTCRtpReceiver__keyframe_required = False
        return session, patch(
            "custom_components.tuya_peephole.recorder.keyframe_is_whole",
            return_value=whole,
        )

    @pytest.mark.asyncio
    async def test_cut_keyframe_is_refused(self, mock_recording_coordinator) -> None:
        session, check = self._session(mock_recording_coordinator, whole=False)

        with check as keyframe_is_whole:
            assert await session.async_wait_clean_start(1, 0.01) is False

        keyframe_is_whole.assert_called_once_with(b"keyframe", "h264")

    @pytest.mark.asyncio
    async def test_whole_keyframe_is_checked_once_and_released(
        self, mock_recording_coordinator
    ) -> None:
        session, check = self._session(mock_recording_coordinator, whole=True)

        with check as keyframe_is_whole:
            assert await session.async_wait_clean_start(1, 0.01) is True
            assert await session.async_wait_clean_start(1, 0.01) is True

        keyframe_is_whole.assert_called_once()
        assert session._writer.first_keyframe is None  # not kept in memory


class TestNothingIsLeftRunning:
    """Whatever interrupts a start, no stream and no partial file remain."""

    async def _hanging_start(self, manager, target: Path):
        """Start a clip whose stream never becomes clean; return the task."""
        reached = asyncio.Event()
        session = _session()

        async def hang(*_args, **_kwargs) -> bool:
            Path(session._output_path).write_bytes(b"partial")
            reached.set()
            await asyncio.Event().wait()
            return True

        session.async_wait_clean_start = AsyncMock(side_effect=hang)
        task = asyncio.ensure_future(
            _start(manager, [session], filename=str(target))
        )
        await reached.wait()
        return task, session

    @pytest.mark.asyncio
    async def test_cancelled_start(self, mock_recording_coordinator, tmp_path) -> None:
        coord = mock_recording_coordinator
        manager = _manager(coord, tmp_path)
        target = tmp_path / "clip.mp4"
        task, session = await self._hanging_start(manager, target)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        session.async_stop.assert_awaited_once()
        assert not Path(str(target) + ".tmp").exists()
        assert manager.is_recording is False
        assert _events(coord.hass, "tuya_peephole_recording_failed") == [
            {
                "device_id": "test_device_id_abc123",
                "reason": "cancelled",
                "path": str(target),
            }
        ]

    @pytest.mark.asyncio
    async def test_unload_during_start(
        self, mock_recording_coordinator, tmp_path
    ) -> None:
        coord = mock_recording_coordinator
        manager = _manager(coord, tmp_path)
        target = tmp_path / "clip.mp4"
        task, session = await self._hanging_start(manager, target)

        await manager.async_teardown()

        assert task.cancelled()
        session.async_stop.assert_awaited_once()
        assert not Path(str(target) + ".tmp").exists()
        assert manager.is_recording is False
        # and nothing starts afterwards
        coord.hass.bus.async_fire.reset_mock()
        assert await manager.async_start_recording() is False
        manager._on_motion_event()
        coord.hass.bus.async_fire.assert_not_called()

    @pytest.mark.asyncio
    async def test_unload_during_a_clip_saves_it(
        self, mock_recording_coordinator, tmp_path
    ) -> None:
        from custom_components.tuya_peephole.recorder import RecordingStats

        coord = mock_recording_coordinator
        manager = _manager(coord, tmp_path)
        target = tmp_path / "clip.mp4"
        session = _session()
        session.stats = RecordingStats(40, 4.0, "h264", 1280, 720)
        result, created, _ = await _start(manager, [session], filename=str(target))
        assert result is True
        Path(created[0][1]).write_bytes(b"x" * 100)

        await manager.async_teardown()

        assert target.read_bytes() == b"x" * 100
        saved = _events(coord.hass, "tuya_peephole_recording_saved")
        assert [event["path"] for event in saved] == [str(target)]

    @pytest.mark.asyncio
    async def test_start_that_raises(self, mock_recording_coordinator, tmp_path) -> None:
        coord = mock_recording_coordinator
        manager = _manager(coord, tmp_path)
        target = tmp_path / "clip.mp4"
        session = _session()
        session.async_start = AsyncMock(side_effect=RuntimeError("boom"))

        with pytest.raises(RuntimeError):
            await _start(manager, [session], filename=str(target))

        session.async_stop.assert_awaited_once()
        assert manager.is_recording is False
        failed = _events(coord.hass, "tuya_peephole_recording_failed")
        assert [event["reason"] for event in failed] == ["error"]

    @pytest.mark.asyncio
    async def test_existing_file_is_not_overwritten(
        self, mock_recording_coordinator, tmp_path
    ) -> None:
        coord = mock_recording_coordinator
        manager = _manager(coord, tmp_path)
        target = tmp_path / "clip.mp4"
        target.write_bytes(b"an earlier clip")

        result, created, _ = await _start(
            manager, [_session()], filename=str(target)
        )

        assert result is False
        assert created == []
        assert target.read_bytes() == b"an earlier clip"
        failed = _events(coord.hass, "tuya_peephole_recording_failed")
        assert [event["reason"] for event in failed] == ["file_exists"]

    @pytest.mark.asyncio
    async def test_failed_wake_does_not_break_the_clip(
        self, mock_recording_coordinator, tmp_path
    ) -> None:
        from custom_components.tuya_peephole.models import CameraState

        coord = mock_recording_coordinator
        coord.camera_state = CameraState.SLEEPING
        coord.async_wake_camera = AsyncMock(side_effect=RuntimeError("mqtt"))
        manager = _manager(coord, tmp_path)

        result, _, _ = await _start(manager, [_session()])
        await asyncio.sleep(0)

        assert result is True
        coord.async_wake_camera.assert_awaited_once_with(force=True)
        assert manager._wake_task.exception() is None


class TestContinuousKeepsToItsOwn:
    """Continuous mode and requested clips do not step on each other."""

    def _continuous_manager(self, coord, tmp_path):
        manager = _manager(coord, tmp_path)
        manager.update_options(7, 60, True, continuous=True)
        coord.is_charging = True
        return manager

    @pytest.mark.asyncio
    async def test_waits_while_a_requested_clip_is_recorded(
        self, mock_recording_coordinator, tmp_path
    ) -> None:
        coord = mock_recording_coordinator
        manager = self._continuous_manager(coord, tmp_path)
        requested = manager._active_session = MagicMock()
        manager.async_start_recording = AsyncMock(return_value=False)
        manager._async_stop_recording_cb = AsyncMock()

        # The loop polls every few seconds; end it at the second poll
        with patch(
            "custom_components.tuya_peephole.recorder.asyncio.sleep",
            AsyncMock(side_effect=[None, asyncio.CancelledError()]),
        ):
            await manager._continuous_recording_loop()

        manager.async_start_recording.assert_not_called()
        coord.hass.bus.async_fire.assert_not_called()  # no false "failed"
        # ...and switching continuous mode off left the clip alone
        manager._async_stop_recording_cb.assert_not_awaited()
        assert manager._active_session is requested

    @pytest.mark.asyncio
    async def test_switching_off_finalizes_its_own_segment(
        self, mock_recording_coordinator, tmp_path
    ) -> None:
        coord = mock_recording_coordinator
        manager = self._continuous_manager(coord, tmp_path)
        segment = MagicMock()

        async def start(**_kwargs) -> bool:
            manager._active_session = segment
            return True

        manager.async_start_recording = AsyncMock(side_effect=start)
        manager._async_stop_recording_cb = AsyncMock()

        with patch(
            "custom_components.tuya_peephole.recorder.asyncio.sleep",
            AsyncMock(side_effect=asyncio.CancelledError()),
        ):
            await manager._continuous_recording_loop()

        manager.async_start_recording.assert_awaited_once_with(duration=3600)
        manager._async_stop_recording_cb.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_stop_continuous_leaves_a_requested_clip(
        self, mock_recording_coordinator, tmp_path
    ) -> None:
        coord = mock_recording_coordinator
        manager = self._continuous_manager(coord, tmp_path)
        requested = manager._active_session = MagicMock()
        requested.async_stop = AsyncMock()

        await manager.async_stop_continuous()

        assert manager._active_session is requested
        requested.async_stop.assert_not_awaited()


# ---------------------------------------------------------------------------
# Saved and failed events
# ---------------------------------------------------------------------------


class TestRecordingEvents:
    """Finalizing a clip tells automations where it is, or why it is not."""

    def _manager_with_session(self, coord, tmp_file: Path, frames: int):
        from custom_components.tuya_peephole.recorder import (
            RecordingManager,
            RecordingStats,
        )

        _sync_executor(coord.hass)
        manager = RecordingManager(coord.hass, coord)
        session = MagicMock()
        session.async_stop = AsyncMock()
        session._output_path = str(tmp_file)
        session.stats = RecordingStats(frames, 59.94, "h264", 1280, 720)
        manager._active_session = session
        return manager

    @pytest.mark.asyncio
    async def test_saved_event_describes_the_clip(
        self, mock_recording_coordinator, tmp_path
    ) -> None:
        coord = mock_recording_coordinator
        tmp_file = tmp_path / "door_2027-01-02_01-30-00.mp4.tmp"
        tmp_file.write_bytes(b"x" * 2048)
        manager = self._manager_with_session(coord, tmp_file, frames=900)

        await manager._async_stop_recording_cb()

        final = tmp_path / "door_2027-01-02_01-30-00.mp4"
        assert final.exists() and not tmp_file.exists()
        coord.hass.bus.async_fire.assert_called_once_with(
            "tuya_peephole_recording_saved",
            {
                "device_id": "test_device_id_abc123",
                "path": str(final),
                "filename": "door_2027-01-02_01-30-00.mp4",
                "duration": 59.9,
                "size": 2048,
                "frames": 900,
                "codec": "h264",
            },
        )
        assert manager.is_recording is False

    @pytest.mark.asyncio
    async def test_clip_without_video_is_removed_and_announced(
        self, mock_recording_coordinator, tmp_path
    ) -> None:
        coord = mock_recording_coordinator
        tmp_file = tmp_path / "empty.mp4.tmp"
        tmp_file.write_bytes(b"")
        manager = self._manager_with_session(coord, tmp_file, frames=0)

        await manager._async_stop_recording_cb()

        assert not tmp_file.exists()
        assert not (tmp_path / "empty.mp4").exists()
        coord.hass.bus.async_fire.assert_called_once_with(
            "tuya_peephole_recording_failed",
            {
                "device_id": "test_device_id_abc123",
                "reason": "no_video",
                "path": str(tmp_path / "empty.mp4"),
            },
        )

    @pytest.mark.asyncio
    async def test_missing_file_is_announced(
        self, mock_recording_coordinator, tmp_path
    ) -> None:
        coord = mock_recording_coordinator
        manager = self._manager_with_session(
            coord, tmp_path / "never_written.mp4.tmp", frames=0
        )

        await manager._async_stop_recording_cb()

        events = coord.hass.bus.async_fire.call_args_list
        assert [call.args[0] for call in events] == [
            "tuya_peephole_recording_failed"
        ]
        assert events[0].args[1]["reason"] == "no_video"


# ---------------------------------------------------------------------------
# Record Clip button
# ---------------------------------------------------------------------------


class TestRecordButton:
    """The button lets an automation record a clip on its own trigger."""

    def _button(self, mock_coordinator, recorder):
        from custom_components.tuya_peephole.button import TuyaRecordButton
        from custom_components.tuya_peephole.const import DOMAIN

        button = TuyaRecordButton(mock_coordinator, "entry1")
        button.hass = MagicMock()
        button.hass.data = (
            {DOMAIN: {"entry1_recorder": recorder}} if recorder else {DOMAIN: {}}
        )
        return button

    def test_identity(self, mock_coordinator) -> None:
        button = self._button(mock_coordinator, MagicMock())

        assert button._attr_unique_id == "test_device_id_abc123_record_clip"
        assert button._attr_name == "Record Clip"

    @pytest.mark.asyncio
    async def test_press_starts_a_recording(self, mock_coordinator) -> None:
        recorder = MagicMock()
        recorder.is_recording = False
        recorder.async_start_recording = AsyncMock(return_value=True)

        await self._button(mock_coordinator, recorder).async_press()

        recorder.async_start_recording.assert_awaited_once_with()

    @pytest.mark.asyncio
    async def test_press_while_recording_does_nothing(
        self, mock_coordinator
    ) -> None:
        recorder = MagicMock()
        recorder.is_recording = True  # also while a clip is starting
        recorder.async_start_recording = AsyncMock(return_value=False)

        await self._button(mock_coordinator, recorder).async_press()

        recorder.async_start_recording.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_press_raises_when_recording_does_not_start(
        self, mock_coordinator
    ) -> None:
        from homeassistant.exceptions import HomeAssistantError

        recorder = MagicMock()
        recorder.is_recording = False
        recorder.async_start_recording = AsyncMock(return_value=False)

        with pytest.raises(HomeAssistantError, match="did not start"):
            await self._button(mock_coordinator, recorder).async_press()

    @pytest.mark.asyncio
    async def test_press_raises_without_a_recording_manager(
        self, mock_coordinator
    ) -> None:
        from homeassistant.exceptions import HomeAssistantError

        with pytest.raises(HomeAssistantError, match="not available"):
            await self._button(mock_coordinator, None).async_press()
