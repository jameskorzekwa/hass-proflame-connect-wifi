"""Tests for Thermostat and Smart run in Home Assistant."""
from unittest.mock import MagicMock

from homeassistant.components.climate import HVACAction
import pytest

from custom_components.proflame_connect_wifi.client import ProflameClient
from custom_components.proflame_connect_wifi.const import (
    THERMOSTAT_COMMAND_SETTLE,
    THERMOSTAT_MIN_CYCLE,
    THERMOSTAT_SMART_STEP,
    ApiAttrs,
    OperatingMode,
    Preset,
)
from custom_components.proflame_connect_wifi.thermostat import (
    smart_flame,
    to_fahrenheit,
    valid_room_f,
)

MODE = ApiAttrs.OPERATING_MODE
FLAME = ApiAttrs.FLAME_HEIGHT
AUX = ApiAttrs.AUXILIARY
REMOTE_MODES = (OperatingMode.THERMOSTAT, OperatingMode.SMART)


class Clock:
    """Controllable monotonic and wall clock."""

    def __init__(self) -> None:
        """Start at an arbitrary time."""
        self.now = 1000.0

    def __call__(self) -> float:
        """Return the current time."""
        return self.now

    def advance(self, seconds: float) -> None:
        """Move time forward."""
        self.now += seconds


@pytest.fixture
def clock():
    """Fake clock shared by the thermostat's monotonic and wall clocks."""
    return Clock()


@pytest.fixture
def client(clock):
    """Return a connected fireplace that is off, 70 °F target, °F unit."""
    client = ProflameClient("device_id", "127.0.0.1")
    client._queue = MagicMock()
    client._connected = True
    client._state = {
        ApiAttrs.OPERATING_MODE: OperatingMode.OFF,
        ApiAttrs.FLAME_HEIGHT: 2,
        ApiAttrs.FAN_SPEED: 6,
        ApiAttrs.LIGHT_BRIGHTNESS: 0,
        ApiAttrs.PILOT_MODE: 0,
        ApiAttrs.TEMPERATURE_UNIT: 1,
        ApiAttrs.CURRENT_TEMPERATURE: 640,
        ApiAttrs.TARGET_TEMPERATURE: 700,
        ApiAttrs.AUXILIARY: 0,
    }
    client._stored_flame = 2
    client.thermostat._clock = clock
    client.thermostat._wall_clock = clock
    client.thermostat.room_f = 64.0
    return client


def sent(client):
    """Return the commands queued so far."""
    return [c.args[0] for c in client._queue.put_nowait.call_args_list]


def clear(client):
    """Forget the commands queued so far."""
    client._queue.put_nowait.reset_mock()


def report(client, **fields):
    """Simulate the fireplace reporting changed fields."""
    message = {ApiAttrs(key): value for key, value in fields.items()}
    client._state.update(message)
    client._publish_state(message)


def echo(client):
    """Simulate the fireplace applying every queued command."""
    message = {}
    for command in sent(client):
        message.update(command)
    client._state.update(message)
    client._publish_state(message)
    clear(client)


def never_remote_modes(client):
    """Assert the IFC's own thermostat modes were never sent."""
    for command in sent(client):
        assert command.get(MODE) not in REMOTE_MODES


# ---- helpers ----


def test_conversions_and_smart_flame():
    """Units convert to °F, implausible rooms are rejected, Smart scales."""
    assert to_fahrenheit(70.0, 1) == 70.0
    assert to_fahrenheit(20.0, 0) == pytest.approx(68.0)
    assert to_fahrenheit(20.0, None) is None
    assert valid_room_f(None) is None
    assert valid_room_f(0.0) is None
    assert valid_room_f(float("nan")) is None
    assert valid_room_f(120.0) is None
    assert valid_room_f(64.0) == 64.0
    assert smart_flame(64.0, 70.0) == 6
    assert smart_flame(68.0, 70.0) == 3
    assert smart_flame(69.6, 70.0) == 1
    assert smart_flame(72.0, 70.0) == 1


# ---- starting ----


