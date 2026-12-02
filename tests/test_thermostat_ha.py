"""Home Assistant side of the thermostat: sensor, timer, shutdown, restore."""
import asyncio
from datetime import timedelta
import logging
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.climate import HVACAction
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import (
    device_registry,
    entity,
    entity_registry,
    restore_state,
)
from homeassistant.helpers.entity_component import EntityComponent
from homeassistant.util import dt as dt_util
import pytest

from custom_components.proflame_connect_wifi import coordinator as coordinator_module
from custom_components.proflame_connect_wifi.client import ProflameClient
from custom_components.proflame_connect_wifi.climate import ProflameClimate
from custom_components.proflame_connect_wifi.const import (
    ApiAttrs,
    OperatingMode,
    Preset,
)
from custom_components.proflame_connect_wifi.coordinator import (
    ProflameDataCoordinator,
)

pytestmark = pytest.mark.asyncio

SENSOR = "sensor.living_room_temperature"
FLAME = ApiAttrs.FLAME_HEIGHT
AUX = ApiAttrs.AUXILIARY


async def make_hass(tmp_path) -> HomeAssistant:
    """Return a minimal running Home Assistant."""
    hass = HomeAssistant(str(tmp_path))
    entity.async_setup(hass)
    await device_registry.async_load(hass)
    await entity_registry.async_load(hass)
    await restore_state.async_load(hass)
    return hass


def make_client(mode=OperatingMode.OFF, flame=2) -> ProflameClient:
    """Return a connected fireplace with a mocked command queue."""
    client = ProflameClient("device_id", "127.0.0.1")
    client._queue = MagicMock()
    client._connected = True
    client._state = {
        ApiAttrs.OPERATING_MODE: mode,
        ApiAttrs.FLAME_HEIGHT: flame,
        ApiAttrs.FAN_SPEED: 6,
        ApiAttrs.LIGHT_BRIGHTNESS: 0,
        ApiAttrs.PILOT_MODE: 0,
        ApiAttrs.TEMPERATURE_UNIT: 1,
        ApiAttrs.CURRENT_TEMPERATURE: 640,
        ApiAttrs.TARGET_TEMPERATURE: 700,
        ApiAttrs.AUXILIARY: 0,
    }
    client._stored_flame = 2
    return client


def sent(client):
    """Commands queued so far."""
    return [c.args[0] for c in client._queue.put_nowait.call_args_list]


async def settle(hass):
    """Let scheduled callbacks run."""
    await asyncio.sleep(0)
    await hass.async_block_till_done()
    await asyncio.sleep(0)


async def test_sensor_source(tmp_path):
    """A chosen sensor feeds the thermostat in °F and rejects bad readings."""
    hass = await make_hass(tmp_path)
    client = make_client()
    coordinator = ProflameDataCoordinator(
        hass, client, "Fireplace", temperature_sensor=SENSOR
    )
    try:
        coordinator._update_room()
        assert client.thermostat.room_f is None
        assert (
            coordinator.room_temperature_status == f"Unavailable ({SENSOR} not found)"
        )

        hass.states.async_set(SENSOR, "64.9", {"unit_of_measurement": "°F"})
        coordinator._update_room()
        assert client.thermostat.room_f == pytest.approx(64.9)
        assert coordinator.room_temperature_status == SENSOR
        assert coordinator.current_temperature == 64.9

        hass.states.async_set(SENSOR, "20", {"unit_of_measurement": "°C"})
        coordinator._update_room()
        assert client.thermostat.room_f == pytest.approx(68.0)

        for state, attrs, reason in (
            ("unavailable", {"unit_of_measurement": "°F"}, "is unavailable"),
            ("unknown", {"unit_of_measurement": "°F"}, "is unknown"),
            ("warm", {"unit_of_measurement": "°F"}, "not a number"),
            ("64", {}, "no °F/°C unit"),
            ("0", {"unit_of_measurement": "°F"}, "implausible"),
        ):
            hass.states.async_set(SENSOR, state, attrs)
            coordinator._update_room()
            assert client.thermostat.room_f is None
            assert reason in coordinator.room_temperature_status
            assert coordinator.current_temperature is None

        hass.states.async_set(SENSOR, "65", {"unit_of_measurement": "°F"})
        later = dt_util.utcnow() + timedelta(hours=2)
        with patch.object(coordinator_module.dt_util, "utcnow", return_value=later):
            coordinator._update_room()
        assert client.thermostat.room_f is None
        assert "silent for over 60 min" in coordinator.room_temperature_status
    finally:
        await hass.async_stop()


