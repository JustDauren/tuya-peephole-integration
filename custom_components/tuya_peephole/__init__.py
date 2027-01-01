"""Tuya Peephole Camera integration for Home Assistant.

Sets up the coordinator, forwards entity platforms (binary_sensor, button),
and manages token refresh and clean teardown.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.event import async_track_time_interval

from .api import TuyaSmartAPI
from .const import (
    CONF_CONTINUOUS_RECORDING,
    CONF_DEVICE_ID,
    CONF_EMAIL,
    CONF_LOCAL_KEY,
    CONF_PASSWORD,
    CONF_REGION,
    DOMAIN,
    RECORDING_DURATION,
    REGIONS,
    RETENTION_DAYS,
    SERVICE_RECORD,
    TOKEN_REFRESH_HOURS,
)
from .recorder import RecordingManager
from .coordinator import TuyaPeepholeCoordinator
from .exceptions import TuyaApiError, TuyaAuthError

if TYPE_CHECKING:
    from homeassistant.core import ServiceCall

_LOGGER = logging.getLogger(__name__)

TOKEN_REFRESH_INTERVAL = timedelta(hours=TOKEN_REFRESH_HOURS)

ATTR_DURATION = "duration"
ATTR_FILENAME = "filename"
ATTR_ENTRY_ID = "entry_id"

SERVICE_RECORD_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_DURATION): vol.All(
            vol.Coerce(int), vol.Range(min=5, max=600)
        ),
        vol.Optional(ATTR_FILENAME): vol.All(str, vol.Length(min=1)),
        vol.Optional(ATTR_ENTRY_ID): str,
    }
)

_RECORDER_SUFFIX = "_recorder"

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CAMERA,
    Platform.EVENT,
    Platform.IMAGE,
    Platform.SENSOR,
]


def _recorders(hass: HomeAssistant) -> dict[str, RecordingManager]:
    """Return the recording managers of the loaded entries, by entry ID."""
    return {
        key.removesuffix(_RECORDER_SUFFIX): value
        for key, value in hass.data.get(DOMAIN, {}).items()
        if key.endswith(_RECORDER_SUFFIX)
    }


def _async_register_services(hass: HomeAssistant) -> None:
    """Register the record service (once for all entries)."""
    if hass.services.has_service(DOMAIN, SERVICE_RECORD):
        return

    async def _async_handle_record(call: ServiceCall) -> None:
        """Start a clip and return; events tell how it ended."""
        recorders = _recorders(hass)
        entry_id = call.data.get(ATTR_ENTRY_ID)
        filename = call.data.get(ATTR_FILENAME)
        if entry_id is None:
            targets = list(recorders.values())
        elif entry_id in recorders:
            targets = [recorders[entry_id]]
        else:
            raise HomeAssistantError(
                f"No loaded Tuya Peephole entry with ID {entry_id}"
            )
        if not targets:
            raise HomeAssistantError("No Tuya Peephole camera is loaded")
        if filename is not None:
            if len(targets) > 1:
                raise HomeAssistantError(
                    "entry_id is required with filename when several "
                    "cameras are set up"
                )
            path = Path(filename)
            if not path.is_absolute() or path.suffix.lower() != ".mp4":
                raise HomeAssistantError(
                    "filename must be a full path ending in .mp4"
                )
            if not hass.config.is_allowed_path(filename):
                raise HomeAssistantError(
                    f"Cannot write to {filename}: its folder is not in "
                    "allowlist_external_dirs"
                )
        for recorder in targets:
            hass.async_create_task(
                recorder.async_start_recording(
                    duration=call.data.get(ATTR_DURATION),
                    filename=filename,
                )
            )

    hass.services.async_register(
        DOMAIN,
        SERVICE_RECORD,
        _async_handle_record,
        schema=SERVICE_RECORD_SCHEMA,
    )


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

    # Connect MQTT explicitly (don't rely on _async_setup being called by DUC)
    try:
        await coordinator.async_connect_mqtt()
        _LOGGER.info("MQTT connected for device %s", entry.data[CONF_DEVICE_ID])
    except Exception as err:
        _LOGGER.error("MQTT connection failed: %s", err)
        raise ConfigEntryNotReady(f"MQTT connection failed: {err}") from err

    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator

    # Forward entity platforms (binary_sensor, button)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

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
        except TuyaApiError as err:
            _LOGGER.warning(
                "Token refresh failed, will retry next interval: %s", err
            )

    unsub = async_track_time_interval(
        hass, _async_refresh_token, TOKEN_REFRESH_INTERVAL
    )
    entry.async_on_unload(unsub)

    # Set up recording manager
    recording_manager = RecordingManager(hass, coordinator)
    await recording_manager.async_setup()

    # Apply options if already configured
    options = entry.options
    if options:
        recording_manager.update_options(
            retention_days=options.get("retention_days", RETENTION_DAYS),
            duration=options.get("recording_duration", RECORDING_DURATION),
            enabled=options.get("recording_enabled", True),
            continuous=options.get(CONF_CONTINUOUS_RECORDING, False),
        )

    # Store recording manager alongside coordinator
    hass.data[DOMAIN][f"{entry.entry_id}_recorder"] = recording_manager
    _async_register_services(hass)

    # Home Assistant does not unload entries when it stops: finalize a
    # running clip here, or its file would be left unplayable.
    async def _async_on_stop(_event: Any) -> None:
        await recording_manager.async_teardown()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_on_stop)
    )

    # Listen for options changes
    async def _async_options_updated(
        hass_ref: HomeAssistant, entry_ref: ConfigEntry
    ) -> None:
        """Update recording manager when options change."""
        rec_mgr: RecordingManager | None = hass_ref.data.get(DOMAIN, {}).get(
            f"{entry_ref.entry_id}_recorder"
        )
        if rec_mgr is not None:
            rec_mgr.update_options(
                retention_days=entry_ref.options.get(
                    "retention_days", RETENTION_DAYS
                ),
                duration=entry_ref.options.get(
                    "recording_duration", RECORDING_DURATION
                ),
                enabled=entry_ref.options.get("recording_enabled", True),
                continuous=entry_ref.options.get(
                    CONF_CONTINUOUS_RECORDING, False
                ),
            )
        # The continuous option may have just been switched
        _on_coordinator_update()

    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    # Continuous recording is opt-in: it runs only while the option is on
    # and the camera is on its charger. Coordinator listeners must be plain
    # callbacks (HA never awaits them), and stopping continuous mode also
    # stops the active recording, so act only when the wanted state flips.
    continuous_wanted = False

    @callback
    def _on_coordinator_update() -> None:
        """Start/stop continuous recording when charging or the option changes."""
        nonlocal continuous_wanted
        rec_mgr: RecordingManager | None = hass.data.get(DOMAIN, {}).get(
            f"{entry.entry_id}_recorder"
        )
        if rec_mgr is None:
            return
        wanted = bool(coordinator.is_charging) and bool(
            rec_mgr.continuous_enabled
        )
        if wanted == continuous_wanted:
            return
        continuous_wanted = wanted
        if wanted:
            hass.async_create_task(rec_mgr.async_start_continuous())
        else:
            hass.async_create_task(rec_mgr.async_stop_continuous())

    entry.async_on_unload(
        coordinator.async_add_listener(_on_coordinator_update)
    )

    _LOGGER.info(
        "Tuya Peephole integration set up for device %s",
        entry.data[CONF_DEVICE_ID],
    )
    return True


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
        # Tear down recording manager first
        recording_manager: RecordingManager | None = hass.data[DOMAIN].pop(
            f"{entry.entry_id}_recorder", None
        )
        if recording_manager is not None:
            await recording_manager.async_teardown()
        if not _recorders(hass):
            hass.services.async_remove(DOMAIN, SERVICE_RECORD)

        coordinator: TuyaPeepholeCoordinator = hass.data[DOMAIN].pop(
            entry.entry_id
        )
        await coordinator.async_teardown()
    return unload_ok
