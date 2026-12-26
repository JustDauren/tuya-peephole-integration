"""Tests for the live camera entity."""

from __future__ import annotations

import io
from unittest.mock import ANY, AsyncMock, patch

import pytest

from custom_components.tuya_peephole import camera as camera_module
from custom_components.tuya_peephole.camera import TuyaPeepholeCamera
from custom_components.tuya_peephole.models import CameraState
from custom_components.tuya_peephole.placeholder import waking_jpeg


@pytest.fixture
def camera(mock_coordinator) -> TuyaPeepholeCamera:
    mock_coordinator.camera_state = CameraState.AWAKE
    mock_coordinator.last_snapshot = None
    return TuyaPeepholeCamera(mock_coordinator)


def test_unique_id(camera) -> None:
    assert camera._attr_unique_id == "test_device_id_abc123_camera"
    assert camera._attr_name == "Camera"


@pytest.mark.parametrize("state", list(CameraState))
def test_available_while_asleep_so_it_can_be_opened(
    camera, mock_coordinator, state
) -> None:
    mock_coordinator.camera_state = state
    assert camera.available is True


def test_unavailable_without_mqtt(camera, mock_coordinator) -> None:
    mock_coordinator.mqtt_client.is_connected = False
    assert camera.available is False


def test_is_streaming_follows_live_stream(camera, mock_coordinator) -> None:
    assert camera.is_streaming is False
    mock_coordinator.live_stream.active = True
    assert camera.is_streaming is True


@pytest.mark.asyncio
async def test_stills_never_open_a_stream(camera, mock_coordinator) -> None:
    assert await camera.async_camera_image() is None
    mock_coordinator.last_snapshot = b"snapshot"
    assert await camera.async_camera_image() == b"snapshot"
    mock_coordinator.live_stream.last_jpeg = b"live"
    assert await camera.async_camera_image() == b"live"
    mock_coordinator.live_stream.open.assert_not_called()
    mock_coordinator.async_wake_camera.assert_not_called()


@pytest.mark.asyncio
async def test_no_stream_without_mqtt(camera, mock_coordinator) -> None:
    mock_coordinator.mqtt_client.is_connected = False
    assert await camera.handle_async_mjpeg_stream("request") is None
    mock_coordinator.live_stream.open.assert_not_called()


@pytest.mark.asyncio
async def test_viewer_is_released_when_the_browser_leaves(
    camera, mock_coordinator
) -> None:
    opened = mock_coordinator.live_stream.open.return_value
    with (
        patch.object(
            camera_module,
            "async_get_still_stream",
            AsyncMock(side_effect=ConnectionResetError),
        ) as still_stream,
        pytest.raises(ConnectionResetError),
    ):
        await camera.handle_async_mjpeg_stream("request")
    still_stream.assert_awaited_once_with("request", ANY, "image/jpeg", 0)
    opened.__exit__.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("last_jpeg", "expected"),
    [(None, [b"waking", b"live", None]), (b"live", [b"live", None])],
)
async def test_waking_picture_until_there_is_video(
    camera, mock_coordinator, last_jpeg, expected
) -> None:
    live = mock_coordinator.live_stream
    live.last_jpeg = last_jpeg
    viewer = live.open.return_value.__enter__.return_value
    viewer.async_next_jpeg = AsyncMock(side_effect=[b"live", None])
    mock_coordinator.last_snapshot = b"old"  # must not pass for live video
    mock_coordinator.hass.async_add_executor_job = AsyncMock(
        side_effect=lambda func, *args: func(*args)
    )
    shown = []

    async def still_stream(_request, next_jpeg, _content_type, _interval):
        while (image := await next_jpeg()) is not None:
            shown.append(image)
        shown.append(None)

    with (
        patch.object(camera_module, "async_get_still_stream", still_stream),
        patch.object(camera_module, "waking_jpeg", lambda: b"waking"),
    ):
        await camera.handle_async_mjpeg_stream("request")
    assert shown == expected


def test_waking_picture_is_a_jpeg() -> None:
    image = pytest.importorskip("PIL.Image")
    with image.open(io.BytesIO(waking_jpeg())) as picture:
        assert picture.format == "JPEG"
        assert picture.size == (1280, 720)
