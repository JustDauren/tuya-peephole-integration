"""Battery level sensor for the Tuya Peephole Camera integration."""

from __future__ import annotations

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import TuyaPeepholeCoordinator
from .entity import TuyaPeepholeEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the battery sensor from a config entry."""
    coordinator: TuyaPeepholeCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([TuyaBatterySensor(coordinator)])


class TuyaBatterySensor(TuyaPeepholeEntity, RestoreSensor):
    """Battery level as last reported by the camera.

    The camera only reports it while awake, so the last value is restored
    after a restart instead of waking the camera to ask.
    """

    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: TuyaPeepholeCoordinator) -> None:
        """Initialize the battery sensor."""
        super().__init__(coordinator, "battery", "Battery")
        self._restored_value: int | None = None

    async def async_added_to_hass(self) -> None:
        """Restore the level known before the restart."""
        await super().async_added_to_hass()
        if (last := await self.async_get_last_sensor_data()) is not None:
            self._restored_value = last.native_value

    @property
    def native_value(self) -> int | None:
        """Return the battery percentage, or None if never reported."""
        level = (self.coordinator.data or {}).get("battery_level")
        return self._restored_value if level is None else level
