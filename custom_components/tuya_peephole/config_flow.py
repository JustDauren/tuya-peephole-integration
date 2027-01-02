"""Config flow for Tuya Peephole Camera integration.

Two-step flow:
1. Credentials: email + password + region → login → fetch device list
2. Device selection: pick camera from discovered devices → auto-fill device_id + local_key
"""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlow, OptionsFlow
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.aiohttp_client import async_create_clientsession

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
    REGION_NAMES,
    REGIONS,
    VIDEO_TRANSPORTS,
)
from .exceptions import TuyaApiError, TuyaAuthError

_LOGGER = logging.getLogger(__name__)

STEP_CREDENTIALS_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_EMAIL): str,
        vol.Required(CONF_PASSWORD): str,
        vol.Required(CONF_REGION, default="eu"): vol.In(REGION_NAMES),
    }
)


class TuyaPeepholeConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Tuya Peephole Camera."""

    VERSION = 1
    _reauth_entry: ConfigEntry | None = None
    _api: TuyaSmartAPI | None = None

    def __init__(self) -> None:
        """Keep mutable flow data local to this instance."""
        super().__init__()
        self._devices: list[dict[str, Any]] = []
        self._credentials: dict[str, Any] = {}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow."""
        return TuyaPeepholeOptionsFlow(config_entry)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 1: Collect credentials and login."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._credentials = user_input
            region = user_input[CONF_REGION]

            try:
                session = async_create_clientsession(self.hass)
                self._api = TuyaSmartAPI(
                    session=session,
                    host=REGIONS[region],
                    email=user_input[CONF_EMAIL],
                    password=user_input[CONF_PASSWORD],
                    country_code=region.upper(),
                )
                _LOGGER.debug("Attempting Tuya login for %s (region=%s)", user_input[CONF_EMAIL], region)
                await self._api.async_login()
                _LOGGER.debug("Login successful, uid=%s", self._api.uid)

                # Try to auto-discover devices (optional — falls back to manual)
                try:
                    self._devices = await self._api.async_get_device_list()
                except TuyaApiError:
                    _LOGGER.warning("Device list API failed, trying fallback")
                    try:
                        self._devices = await self._api.async_get_device_list_fallback()
                    except TuyaApiError:
                        _LOGGER.warning("Fallback also failed, using manual entry")
                        self._devices = []
            except TuyaAuthError as err:
                _LOGGER.warning("Auth failed: %s", err)
                errors["base"] = "invalid_auth"
            except TuyaApiError as err:
                _LOGGER.error("API error during login: %s", err)
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error during setup")
                errors["base"] = "unknown"
            else:
                if self._devices:
                    _LOGGER.debug("Found %d devices", len(self._devices))
                    return await self.async_step_device()
                else:
                    _LOGGER.info("No devices discovered, using manual entry")
                    return await self.async_step_manual()

        return self.async_show_form(
            step_id="user",
            data_schema=STEP_CREDENTIALS_SCHEMA,
            errors=errors,
        )

    async def async_step_device(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Step 2: Select device from discovered list."""
        errors: dict[str, str] = {}

        if user_input is not None:
            selected_id = user_input[CONF_DEVICE_ID]

            # Find selected device to get local_key
            device = next(
                (d for d in self._devices if d.get("id") == selected_id),
                None,
            )
            if device is None:
                errors["base"] = "device_not_found"
            else:
                await self.async_set_unique_id(selected_id)
                self._abort_if_unique_id_configured()

                local_key = device.get("localKey", "")
                device_name = device.get("name", selected_id)

                return self.async_create_entry(
                    title=f"Tuya Peephole {device_name}",
                    data={
                        CONF_EMAIL: self._credentials[CONF_EMAIL],
                        CONF_PASSWORD: self._credentials[CONF_PASSWORD],
                        CONF_REGION: self._credentials[CONF_REGION],
                        CONF_DEVICE_ID: selected_id,
                        CONF_LOCAL_KEY: local_key,
                    },
                )

        # Build device selector: show name + id for each device
        device_options = {
            d["id"]: f"{d.get('name', 'Unknown')} ({d['id'][:8]}...)"
            for d in self._devices
            if "id" in d
        }

        if not device_options:
            return self.async_abort(reason="no_devices")

        device_schema = vol.Schema(
            {
                vol.Required(CONF_DEVICE_ID): vol.In(device_options),
            }
        )

        return self.async_show_form(
            step_id="device",
            data_schema=device_schema,
            errors=errors,
        )

    async def async_step_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Fallback: manual device_id + local_key entry."""
        errors: dict[str, str] = {}

        if user_input is not None:
            device_id = user_input[CONF_DEVICE_ID]
            local_key = user_input[CONF_LOCAL_KEY]

            await self.async_set_unique_id(device_id)
            self._abort_if_unique_id_configured()

            return self.async_create_entry(
                title=f"Tuya Peephole {device_id[:8]}...",
                data={
                    CONF_EMAIL: self._credentials[CONF_EMAIL],
                    CONF_PASSWORD: self._credentials[CONF_PASSWORD],
                    CONF_REGION: self._credentials[CONF_REGION],
                    CONF_DEVICE_ID: device_id,
                    CONF_LOCAL_KEY: local_key,
                },
            )

        manual_schema = vol.Schema(
            {
                vol.Required(CONF_DEVICE_ID): str,
                vol.Required(CONF_LOCAL_KEY): str,
            }
        )

        return self.async_show_form(
            step_id="manual",
            data_schema=manual_schema,
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> FlowResult:
        """Handle reauth trigger from token refresh failure."""
        self._reauth_entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle reauth confirmation — collect and validate new credentials."""
        errors: dict[str, str] = {}
        assert self._reauth_entry is not None

        if user_input is not None:
            try:
                session = async_create_clientsession(self.hass)
                region = self._reauth_entry.data[CONF_REGION]
                api = TuyaSmartAPI(
                    session=session,
                    host=REGIONS[region],
                    email=user_input[CONF_EMAIL],
                    password=user_input[CONF_PASSWORD],
                    country_code=region.upper(),
                )
                await api.async_login()
            except TuyaAuthError:
                errors["base"] = "invalid_auth"
            except TuyaApiError:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error during reauth")
                errors["base"] = "unknown"
            else:
                self.hass.config_entries.async_update_entry(
                    self._reauth_entry,
                    data={**self._reauth_entry.data, **user_input},
                )
                return self.async_abort(reason="reauth_successful")

        existing = self._reauth_entry.data
        reauth_schema = vol.Schema(
            {
                vol.Required(
                    CONF_EMAIL, default=existing.get(CONF_EMAIL, "")
                ): str,
                vol.Required(CONF_PASSWORD): str,
            }
        )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=reauth_schema,
            errors=errors,
        )


class TuyaPeepholeOptionsFlow(OptionsFlow):
    """Handle the integration's options."""

    def __init__(self, entry: ConfigEntry) -> None:
        """Initialize the flow."""
        self._entry = entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Show and save the options."""
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)
        options = self._entry.options
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_STREAM_ON_MOTION,
                        default=options.get(CONF_STREAM_ON_MOTION, False),
                    ): bool,
                    vol.Required(
                        CONF_STANDBY_STREAM,
                        default=options.get(CONF_STANDBY_STREAM, False),
                    ): bool,
                    vol.Required(
                        CONF_PREROLL_SECONDS,
                        default=options.get(
                            CONF_PREROLL_SECONDS, DEFAULT_PREROLL_SECONDS
                        ),
                    ): vol.All(int, vol.Range(min=0, max=60)),
                    vol.Required(
                        CONF_VIDEO_TRANSPORT,
                        default=options.get(
                            CONF_VIDEO_TRANSPORT, DEFAULT_VIDEO_TRANSPORT
                        ),
                    ): vol.In(VIDEO_TRANSPORTS),
                    vol.Required(
                        CONF_UNVERIFIED_MQTT,
                        default=options.get(CONF_UNVERIFIED_MQTT, False),
                    ): bool,
                }
            ),
        )