def test_smart_from_off_lights_in_manual(client):
    """Smart from off lights the burner in Manual, never IFC mode 3."""
    client.set_preset(Preset.SMART)
    commands = sent(client)
    never_remote_modes(client)
    assert commands == [{AUX: 1}, {FLAME: 6}, {MODE: OperatingMode.MANUAL}]
    assert client.preset == Preset.SMART
    assert client.hvac_action == HVACAction.IDLE
    echo(client)
    assert client.thermostat.burning
    assert client.preset == Preset.SMART
    assert client.hvac_action == HVACAction.HEATING
    assert client.thermostat.status == "Heating: room 64.0 °F, target 70.0 °F"


def test_thermostat_uses_last_manual_flame(client):
    """Thermostat heats at the flame last used in Manual."""
    client.set_preset(Preset.THERMOSTAT)
    assert {FLAME: 2} in sent(client)
    never_remote_modes(client)


def test_start_when_warm_idles_with_fan_and_light(client):
    """Above target: Manual with flame 0, so the fan and light keep running."""
    client.thermostat.room_f = 72.0
    client.set_preset(Preset.SMART)
    assert sent(client) == [{AUX: 1}, {FLAME: 0}, {MODE: OperatingMode.MANUAL}]
    echo(client)
    assert client.preset == Preset.SMART
    assert client.hvac_action == HVACAction.IDLE
    assert client.thermostat.status.startswith("Idle: room 72.0 °F")


def test_takes_over_from_stuck_remote_mode(client):
    """A fireplace left in IFC Smart (no flame) is moved to Manual."""
    report(client, main_mode=OperatingMode.SMART)
    clear(client)
    client.set_preset(Preset.SMART)
    assert sent(client) == [{FLAME: 6}, {MODE: OperatingMode.MANUAL}]


@pytest.mark.parametrize("stored", [OperatingMode.THERMOSTAT, OperatingMode.SMART])
def test_turn_on_and_heat_resume_thermostat(client, stored):
    """Power on / HVAC heat return to Thermostat or Smart in Home Assistant."""
    client._stored_mode = stored
    client.turn_on()
    never_remote_modes(client)
    assert client.thermostat.mode == stored
    client.turn_off()
    clear(client)
    report(client, main_mode=OperatingMode.OFF)
    client._stored_mode = stored
    client.heat()
    never_remote_modes(client)
    assert client.thermostat.mode == stored


def test_flame_on_off_fireplace_never_selects_remote_mode(client):
    """A flame set while off lights in Manual even after the remote's mode."""
    client._stored_mode_adjustable = OperatingMode.THERMOSTAT
    client.set_flame_height(3)
    never_remote_modes(client)
    assert {MODE: OperatingMode.MANUAL} in sent(client)
    assert not client.thermostat.active


# ---- regulation ----


def heating(client, clock, preset=Preset.THERMOSTAT):
    """Start the thermostat cold and confirm the flame."""
    client.set_preset(preset)
    echo(client)
    clock.advance(1)
    client.thermostat.evaluate()
    assert client.thermostat.burning


def test_hysteresis_and_minimum_cycle(client, clock):
    """Stop at target + 0.5 only after the minimum cycle; restart below - 0.5."""
    heating(client, clock)
    client.thermostat.room_f = 70.4
    client.thermostat.evaluate()
    assert sent(client) == []
    client.thermostat.room_f = 70.5
    client.thermostat.evaluate()
    assert sent(client) == []
    assert client.thermostat.status.endswith("(minimum cycle wait)")
    clock.advance(THERMOSTAT_MIN_CYCLE)
    client.thermostat.evaluate()
    assert sent(client) == [{FLAME: 0}]
    echo(client)
    assert client.hvac_action == HVACAction.IDLE
    assert client.preset == Preset.THERMOSTAT
    client.thermostat.room_f = 69.6
    clock.advance(THERMOSTAT_MIN_CYCLE)
    client.thermostat.evaluate()
    assert sent(client) == []
    client.thermostat.room_f = 69.5
    client.thermostat.evaluate()
    assert sent(client) == [{FLAME: 2}]


def test_target_change_acts_at_once(client, clock):
    """Changing the target bypasses the minimum cycle."""
    heating(client, clock)
    client.thermostat.room_f = 71.0
    clock.advance(THERMOSTAT_MIN_CYCLE)
    client.thermostat.evaluate()
    echo(client)
    assert not client.thermostat.burning
    clock.advance(10)
    client.set_target_temperature(
        __import__(
            "custom_components.proflame_connect_wifi.util", fromlist=["Temperature"]
        ).Temperature.fahrenheit(75)
    )
    echo(client)
    client.thermostat.evaluate()
    assert sent(client) == [{FLAME: 2}]


