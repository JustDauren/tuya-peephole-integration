"""Registration, validation and routing for tuya_peephole.record_clip."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
import voluptuous as vol
from homeassistant.exceptions import ServiceValidationError

from custom_components.tuya_peephole import RECORD_CLIP_SCHEMA, async_setup
from custom_components.tuya_peephole.const import DOMAIN

_FILE = "/media/peephole/visitor.mp4"


@pytest.mark.asyncio
async def test_register_once_and_route_calls(mock_hass) -> None:
    """Resolve entries at call time, including after unload or reload."""
    assert await async_setup(mock_hass, {})
    registration = mock_hass.services.async_register
    registration.assert_called_once()
    domain, service, handler = registration.call_args.args
    schema = registration.call_args.kwargs["schema"]
    assert (domain, service) == (DOMAIN, "record_clip")

    def call(**kwargs):
        data = schema({"filename": _FILE, **kwargs})
        return handler(MagicMock(hass=mock_hass, data=data))

    with pytest.raises(ServiceValidationError):
        call()

    first = MagicMock()
    entries = mock_hass.data[DOMAIN] = {"first": first}
    assert call() is None
    first.live_stream.record_clip.assert_called_once_with(_FILE, 20, 10)
    with pytest.raises(ServiceValidationError):
        call(config_entry_id="missing")

    second = entries["second"] = MagicMock()
    with pytest.raises(ServiceValidationError):
        call()
    call(config_entry_id="second", duration=300, lookback=0)
    second.live_stream.record_clip.assert_called_once_with(_FILE, 300, 0)
    first.live_stream.record_clip.assert_called_once()

    del entries["first"]
    call(duration=1.0, lookback=60.0)
    second.live_stream.record_clip.assert_called_with(_FILE, 1, 60)


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"filename": "relative.mp4"},
        {"filename": "/media/clip.mkv"},
        {"filename": "/media/clip.mp4/"},
        {"filename": "/media/.mp4"},
        {"filename": "/media/null\0.mp4"},
        {"filename": _FILE, "duration": 0},
        {"filename": _FILE, "duration": True},
        {"filename": _FILE, "duration": 10.5},
        {"filename": _FILE, "duration": 301},
        {"filename": _FILE, "lookback": -1},
        {"filename": _FILE, "lookback": 61},
    ],
)
def test_reject_invalid_calls(fields) -> None:
    with pytest.raises(vol.Invalid):
        RECORD_CLIP_SCHEMA(fields)