async def test_fireplace_source(tmp_path):
    """Without a sensor the fireplace's own reading is used."""
    hass = await make_hass(tmp_path)
    client = make_client()
    coordinator = ProflameDataCoordinator(hass, client, "Fireplace")
    try:
        assert client.thermostat.room_f == 64.0
        assert coordinator.room_temperature_status == "Fireplace"
        assert coordinator.current_temperature == 64.0
        client._state[ApiAttrs.CURRENT_TEMPERATURE] = 0
        coordinator.handle_state_change(ApiAttrs.CURRENT_TEMPERATURE, 0)
        assert client.thermostat.room_f is None
        assert coordinator.room_temperature_status.startswith("Unavailable")
    finally:
        await hass.async_stop()


async def test_sensor_change_lights_fire(tmp_path):
    """A colder reading is acted on without waiting for the timer."""
    hass = await make_hass(tmp_path)
    hass.states.async_set(SENSOR, "72", {"unit_of_measurement": "°F"})
    client = make_client(mode=OperatingMode.MANUAL, flame=0)
    coordinator = ProflameDataCoordinator(
        hass, client, "Fireplace", temperature_sensor=SENSOR
    )
    stop = coordinator.async_start()
    try:
        client.set_preset(Preset.SMART)
        assert sent(client) == [{AUX: 1}]
        client._queue.put_nowait.reset_mock()
        hass.states.async_set(SENSOR, "65", {"unit_of_measurement": "°F"})
        await settle(hass)
        assert sent(client) == [{FLAME: 6}]
    finally:
        stop()
        await hass.async_stop()


async def test_home_assistant_stop_puts_flame_out(tmp_path):
    """The thermostat's flame goes out while Home Assistant is down."""
    hass = await make_hass(tmp_path)
    client = make_client(mode=OperatingMode.MANUAL, flame=0)
    client.async_flush = AsyncMock()
    coordinator = ProflameDataCoordinator(hass, client, "Fireplace")
    try:
        client.set_preset(Preset.SMART)
        client._state[FLAME] = 6
        client._queue.put_nowait.reset_mock()
        await coordinator._async_handle_ha_stop(None)
        assert sent(client) == [{FLAME: 0}]
        client.async_flush.assert_awaited_once_with(5)
        # Nothing relights it during shutdown.
        coordinator._run_evaluate()
        assert sent(client) == [{FLAME: 0}]
    finally:
        await hass.async_stop()


async def test_home_assistant_stop_without_thermostat(tmp_path):
    """Manual burning is left alone at shutdown."""
    hass = await make_hass(tmp_path)
    client = make_client(mode=OperatingMode.MANUAL, flame=3)
    client.async_flush = AsyncMock()
    coordinator = ProflameDataCoordinator(hass, client, "Fireplace")
    try:
        await coordinator._async_handle_ha_stop(None)
        assert sent(client) == []
        client.async_flush.assert_not_awaited()
    finally:
        await hass.async_stop()


async def add_climate(hass, coordinator, last_state):
    """Add the climate entity with a given restored state."""
    component = EntityComponent(logging.getLogger(__name__), "climate", hass)
    climate = ProflameClimate(coordinator)
    climate.entity_id = "climate.fireplace_mode"
    with patch.object(
        ProflameClimate, "async_get_last_state", AsyncMock(return_value=last_state)
    ):
        await component.async_add_entities([climate])
    return component, climate


def last(preset="Smart", active=True, auto_off_at=None):
    """Return a stored climate state."""
    return State(
        "climate.fireplace_mode",
        "heat",
        {
            "preset_mode": preset,
            "thermostat_active": active,
            "auto_off_at": auto_off_at,
        },
    )


async def test_restore_resumes_in_manual(tmp_path):
    """A thermostat running before a restart resumes, light untouched."""
    hass = await make_hass(tmp_path)
    client = make_client(mode=OperatingMode.MANUAL, flame=0)
    coordinator = ProflameDataCoordinator(hass, client, "Fireplace")
    deadline = (dt_util.utcnow() + timedelta(hours=1)).isoformat()
    try:
        component, climate = await add_climate(
            hass, coordinator, last(auto_off_at=deadline)
        )
        assert client.thermostat.mode == OperatingMode.SMART
        assert sent(client) == [{FLAME: 6}]
        remaining = client.thermostat.auto_off_deadline - dt_util.utcnow().timestamp()
        assert remaining == pytest.approx(3600, abs=5)
        climate.async_write_ha_state()
        state = hass.states.get("climate.fireplace_mode")
        assert state.attributes["preset_mode"] == "Smart"
        assert state.attributes["thermostat_active"] is True
        assert state.attributes["room_temperature_source"] == "Fireplace"
        assert state.attributes["thermostat_status"].startswith("Heating")
        assert state.attributes["auto_off_at"] is not None
        await component.async_remove_entity(climate.entity_id)
    finally:
        await hass.async_stop()


