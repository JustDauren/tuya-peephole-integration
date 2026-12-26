"""Tests for the live camera entity."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from custom_components.tuya_peephole import camera as camera_module
from custom_components.tuya_peephole.camera import TuyaPeepholeCamera
from custom_components.tuya_peephole.models import CameraState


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
    viewer = opened.__enter__.return_value
    still_stream.assert_awaited_once_with(
        "request", viewer.async_next_jpeg, "image/jpeg", 0
    )
    opened.__exit__.assert_called_once()
