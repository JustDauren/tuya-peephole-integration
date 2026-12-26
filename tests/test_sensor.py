"""Tests for the battery level sensor."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.tuya_peephole.coordinator import TuyaPeepholeCoordinator
from custom_components.tuya_peephole.models import TuyaMQTTMessage
from custom_components.tuya_peephole.sensor import TuyaBatterySensor

_TOPIC = "smart/decrypt/in/test_device"


def _message(value: str) -> TuyaMQTTMessage:
    # Shape copied from a real camera log
    payload = f'{{"protocol":4,"t":1797278877,"data":{{"dps":{{"145":{value}}}}}}}'
    return TuyaMQTTMessage.parse(_TOPIC, payload.encode())


@pytest.mark.parametrize("value, expected", [("62", 62), ("0", 0), ("100", 100)])
def test_battery_level_parsed(value, expected) -> None:
    assert _message(value).battery_level == expected


@pytest.mark.parametrize("value", ["101", "-1", "true", "null", '"abc"'])
def test_invalid_battery_level_ignored(value) -> None:
    assert _message(value).battery_level is None


@pytest.mark.parametrize(
    "payload",
    [
        b"\x00\x01",
        b"[]",
        b"{}",
        b'{"data":"x"}',
        b'{"data":{"dps":[]}}',
        b'{"protocol":4,"data":{"dps":{"146":"0"}}}',
    ],
)
def test_messages_without_battery_level(payload) -> None:
    assert TuyaMQTTMessage.parse(_TOPIC, payload).battery_level is None


def test_coordinator_keeps_last_level(mock_hass_with_loop) -> None:
    """Later messages without a level don't clear it."""
    coordinator = TuyaPeepholeCoordinator(
        mock_hass_with_loop, MagicMock(), "test_device", "key"
    )
    sensor = TuyaBatterySensor(coordinator)
    assert sensor.native_value is None

    coordinator._handle_mqtt_message(_message("62"))
    coordinator._handle_mqtt_message(
        TuyaMQTTMessage.parse(_TOPIC, b'{"protocol":4,"data":{"dps":{"149":false}}}')
    )

    assert sensor.native_value == 62


@pytest.mark.asyncio
async def test_level_restored_until_camera_reports(mock_coordinator) -> None:
    sensor = TuyaBatterySensor(mock_coordinator)
    sensor.async_get_last_sensor_data = AsyncMock(
        return_value=SimpleNamespace(native_value=70)
    )
    await sensor.async_added_to_hass()
    assert sensor.native_value == 70

    mock_coordinator.data = {"battery_level": 0}
    assert sensor.native_value == 0


@pytest.mark.asyncio
async def test_nothing_to_restore(mock_coordinator) -> None:
    sensor = TuyaBatterySensor(mock_coordinator)
    await sensor.async_added_to_hass()
    assert sensor.native_value is None