def test_smart_steps_down_every_five_minutes(client, clock):
    """Smart lowers the flame as the room warms, at most every 5 minutes."""
    heating(client, clock, Preset.SMART)
    assert client.get_state(FLAME) == 6
    client.thermostat.room_f = 68.0
    client.thermostat.evaluate()
    assert sent(client) == []
    clock.advance(THERMOSTAT_SMART_STEP)
    client.thermostat.evaluate()
    assert sent(client) == [{FLAME: 3}]
    echo(client)
    # Smart's own flames don't become the Manual flame.
    assert client.stored_flame == 2


def test_switching_smart_to_thermostat_applies_flame(client, clock):
    """A user mode change applies the new mode's flame at once."""
    heating(client, clock, Preset.SMART)
    client.set_preset(Preset.THERMOSTAT)
    assert sent(client) == [{FLAME: 2}]


def test_lost_room_temperature_puts_flame_out_at_once(client, clock):
    """No room temperature: flame off immediately, despite the minimum cycle."""
    heating(client, clock)
    client.thermostat.room_f = None
    client.thermostat.evaluate()
    assert sent(client) == [{FLAME: 0}]
    assert client.thermostat.status == "Off: room temperature unavailable"


def test_implausible_room_temperature_is_unavailable(client, clock):
    """A zero reading never lights the burner."""
    client.thermostat.room_f = 0.0
    client.set_preset(Preset.THERMOSTAT)
    assert {FLAME: 0} in sent(client)
    assert all(c.get(FLAME, 0) == 0 for c in sent(client))


def test_celsius_fireplace(client, clock):
    """Targets reported in Celsius are converted."""
    client._state[ApiAttrs.TEMPERATURE_UNIT] = 0
    client._state[ApiAttrs.TARGET_TEMPERATURE] = 210  # 21.0 °C = 69.8 °F
    client.thermostat.room_f = 69.4
    client.set_preset(Preset.THERMOSTAT)
    assert {FLAME: 0} in sent(client)
    echo(client)
    client.thermostat.room_f = 69.2
    client.set_preset(Preset.THERMOSTAT)
    assert {FLAME: 2} in sent(client)


# ---- stopping ----


def test_external_off_stops(client, clock):
    """Turned off by the remote or app: the thermostat stops."""
    heating(client, clock)
    clock.advance(THERMOSTAT_COMMAND_SETTLE)
    report(client, main_mode=OperatingMode.OFF)
    assert not client.thermostat.active
    assert client.thermostat.status == "Stopped: the fireplace was turned off"
    assert client.preset == Preset.OFF


def test_remote_thermostat_takes_over(client, clock):
    """The remote's own thermostat mode wins."""
    heating(client, clock)
    clock.advance(THERMOSTAT_COMMAND_SETTLE)
    report(client, main_mode=OperatingMode.SMART)
    assert not client.thermostat.active
    assert client.preset == Preset.SMART


def test_own_mode_change_in_flight_is_not_external(client):
    """The old mode reported right after starting doesn't stop it."""
    client.set_preset(Preset.SMART)
    report(client, main_mode=OperatingMode.OFF)
    assert client.thermostat.active


def test_ignition_not_confirmed_stops(client, clock):
    """A flame that never shows up is put out and the thermostat gives up."""
    client.set_preset(Preset.THERMOSTAT)
    clear(client)
    clock.advance(THERMOSTAT_COMMAND_SETTLE)
    client.thermostat.evaluate()
    assert not client.thermostat.active
    assert client.thermostat.status == "Stopped: the fireplace did not turn on"
    assert sent(client) == [{FLAME: 0}]


def test_flame_not_confirmed_in_manual_stops(client, clock):
    """Already in Manual: an ignition that isn't reported is put out."""
    report(client, main_mode=OperatingMode.MANUAL, flame_control=0)
    client.thermostat.room_f = 75.0
    client.set_preset(Preset.THERMOSTAT)
    echo(client)
    client.thermostat.room_f = 60.0
    clock.advance(THERMOSTAT_MIN_CYCLE)
    client.thermostat.evaluate()
    assert sent(client) == [{FLAME: 2}]
    clear(client)
    clock.advance(THERMOSTAT_COMMAND_SETTLE)
    client.thermostat.evaluate()
    assert not client.thermostat.active
    assert client.thermostat.status == "Stopped: the fireplace did not turn on"
    assert sent(client) == [{FLAME: 0}]


