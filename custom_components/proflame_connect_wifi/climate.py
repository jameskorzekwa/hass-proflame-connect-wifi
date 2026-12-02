"""Provides thermostat control for Proflame fireplaces."""
from datetime import datetime
from typing import Any

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityDescription,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from .client import Temperature
from .const import (
    DOMAIN,
    MAX_TEMPERATURE,
    MIN_TEMPERATURE,
    PROFLAME_COORDINATOR,
    OperatingMode,
    Preset,
)
from .coordinator import ProflameDataCoordinator
from .entity import ProflameEntity


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create the number for Proflame fireplaces."""
    entry_id = config_entry.entry_id
    coordinator: ProflameDataCoordinator = hass.data[DOMAIN][entry_id][
        PROFLAME_COORDINATOR
    ]
    climate = ProflameClimate(coordinator)
    async_add_entities([climate])


ATTR_AUTO_OFF_AT = "auto_off_at"
ATTR_ROOM_TEMPERATURE_SOURCE = "room_temperature_source"
ATTR_THERMOSTAT_ACTIVE = "thermostat_active"
ATTR_THERMOSTAT_FLAME = "thermostat_flame"
ATTR_THERMOSTAT_STATUS = "thermostat_status"

THERMOSTAT_PRESETS = {
    Preset.THERMOSTAT: OperatingMode.THERMOSTAT,
    Preset.SMART: OperatingMode.SMART,
}


class ProflameClimate(ProflameEntity, ClimateEntity, RestoreEntity):
    """Fireplace mode, with Thermostat and Smart run by Home Assistant."""

    _attr_hvac_modes = [
        HVACMode.HEAT,
        HVACMode.OFF,
    ]
    _attr_preset_modes = ["Off", "Manual", "Thermostat", "Smart"]
    _attr_supported_features = (
        ClimateEntityFeature.PRESET_MODE | ClimateEntityFeature.TARGET_TEMPERATURE
    )
    _attr_target_temperature_step = 1.0

    def __init__(self, coordinator: ProflameDataCoordinator) -> None:
        """Create new instance of the ProflameFlame class."""
        super().__init__(
            coordinator,
            ClimateEntityDescription(
                key="climate",
                translation_key="climate",
            ),
        )
        # HA converts capability attributes even while unavailable. Keep a valid
        # presentation unit without inventing a device/protocol unit.
        self._presentation_temperature_unit = (
            coordinator.hass.config.units.temperature_unit
        )

    @property
    def current_temperature(self) -> float | None:
        """Return the room temperature the thermostat uses."""
        return self.coordinator.current_temperature

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Report what the thermostat in Home Assistant is doing."""
        thermostat = self._device.thermostat
        deadline = thermostat.auto_off_deadline
        return {
            ATTR_THERMOSTAT_ACTIVE: thermostat.active,
            ATTR_THERMOSTAT_STATUS: thermostat.status,
            ATTR_THERMOSTAT_FLAME: thermostat.flame if thermostat.active else None,
            ATTR_ROOM_TEMPERATURE_SOURCE: self.coordinator.room_temperature_status,
            ATTR_AUTO_OFF_AT: (
                None
                if deadline is None
                else dt_util.utc_from_timestamp(round(deadline)).isoformat()
            ),
        }

    async def async_added_to_hass(self) -> None:
        """Resume a thermostat that was running before a restart."""
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is None or not last.attributes.get(ATTR_THERMOSTAT_ACTIVE):
            return
        mode = THERMOSTAT_PRESETS.get(last.attributes.get("preset_mode"))
        if mode is None:
            return
        remaining = None
        auto_off_at = last.attributes.get(ATTR_AUTO_OFF_AT)
        if isinstance(auto_off_at, str):
            deadline = dt_util.parse_datetime(auto_off_at)
            if isinstance(deadline, datetime):
                remaining = max(0.0, (deadline - dt_util.utcnow()).total_seconds())
        flame = last.attributes.get(ATTR_THERMOSTAT_FLAME)
        self.coordinator.async_restore_thermostat(
            mode, remaining, flame if isinstance(flame, int) else None
        )

    @property
    def hvac_action(self) -> HVACAction | None:
        """Return the current fireplace mode."""
        return self._device.hvac_action

    @property
    def hvac_mode(self) -> HVACMode | None:
        """Return the current fireplace mode."""
        return self._device.hvac_mode

    @property
    def max_temp(self) -> float:
        """Return the maximum temperature."""
        if self.temperature_unit == UnitOfTemperature.FAHRENHEIT:
            return MAX_TEMPERATURE.to_fahrenheit()
        return MAX_TEMPERATURE.to_celcius()

    @property
    def min_temp(self) -> float:
        """Return the minimum temperature."""
        if self.temperature_unit == UnitOfTemperature.FAHRENHEIT:
            return MIN_TEMPERATURE.to_fahrenheit()
        return MIN_TEMPERATURE.to_celcius()

    @property
    def preset_mode(self) -> str | None:
        """Return the current fireplace mode."""
        return self._device.preset

    @property
    def target_temperature(self) -> float | None:
        """Return the current fireplace mode."""
        return self._device.target_temperature

    @property
    def temperature_unit(self) -> str:
        """Use the last ready device unit, initially HA's configured unit."""
        unit = self._device.temperature_unit
        if self._device.connected and unit in (
            UnitOfTemperature.CELSIUS,
            UnitOfTemperature.FAHRENHEIT,
        ):
            self._presentation_temperature_unit = unit
        return self._presentation_temperature_unit

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set new target temperature."""
        temperature = kwargs.get("temperature", None)
        if temperature is None or not self.available:
            return
        # Presentation fallbacks must never select protocol command encoding.
        unit = self._device.temperature_unit
        if unit == UnitOfTemperature.CELSIUS:
            self._device.set_target_temperature(Temperature.celcius(temperature))
        if unit == UnitOfTemperature.FAHRENHEIT:
            self._device.set_target_temperature(Temperature.fahrenheit(temperature))

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set new target hvac mode."""
        if hvac_mode == HVACMode.OFF:
            self._device.set_preset(Preset.OFF)
        if hvac_mode == HVACMode.HEAT:
            self._device.heat()

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Set new preset mode."""
        if preset_mode == "Off":
            self._device.set_preset(Preset.OFF)
        if preset_mode == "Manual":
            self._device.set_preset(Preset.MANUAL)
        if preset_mode == "Thermostat":
            self._device.set_preset(Preset.THERMOSTAT)
        if preset_mode == "Smart":
            self._device.set_preset(Preset.SMART)
