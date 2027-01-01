"""Tests for the tuya_peephole.record service."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import voluptuous as vol

from custom_components.tuya_peephole import (
    SERVICE_RECORD_SCHEMA,
    _async_register_services,
    _recorders,
)
from custom_components.tuya_peephole.const import DOMAIN, SERVICE_RECORD
from homeassistant.exceptions import HomeAssistantError


def _hass(recorders: dict[str, MagicMock], allowed: bool = True) -> MagicMock:
    hass = MagicMock()
    hass.data = {DOMAIN: {}}
    for entry_id, recorder in recorders.items():
        hass.data[DOMAIN][entry_id] = MagicMock()  # the coordinator
        hass.data[DOMAIN][f"{entry_id}_recorder"] = recorder
    hass.services.has_service.return_value = False
    hass.config.is_allowed_path = MagicMock(return_value=allowed)
    # the service only schedules the start
    hass.async_create_task = MagicMock(side_effect=lambda coro: coro.close())
    return hass


def _recorder() -> MagicMock:
    recorder = MagicMock()
    recorder.async_start_recording = AsyncMock(return_value=True)
    return recorder


def _handler(hass: MagicMock):
    _async_register_services(hass)
    domain, name, handler = hass.services.async_register.call_args.args
    assert (domain, name) == (DOMAIN, SERVICE_RECORD)
    assert hass.services.async_register.call_args.kwargs["schema"] is (
        SERVICE_RECORD_SCHEMA
    )
    return handler


def _call(**data) -> SimpleNamespace:
    return SimpleNamespace(data=SERVICE_RECORD_SCHEMA(data))


class TestRegistration:
    def test_registered_once_for_all_entries(self) -> None:
        hass = _hass({"e1": _recorder()})
        _async_register_services(hass)
        hass.services.has_service.return_value = True
        _async_register_services(hass)

        assert hass.services.async_register.call_count == 1

    def test_recorders_are_found_by_entry_id(self) -> None:
        first, second = _recorder(), _recorder()
        hass = _hass({"e1": first, "e2": second})

        assert _recorders(hass) == {"e1": first, "e2": second}


class TestSchema:
    def test_all_fields_are_optional(self) -> None:
        assert SERVICE_RECORD_SCHEMA({}) == {}

    def test_duration_is_a_whole_number_of_seconds(self) -> None:
        assert SERVICE_RECORD_SCHEMA({"duration": "45"}) == {"duration": 45}

    @pytest.mark.parametrize("duration", [0, 4, 601, "long"])
    def test_duration_out_of_range_is_refused(self, duration) -> None:
        with pytest.raises(vol.Invalid):
            SERVICE_RECORD_SCHEMA({"duration": duration})

    def test_unknown_field_is_refused(self) -> None:
        with pytest.raises(vol.Invalid):
            SERVICE_RECORD_SCHEMA({"path": "/media/x.mp4"})


class TestRecordService:
    @pytest.mark.asyncio
    async def test_starts_a_clip_and_returns(self) -> None:
        recorder = _recorder()
        hass = _hass({"e1": recorder})
        handler = _handler(hass)

        await handler(
            _call(duration=30, filename="/media/domofon/glazok_1.mp4")
        )

        recorder.async_start_recording.assert_called_once_with(
            duration=30, filename="/media/domofon/glazok_1.mp4"
        )
        # scheduled, not awaited: the caller does not wait for the camera
        hass.async_create_task.assert_called_once()
        recorder.async_start_recording.assert_not_awaited()
        hass.config.is_allowed_path.assert_called_once_with(
            "/media/domofon/glazok_1.mp4"
        )

    @pytest.mark.asyncio
    async def test_defaults_come_from_the_options(self) -> None:
        recorder = _recorder()
        handler = _handler(_hass({"e1": recorder}))

        await handler(_call())

        recorder.async_start_recording.assert_called_once_with(
            duration=None, filename=None
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "filename",
        ["clips/door.mp4", "/media/domofon/door.mkv", "/media/domofon/door"],
    )
    async def test_filename_must_be_a_full_mp4_path(self, filename) -> None:
        recorder = _recorder()
        handler = _handler(_hass({"e1": recorder}))

        with pytest.raises(HomeAssistantError, match="full path"):
            await handler(_call(filename=filename))

        recorder.async_start_recording.assert_not_called()

    @pytest.mark.asyncio
    async def test_folder_must_be_allowed(self) -> None:
        recorder = _recorder()
        handler = _handler(_hass({"e1": recorder}, allowed=False))

        with pytest.raises(HomeAssistantError, match="allowlist_external_dirs"):
            await handler(_call(filename="/etc/door.mp4"))

        recorder.async_start_recording.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_camera_loaded(self) -> None:
        handler = _handler(_hass({}))

        with pytest.raises(HomeAssistantError, match="No Tuya Peephole camera"):
            await handler(_call())

    @pytest.mark.asyncio
    async def test_unknown_entry(self) -> None:
        handler = _handler(_hass({"e1": _recorder()}))

        with pytest.raises(HomeAssistantError, match="No loaded"):
            await handler(_call(entry_id="other"))

    @pytest.mark.asyncio
    async def test_entry_is_picked_by_id(self) -> None:
        first, second = _recorder(), _recorder()
        handler = _handler(_hass({"e1": first, "e2": second}))

        await handler(_call(entry_id="e2", filename="/media/x/door.mp4"))

        first.async_start_recording.assert_not_called()
        second.async_start_recording.assert_called_once_with(
            duration=None, filename="/media/x/door.mp4"
        )

    @pytest.mark.asyncio
    async def test_one_file_cannot_serve_two_cameras(self) -> None:
        first, second = _recorder(), _recorder()
        handler = _handler(_hass({"e1": first, "e2": second}))

        with pytest.raises(HomeAssistantError, match="entry_id is required"):
            await handler(_call(filename="/media/x/door.mp4"))

        first.async_start_recording.assert_not_called()
        second.async_start_recording.assert_not_called()