def test_unconfirmed_off_is_retried(client, clock):
    """Flame off that doesn't take effect is sent again."""
    heating(client, clock)
    client.thermostat.room_f = None
    client.thermostat.evaluate()
    clear(client)
    clock.advance(THERMOSTAT_COMMAND_SETTLE)
    client.thermostat.evaluate()
    assert sent(client) == [{FLAME: 0}]
    assert client.thermostat.active


def test_external_flame_change_stops(client, clock):
    """Flame put out elsewhere after we confirmed it: stop."""
    heating(client, clock)
    clock.advance(THERMOSTAT_COMMAND_SETTLE)
    report(client, flame_control=0)
    client.thermostat.evaluate()
    assert not client.thermostat.active
    assert "changed outside" in client.thermostat.status


def test_auto_off(client, clock):
    """No change for the auto-off time: the fireplace turns off."""
    client.thermostat.auto_off = 3600
    heating(client, clock)
    assert client.thermostat.auto_off_deadline == pytest.approx(clock.now - 1 + 3600)
    clock.advance(1800)
    client.set_target_temperature(
        __import__(
            "custom_components.proflame_connect_wifi.util", fromlist=["Temperature"]
        ).Temperature.fahrenheit(71)
    )
    echo(client)
    clock.advance(3599)
    client.thermostat.evaluate()
    assert client.thermostat.active
    clock.advance(1)
    client.thermostat.evaluate()
    off = [{FLAME: 0}, {MODE: OperatingMode.OFF}, {AUX: 0}]
    assert sent(client) == off
    assert client.thermostat.status == "Turning off"
    # Not reported yet (e.g. the command was lost): sent again.
    clear(client)
    client.thermostat.evaluate()
    assert sent(client) == []
    clock.advance(THERMOSTAT_COMMAND_SETTLE)
    client.thermostat.evaluate()
    assert sent(client) == off
    echo(client)
    assert not client.thermostat.active
    assert client.thermostat.status == "Turned off: no changes for 1 h"


def test_manual_preset_stops_and_lights_manual(client, clock):
    """Manual ends the thermostat and burns at the stored flame."""
    heating(client, clock)
    client.thermostat.room_f = 75.0
    clock.advance(THERMOSTAT_MIN_CYCLE)
    client.thermostat.evaluate()
    echo(client)
    client.set_preset(Preset.MANUAL)
    assert not client.thermostat.active
    assert {FLAME: 2} in sent(client)
    never_remote_modes(client)


def test_off_preset_stops(client, clock):
    """Off ends the thermostat and turns everything off."""
    heating(client, clock)
    client.set_preset(Preset.OFF)
    assert not client.thermostat.active
    assert sent(client) == [{MODE: OperatingMode.OFF}, {AUX: 0}]


def test_flame_change_during_thermostat(client, clock):
    """A flame set while Thermostat runs becomes its flame; 0 turns it off."""
    heating(client, clock)
    client.set_flame_height(4)
    assert sent(client) == [{FLAME: 4}]
    assert client.thermostat.flame == 4
    assert client.stored_flame == 4
    assert client.thermostat.active
    echo(client)
    client.set_flame_height(0)
    assert sent(client) == [{FLAME: 0}, {AUX: 0}]
    assert not client.thermostat.active


def test_disconnected_waits(client, clock):
    """Nothing is decided or sent while the fireplace is disconnected."""
    heating(client, clock)
    client._connected = False
    client.thermostat.handle_connection(False)
    client.thermostat.room_f = 80.0
    clock.advance(THERMOSTAT_MIN_CYCLE)
    client.thermostat.evaluate()
    assert sent(client) == []
    assert client.thermostat.status == "Waiting for the fireplace connection"
    client._connected = True
    client.thermostat.evaluate()
    assert sent(client) == [{FLAME: 0}]


def test_resume_leaves_light_alone(client, clock):
    """Resuming after a restart doesn't switch the light on."""
    report(client, main_mode=OperatingMode.MANUAL, flame_control=0)
    clear(client)
    client.thermostat.auto_off = 3600
    client.thermostat.start(OperatingMode.SMART, resume=True, auto_off_remaining=600)
    assert {AUX: 1} not in sent(client)
    assert sent(client) == [{FLAME: 6}]
    assert client.thermostat.auto_off_deadline == pytest.approx(clock.now + 600)