@pytest.mark.parametrize(
    ("mode", "stored"),
    [
        (OperatingMode.OFF, last()),
        (OperatingMode.SMART, last()),
        (OperatingMode.MANUAL, last(active=False)),
        (OperatingMode.MANUAL, last(preset="Manual")),
        (OperatingMode.MANUAL, None),
    ],
)
async def test_restore_skipped(tmp_path, mode, stored):
    """No resume when the fireplace changed or no thermostat was running."""
    hass = await make_hass(tmp_path)
    client = make_client(mode=mode, flame=0)
    coordinator = ProflameDataCoordinator(hass, client, "Fireplace")
    try:
        component, climate = await add_climate(hass, coordinator, stored)
        assert not client.thermostat.active
        assert sent(client) == []
        await component.async_remove_entity(climate.entity_id)
    finally:
        await hass.async_stop()


async def test_restore_waits_for_connection(tmp_path):
    """Restore applies once the fireplace has reported its state."""
    hass = await make_hass(tmp_path)
    client = make_client(mode=OperatingMode.MANUAL, flame=0)
    client._connected = False
    coordinator = ProflameDataCoordinator(hass, client, "Fireplace")
    try:
        component, climate = await add_climate(hass, coordinator, last("Thermostat"))
        assert not client.thermostat.active
        client._connected = True
        coordinator.handle_connection_change(True)
        assert client.thermostat.mode == OperatingMode.THERMOSTAT
        assert climate.hvac_action == HVACAction.IDLE
        await component.async_remove_entity(climate.entity_id)
    finally:
        await hass.async_stop()


async def test_stop_puts_out_pending_ignition(tmp_path):
    """An ignition queued but not yet reported is still put out at shutdown."""
    hass = await make_hass(tmp_path)
    client = make_client(mode=OperatingMode.MANUAL, flame=0)
    client.async_flush = AsyncMock()
    coordinator = ProflameDataCoordinator(hass, client, "Fireplace")
    try:
        client.set_preset(Preset.SMART)
        assert sent(client)[-1] == {FLAME: 6}
        assert not client.thermostat.burning
        await coordinator._async_handle_ha_stop(None)
        assert sent(client)[-1] == {FLAME: 0}
        client.async_flush.assert_awaited_once_with(5)
    finally:
        await hass.async_stop()


async def test_unload_puts_flame_out_before_closing(tmp_path):
    """Unloading (disable, delete, reload) puts the thermostat's flame out."""
    from custom_components.proflame_connect_wifi import async_unload_entry
    from custom_components.proflame_connect_wifi.const import (
        DOMAIN,
        PROFLAME_CLIENT,
        PROFLAME_COORDINATOR,
    )

    order = []
    client = MagicMock()
    client.close = AsyncMock(side_effect=lambda: order.append("close"))
    coordinator = MagicMock()
    coordinator.async_put_flame_out = AsyncMock(
        side_effect=lambda reason: order.append("flame out")
    )
    hass = MagicMock()
    hass.data = {
        DOMAIN: {"entry": {PROFLAME_CLIENT: client, PROFLAME_COORDINATOR: coordinator}}
    }
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    entry = MagicMock()
    entry.entry_id = "entry"
    entry.disabled_by = None
    assert await async_unload_entry(hass, entry)
    assert order == ["flame out", "close"]
    coordinator.thermostat.stop.assert_not_called()

    # Disabled: the thermostat also stops, so enabling again won't relight.
    hass.data[DOMAIN]["entry"] = {
        PROFLAME_CLIENT: client,
        PROFLAME_COORDINATOR: coordinator,
    }
    entry.disabled_by = "user"
    assert await async_unload_entry(hass, entry)
    coordinator.thermostat.stop.assert_called_once()


async def test_restore_saved_flame(tmp_path):
    """The Thermostat flame is saved in the state and used on resume."""
    hass = await make_hass(tmp_path)
    client = make_client(mode=OperatingMode.MANUAL, flame=0)
    client._stored_flame = 6
    coordinator = ProflameDataCoordinator(hass, client, "Fireplace")
    stored = State(
        "climate.fireplace_mode",
        "heat",
        {"preset_mode": "Thermostat", "thermostat_active": True, "thermostat_flame": 3},
    )
    try:
        component, climate = await add_climate(hass, coordinator, stored)
        assert sent(client) == [{FLAME: 3}]
        climate.async_write_ha_state()
        assert hass.states.get(climate.entity_id).attributes["thermostat_flame"] == 3
        await component.async_remove_entity(climate.entity_id)
    finally:
        await hass.async_stop()
