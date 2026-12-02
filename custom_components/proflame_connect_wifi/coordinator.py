"""Data coordinators for proflame integration."""
from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
import logging
import re

from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    EVENT_HOMEASSISTANT_STOP,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .client import ProflameClient
from .const import (
    DEFAULT_AUTO_OFF_HOURS,
    DOMAIN,
    THERMOSTAT_INTERVAL,
    THERMOSTAT_SENSOR_MAX_AGE,
    ApiAttrs,
    OperatingMode,
)
from .thermostat import to_fahrenheit, valid_room_f
from .util import Temperature

_LOGGER = logging.getLogger(__name__)

ROOM_SOURCE_FIREPLACE = "Fireplace"


class ProflameDataCoordinator(DataUpdateCoordinator):
    """Base class for device coordinators."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: ProflameClient,
        name: str,
        temperature_sensor: str | None = None,
        auto_off_hours: float | None = DEFAULT_AUTO_OFF_HOURS,
    ) -> None:
        """Initialize the Proflam coordinator class."""
        super().__init__(
            hass=hass,
            name="devices",
            logger=_LOGGER,
        )
        self.client = client
        self.thermostat = client.thermostat
        self.temperature_sensor = temperature_sensor or None
        self.thermostat.auto_off = auto_off_hours * 3600 if auto_off_hours else None
        self.room_temperature_status = "Unavailable"
        self._pending_restore: (
            tuple[OperatingMode, float | None, int | None] | None
        ) = None
        self._evaluate_scheduled = False
        self._stopping = False
        self.async_set_updated_data(self.client.full_state)
        self.client.register_callback(self.handle_state_change)
        self.client.register_connection_callback(self.handle_connection_change)
        self.thermostat.add_listener(self.async_update_listeners)
        self.device_name = name
        self.unique_id = re.sub("[^A-Za-z0-9]+", "", client.device_id)
        self.device_info = DeviceInfo(
            identifiers={(DOMAIN, self.client.device_id)},
            manufacturer="Sit Group",
            model="Generic",
            name=self.device_name,
        )
        self._update_room()

    def handle_state_change(self, key: str, value: int) -> None:
        """Pass new data to the underlying coordinator."""
        if not self.temperature_sensor and key in (
            ApiAttrs.CURRENT_TEMPERATURE,
            ApiAttrs.TEMPERATURE_UNIT,
        ):
            self._update_room()
        self.async_set_updated_data(self.client.full_state)
        self._schedule_evaluate()

    def handle_connection_change(self, connected: bool) -> None:
        """Refresh entities so their availability follows the connection."""
        self.async_update_listeners()
        if connected:
            self._apply_restore()
            self._schedule_evaluate()

    # ---- Thermostat runtime ----

    @callback
    def async_start(self) -> Callable[[], None]:
        """Run the thermostat's timer, sensor tracking and shutdown hook."""
        unsubs = [
            async_track_time_interval(
                self.hass, self._async_tick, timedelta(seconds=THERMOSTAT_INTERVAL)
            ),
            self.hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STOP, self._async_handle_ha_stop
            ),
        ]
        if self.temperature_sensor:
            unsubs.append(
                async_track_state_change_event(
                    self.hass, [self.temperature_sensor], self._async_sensor_changed
                )
            )
        self._update_room()

        @callback
        def stop() -> None:
            self._stopping = True
            while unsubs:
                unsubs.pop()()

        return stop

    @callback
    def _async_tick(self, _now) -> None:
        """Re-read the room temperature and decide, every interval."""
        self._update_room()
        self._run_evaluate()

    @callback
    def _async_sensor_changed(self, _event: Event) -> None:
        """React to a new room temperature."""
        self._update_room()
        self.async_update_listeners()
        self._schedule_evaluate()

    async def _async_handle_ha_stop(self, _event: Event) -> None:
        """Put the flame out while Home Assistant is down.

        Nothing runs the thermostat until Home Assistant is back; it then
        resumes and relights the fire if the room still needs heat.
        """
        await self.async_put_flame_out("Home Assistant is stopping")

    async def async_put_flame_out(self, reason: str) -> None:
        """Stop deciding and put the thermostat's flame out, if it runs.

        Sent whenever the thermostat is active, even if no flame is reported
        yet: an ignition may still be queued or on its way.
        """
        self._stopping = True
        if not self.thermostat.active:
            return
        _LOGGER.info(
            "%s: %s, putting the thermostat's flame out", self.device_name, reason
        )
        self.client.set_state(ApiAttrs.FLAME_HEIGHT, 0)
        await self.client.async_flush(5)

    def _schedule_evaluate(self) -> None:
        """Decide once after the current batch of changes."""
        if self._evaluate_scheduled or not self.thermostat.active:
            return
        self._evaluate_scheduled = True
        self.hass.loop.call_soon(self._run_evaluate)

    @callback
    def _run_evaluate(self) -> None:
        self._evaluate_scheduled = False
        if self._stopping:
            return
        self.thermostat.evaluate()

    # ---- Room temperature ----

    @property
    def current_temperature(self) -> float | None:
        """Return the room temperature the thermostat uses, in the device unit."""
        if not self.temperature_sensor:
            return self.client.current_temperature
        room_f = self.thermostat.room_f
        if room_f is None:
            return None
        if self.client.temperature_unit == UnitOfTemperature.CELSIUS:
            return round(Temperature.fahrenheit(room_f).to_celcius(), 1)
        return round(room_f, 1)

    def _update_room(self) -> None:
        """Feed the thermostat the room temperature in °F (None if unusable)."""
        if self.temperature_sensor:
            room_f, status = self._sensor_room_f(self.temperature_sensor)
        else:
            raw = self.client.get_state(ApiAttrs.CURRENT_TEMPERATURE)
            unit = self.client.get_state(ApiAttrs.TEMPERATURE_UNIT)
            room_f = None
            if isinstance(raw, int) and not isinstance(raw, bool):
                room_f = valid_room_f(to_fahrenheit(raw / 10, unit))
            status = (
                ROOM_SOURCE_FIREPLACE
                if room_f is not None
                else "Unavailable (fireplace reading missing or implausible)"
            )
        self.thermostat.room_f = room_f
        self.room_temperature_status = status

    def _sensor_room_f(self, entity_id: str) -> tuple[float | None, str]:
        """Read a temperature sensor as °F, rejecting unusable readings."""
        state = self.hass.states.get(entity_id)
        if state is None:
            return None, f"Unavailable ({entity_id} not found)"
        if state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return None, f"Unavailable ({entity_id} is {state.state})"
        try:
            value = float(state.state)
        except ValueError:
            return None, f"Unavailable ({entity_id} is not a number)"
        unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
        if unit == UnitOfTemperature.FAHRENHEIT:
            room_f = value
        elif unit == UnitOfTemperature.CELSIUS:
            room_f = Temperature.celcius(value).to_fahrenheit()
        else:
            return None, f"Unavailable ({entity_id} has no °F/°C unit)"
        reported = getattr(state, "last_reported", None) or state.last_updated
        age = (dt_util.utcnow() - reported).total_seconds()
        if age > THERMOSTAT_SENSOR_MAX_AGE:
            minutes = THERMOSTAT_SENSOR_MAX_AGE // 60
            return None, f"Unavailable ({entity_id} silent for over {minutes} min)"
        if valid_room_f(room_f) is None:
            return None, f"Unavailable ({entity_id} reading is implausible)"
        return room_f, entity_id

    # ---- Restore after a restart ----

    @callback
    def async_restore_thermostat(
        self,
        mode: OperatingMode,
        auto_off_remaining: float | None,
        flame: int | None = None,
    ) -> None:
        """Resume a thermostat that ran before Home Assistant restarted."""
        self._pending_restore = (mode, auto_off_remaining, flame)
        if self.client.connected:
            self._apply_restore()

    def _apply_restore(self) -> None:
        pending, self._pending_restore = self._pending_restore, None
        if pending is None or self.thermostat.active:
            return
        if self.client.operating_mode != OperatingMode.MANUAL:
            # Turned off or changed while Home Assistant was down.
            _LOGGER.info(
                "%s: not resuming the thermostat, the fireplace mode changed",
                self.device_name,
            )
            return
        mode, auto_off_remaining, flame = pending
        self._update_room()
        self.thermostat.start(
            mode, resume=True, auto_off_remaining=auto_off_remaining, flame=flame
        )