def test_start_rejects_other_modes(client):
    """Only Thermostat and Smart can be run here."""
    with pytest.raises(ValueError):
        client.thermostat.start(OperatingMode.MANUAL)


# ---- review regressions ----


def report_and_evaluate(client, **fields):
    """Report each field as its own message, deciding after each like HA does."""
    for key, value in fields.items():
        report(client, **{key: value})
        client.thermostat.evaluate()


def test_remote_off_while_flame_off_pending_is_not_overridden(client, clock):
    """Off from the remote before our flame-0 is reported wins: no relight."""
    heating(client, clock)
    client.thermostat.room_f = 71.0
    clock.advance(THERMOSTAT_MIN_CYCLE)
    client.thermostat.evaluate()
    assert sent(client) == [{FLAME: 0}]
    clear(client)
    report_and_evaluate(client, main_mode=OperatingMode.OFF)
    report_and_evaluate(client, flame_control=0)
    assert not client.thermostat.active
    assert client.thermostat.status == "Stopped: the fireplace was turned off"
    client.thermostat.room_f = 60.0
    clock.advance(THERMOSTAT_MIN_CYCLE * 2)
    client.thermostat.evaluate()
    assert sent(client) == []


def test_remote_off_right_after_start_is_not_overridden(client, clock):
    """Off reported after our switch to Manual: the thermostat stops."""
    client.set_preset(Preset.SMART)
    report_and_evaluate(client, flame_control=6, main_mode=OperatingMode.MANUAL)
    clear(client)
    clock.advance(2)
    report_and_evaluate(client, main_mode=OperatingMode.OFF)
    assert not client.thermostat.active
    assert sent(client) == []


def test_stale_mode_during_start_is_ignored(client, clock):
    """The old Off reported before our Manual arrives doesn't stop the start."""
    client.set_preset(Preset.SMART)
    clear(client)
    report_and_evaluate(client, main_mode=OperatingMode.OFF)
    assert client.thermostat.active
    assert sent(client) == []
    report_and_evaluate(client, flame_control=6, main_mode=OperatingMode.MANUAL)
    assert client.thermostat.burning
    assert client.thermostat.active


def test_flame_change_while_flame_off_pending_does_not_relight(client, clock):
    """Setting a flame while our flame-0 is in flight only stores it."""
    heating(client, clock)
    client.thermostat.room_f = 71.0
    clock.advance(THERMOSTAT_MIN_CYCLE)
    client.thermostat.evaluate()
    clear(client)
    client.set_flame_height(4)
    assert sent(client) == []
    assert client.thermostat.flame == 4


def test_target_change_stays_immediate_until_reported(client, clock):
    """Other messages before the new target arrives don't cancel 'at once'."""
    from custom_components.proflame_connect_wifi.util import Temperature

    heating(client, clock)
    client.thermostat.room_f = 70.0
    client.thermostat.evaluate()
    clear(client)
    client.set_target_temperature(Temperature.fahrenheit(65))
    assert sent(client) == [{ApiAttrs.TARGET_TEMPERATURE: 650}]
    clear(client)
    report_and_evaluate(client, fan_control=5)
    assert sent(client) == []
    report_and_evaluate(client, temperature_set=650)
    assert sent(client) == [{FLAME: 0}]


def test_reconnect_keeps_confirmed_state(client, clock):
    """A flame lit elsewhere while disconnected is an outside change."""
    client.thermostat.room_f = 75.0
    client.set_preset(Preset.THERMOSTAT)
    echo(client)
    clock.advance(1)
    client.thermostat.evaluate()
    client._connected = False
    client.thermostat.handle_connection(False)
    client._connected = True
    client._state[FLAME] = 3
    client.thermostat.handle_connection(True)
    clock.advance(THERMOSTAT_MIN_CYCLE)
    client.thermostat.evaluate()
    assert not client.thermostat.active
    assert "changed outside" in client.thermostat.status
    assert sent(client) == []


def test_restore_uses_saved_thermostat_flame(client, clock):
    """Resume heats at the saved Thermostat flame, not the default."""
    report(client, main_mode=OperatingMode.MANUAL, flame_control=0)
    client._stored_flame = 6
    clear(client)
    client.thermostat.start(OperatingMode.THERMOSTAT, resume=True, flame=3)
    assert sent(client) == [{FLAME: 3}]


