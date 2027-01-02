"""Tuya Peephole Camera integration for Home Assistant.

Sets up the coordinator, forwards the entity platforms (motion sensor,
live camera, snapshot button, snapshot image and battery sensor), and
manages token refresh and clean teardown.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import TYPE_CHECKING

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    ServiceValidationError,
)
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.event import async_track_time_interval

from .api import TuyaSmartAPI
from .const import (
    CONF_DEVICE_ID,
    CONF_EMAIL,
    CONF_LOCAL_KEY,
    CONF_PASSWORD,
    CONF_PREROLL_SECONDS,
    CONF_REGION,
    CONF_STANDBY_STREAM,
    CONF_STREAM_ON_MOTION,
    CONF_UNVERIFIED_MQTT,
    CONF_VIDEO_TRANSPORT,
    DEFAULT_PREROLL_SECONDS,
    DEFAULT_VIDEO_TRANSPORT,
    DOMAIN,
    REGIONS,
    SERVICE_RECORD_CLIP,
    TOKEN_REFRESH_HOURS,
)
from .coordinator import TuyaPeepholeCoordinator
from .exceptions import TuyaApiError, TuyaAuthError
from .mp4 import is_clip_filename

if TYPE_CHECKING:
    from homeassistant.core import ServiceCall
    from homeassistant.helpers.typing import ConfigType

_LOGGER = logging.getLogger(__name__)

TOKEN_REFRESH_INTERVAL = timedelta(hours=TOKEN_REFRESH_HOURS)

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CAMERA,
    Platform.IMAGE,
    Platform.SENSOR,
]

# Unique id suffixes of entities that earlier versions created (doorbell,
# signal sensor, awake sensor, wake button). Their registry entries
# are removed so they don't linger as unavailable.
REMOVED_ENTITY_KEYS = (
    "doorbell",
    "signal_strength",
    "camera_awake",
    "wake_camera",
)


def _clip_filename(value: str) -> str:
    """Check syntax here. The writer checks the allowlist and disk off-loop."""
    if not is_clip_filename(value):
        raise vol.Invalid("An absolute path ending in .mp4 is required")
    return value


def _seconds(value: object) -> int:
    """Accept whole seconds, including integral floats from number selectors."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if not isinstance(value, int) or isinstance(value, bool):
        raise vol.Invalid("Use a whole number of seconds")
    return value


RECORD_CLIP_SCHEMA = vol.Schema(
    {
        vol.Required("filename"): vol.All(str, _clip_filename),
        vol.Optional("duration", default=20): vol.All(
            _seconds, vol.Range(min=1, max=300)
        ),
        vol.Optional("lookback", default=10): vol.All(
            _seconds, vol.Range(min=0, max=60)
        ),
        vol.Optional("config_entry_id"): str,
    }
)


@callback
def _async_record_clip(call: ServiceCall) -> None:
    """Start or extend a clip on one loaded camera."""
    entries = call.hass.data.get(DOMAIN, {})
    entry_id = call.data.get("config_entry_id")
    if entry_id is None and len(entries) == 1:
        entry_id = next(iter(entries))
    if entry_id not in entries:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="select_camera"
        )
    entries[entry_id].live_stream.record_clip(
        call.data["filename"], call.data["duration"], call.data["lookback"]
    )


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the action once, independently of entry reloads."""
    hass.services.async_register(
        DOMAIN, SERVICE_RECORD_CLIP, _async_record_clip, schema=RECORD_CLIP_SCHEMA
    )
    return True


def _async_remove_stale_entities(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete registry entries of entities this version no longer provides."""
    registry = er.async_get(hass)
    stale = {
        f"{entry.data[CONF_DEVICE_ID]}_{key}" for key in REMOVED_ENTITY_KEYS
    }
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if entity.unique_id in stale:
            _LOGGER.info("Removing entity no longer provided: %s", entity.entity_id)
            registry.async_remove(entity.entity_id)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Tuya Peephole Camera from a config entry.

    Creates an API client, performs a fresh login, and registers
    a 6-hour token refresh interval to keep the session alive.
    """
    session = async_create_clientsession(hass)
    region = entry.data[CONF_REGION]

    api = TuyaSmartAPI(
        session=session,
        host=REGIONS[region],
        email=entry.data[CONF_EMAIL],
        password=entry.data[CONF_PASSWORD],
        country_code=region.upper(),
    )

    # Fresh login on startup (don't persist sid/cookies across restarts)
    try:
        await api.async_login()
    except TuyaAuthError as err:
        raise ConfigEntryAuthFailed(f"Authentication failed: {err}") from err
    except TuyaApiError as err:
        raise ConfigEntryNotReady(f"Cannot connect to Tuya API: {err}") from err

    # Create coordinator (owns MQTT client lifecycle)
    coordinator = TuyaPeepholeCoordinator(
        hass, api, entry.data[CONF_DEVICE_ID], entry.data[CONF_LOCAL_KEY]
    )
    coordinator.verify_mqtt_tls = not entry.options.get(CONF_UNVERIFIED_MQTT, False)

    # Connect MQTT explicitly (don't rely on _async_setup being called by DUC)
    try:
        await coordinator.async_connect_mqtt()
        _LOGGER.debug("MQTT connected")
    except Exception as err:
        # Home Assistant tries again with a new coordinator: this one must
        # not stay behind with a connection or a reconnect loop.
        await coordinator.async_teardown()
        raise ConfigEntryNotReady("MQTT connection failed") from err

    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator

    _async_remove_stale_entities(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await _async_options_updated(hass, entry)

    # Proactive token refresh every 6 hours (before session expiry)
    async def _async_refresh_token(_now) -> None:
        """Re-login to refresh the Tuya session token."""
        try:
            await api.async_login()
            _LOGGER.debug("Tuya session refreshed successfully")
        except TuyaAuthError:
            _LOGGER.error(
                "Token refresh failed: authentication error, starting reauth"
            )
            entry.async_start_reauth(hass)
        except TuyaApiError:
            _LOGGER.warning("Token refresh failed, will retry next interval")

    unsub = async_track_time_interval(
        hass, _async_refresh_token, TOKEN_REFRESH_INTERVAL
    )
    entry.async_on_unload(unsub)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    _LOGGER.debug("Tuya Peephole integration set up")
    return True


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Apply initial or updated options without reloading the entry."""
    coordinator: TuyaPeepholeCoordinator = hass.data[DOMAIN][entry.entry_id]
    verify = not entry.options.get(CONF_UNVERIFIED_MQTT, False)
    if coordinator.verify_mqtt_tls != verify:
        # It applies to the MQTT connection, which is made at setup
        hass.config_entries.async_schedule_reload(entry.entry_id)
        return
    coordinator.stream_on_motion = entry.options.get(CONF_STREAM_ON_MOTION, False)
    coordinator.live_stream.configure(
        entry.options.get(CONF_STANDBY_STREAM, False),
        entry.options.get(CONF_PREROLL_SECONDS, DEFAULT_PREROLL_SECONDS),
        entry.options.get(CONF_VIDEO_TRANSPORT, DEFAULT_VIDEO_TRANSPORT),
    )


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a Tuya Peephole Camera config entry.

    Unloads entity platforms, tears down the coordinator (disconnects MQTT),
    and removes stored data. The token refresh timer is cleaned up
    automatically via entry.async_on_unload.
    """
    unload_ok = await hass.config_entries.async_unload_platforms(
        entry, PLATFORMS
    )
    if unload_ok:
        coordinator: TuyaPeepholeCoordinator = hass.data[DOMAIN].pop(
            entry.entry_id
        )
        await coordinator.async_teardown()
    return unload_ok
