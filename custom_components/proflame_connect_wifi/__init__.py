"""The Proflame integration."""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry, ConfigType
from homeassistant.const import CONF_HOST, CONF_PORT, Platform
from homeassistant.core import HomeAssistant

from .client import ProflameClient
from .const import (
    CONF_AUTO_OFF_HOURS,
    CONF_TEMPERATURE_SENSOR,
    DEFAULT_AUTO_OFF_HOURS,
    DOMAIN,
    PROFLAME_CLIENT,
    PROFLAME_COORDINATOR,
)
from .coordinator import ProflameDataCoordinator

PLATFORMS: list[Platform] = [
    Platform.CLIMATE,
    Platform.FAN,
    Platform.LIGHT,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SWITCH,
]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up Proflame fireplaces."""
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Proflame from a config entry."""

    client = ProflameClient(
        device_id=entry.unique_id,
        host=entry.data[CONF_HOST],
        port=entry.data[CONF_PORT],
    )
    await client.open()

    coordinator = ProflameDataCoordinator(
        hass,
        client,
        entry.title,
        temperature_sensor=entry.options.get(CONF_TEMPERATURE_SENSOR),
        auto_off_hours=entry.options.get(CONF_AUTO_OFF_HOURS, DEFAULT_AUTO_OFF_HOURS),
    )

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        PROFLAME_CLIENT: client,
        PROFLAME_COORDINATOR: coordinator,
    }

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(coordinator.async_start())
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    return True


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Apply new thermostat options by reloading the entry."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    data = hass.data[DOMAIN][entry.entry_id]
    client: ProflameClient = data[PROFLAME_CLIENT]
    coordinator: ProflameDataCoordinator = data[PROFLAME_COORDINATOR]
    # Nothing would run the thermostat any more: put its flame out. After a
    # reload (such as an options change) it resumes and relights if needed.
    await coordinator.async_put_flame_out("Unloading the integration")
    if entry.disabled_by is not None:
        # Disabled: don't resume (and relight) when it is enabled again.
        coordinator.thermostat.stop("Stopped: the integration was disabled")
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        hass.data[DOMAIN].pop(entry.entry_id)
    await client.close()

    return unload_ok