def test_remote_modes_are_never_sent_even_directly(client):
    """The client refuses main_mode 2/3 as a last safety net."""
    client.set_state(MODE, OperatingMode.THERMOSTAT)
    client.set_state(MODE, OperatingMode.SMART)
    client.set_state(MODE, OperatingMode.MANUAL)
    assert sent(client) == [{MODE: OperatingMode.MANUAL}]


def test_warm_start_from_off_waits_for_manual(client, clock):
    """Reports before Manual arrives don't confirm a warm start (review B1)."""
    client.thermostat.room_f = 72.0
    client.set_preset(Preset.SMART)
    assert sent(client) == [{AUX: 1}, {FLAME: 0}, {MODE: OperatingMode.MANUAL}]
    clear(client)
    # The dongle reports aux and Manual, but not (yet) flame 0: flame 2 looks lit.
    report_and_evaluate(client, auxiliary_out=1, main_mode=OperatingMode.MANUAL)
    assert client.thermostat.active
    assert sent(client) == []
    clock.advance(THERMOSTAT_COMMAND_SETTLE)
    client.thermostat.evaluate()
    assert client.thermostat.active
    assert sent(client) == [{FLAME: 0}]
    echo(client)
    client.thermostat.evaluate()
    assert client.thermostat.active
    assert client.thermostat.status.startswith("Idle")


@pytest.mark.parametrize(
    "order",
    [
        ("auxiliary_out", "main_mode", "flame_control"),
        ("auxiliary_out", "flame_control", "main_mode"),
        ("main_mode", "flame_control", "auxiliary_out"),
        ("flame_control", "main_mode", "auxiliary_out"),
    ],
)
@pytest.mark.parametrize("room", [64.0, 72.0])
def test_start_from_off_in_any_echo_order(client, clock, order, room):
    """Every echo order of a start from Off ends active and as commanded."""
    client.thermostat.room_f = room
    client.set_preset(Preset.SMART)
    commanded = {}
    for command in sent(client):
        commanded.update(command)
    clear(client)
    for key in order:
        report_and_evaluate(client, **{key: commanded[ApiAttrs(key)]})
    clock.advance(THERMOSTAT_COMMAND_SETTLE)
    client.thermostat.evaluate()
    assert client.thermostat.active
    assert sent(client) == []
    assert client.thermostat.burning == (room < 70)


def test_target_change_during_start_doesnt_mask_remote_off(client, clock):
    """A target change before Manual arrives can't turn an Off back on."""
    from custom_components.proflame_connect_wifi.util import Temperature

    client.thermostat.room_f = 72.0
    client.set_preset(Preset.SMART)
    client.set_target_temperature(Temperature.fahrenheit(71))
    clear(client)
    report_and_evaluate(client, main_mode=OperatingMode.OFF)
    clock.advance(THERMOSTAT_COMMAND_SETTLE)
    client.thermostat.evaluate()
    assert not client.thermostat.active
    assert all(c.get(MODE) != OperatingMode.MANUAL for c in sent(client))


def test_preset_switch_during_start_doesnt_mask_remote_off(client, clock):
    """Smart -> Thermostat before Manual arrives can't turn an Off back on."""
    client.thermostat.room_f = 72.0
    client.set_preset(Preset.SMART)
    client.set_preset(Preset.THERMOSTAT)
    clear(client)
    report_and_evaluate(client, main_mode=OperatingMode.OFF)
    clock.advance(THERMOSTAT_COMMAND_SETTLE)
    client.thermostat.evaluate()
    assert not client.thermostat.active
    assert all(c.get(MODE) != OperatingMode.MANUAL for c in sent(client))


def test_start_while_disconnected_runs_on_reconnect(client, clock):
    """A start made while disconnected takes effect once reconnected."""
    client._connected = False
    client.set_preset(Preset.SMART)
    assert client.thermostat.status == "Waiting for the fireplace connection"
    client._connected = True
    client.thermostat.handle_connection(True)
    report_and_evaluate(client, main_mode=OperatingMode.OFF)
    assert client.thermostat.active
    assert sent(client)[-2:] == [{FLAME: 6}, {MODE: OperatingMode.MANUAL}]
