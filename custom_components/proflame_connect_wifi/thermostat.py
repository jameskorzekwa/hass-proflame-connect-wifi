"""Thermostat and Smart modes run by Home Assistant.

On Proflame 2 fireplaces the IFC's own Thermostat and Smart modes (main_mode
2 and 3) are run by the handheld remote. Set over Wi-Fi without the remote,
the fireplace switches its fan and light on but never lights the burner.

This controller runs both modes in Home Assistant instead. It keeps the
fireplace in Manual mode and switches the burner between a flame (heating) and
flame 0 (idle; fan and light keep running) from a room temperature:

* Heat at or below target - 0.5 °F, stop at or above target + 0.5 °F.
* Thermostat heats at the flame height last used in Manual (or set while the
  thermostat runs). Smart starts at one level per degree below the target
  (at least 1, at most 6) and steps down as the room warms.
* Automatic on/off switches are at least 5 minutes apart and Smart flame steps
  at least 5 minutes apart. Starting the thermostat or changing its target acts
  at once.
* No valid room temperature or target means no flame.
* The fireplace turns off after a configurable time without a change.
* The thermostat stops when the fireplace is turned off, put into one of the
  remote's thermostat modes or has its flame changed outside Home Assistant,
  and puts the flame out when a flame it commanded doesn't show up in the
  fireplace's reported state.

The class is pure Python. The coordinator feeds it the room temperature and
calls ``evaluate`` periodically and on changes.
"""
from __future__ import annotations

from collections.abc import Callable
import math
import time
from typing import TYPE_CHECKING

from .const import (
    MAX_FLAME_HEIGHT,
    MIN_FLAME_HEIGHT,
    THERMOSTAT_COMMAND_SETTLE,
    THERMOSTAT_HYSTERESIS_F,
    THERMOSTAT_MIN_CYCLE,
    THERMOSTAT_SMART_STEP,
    THERMOSTAT_VALID_ROOM_F,
    ApiAttrs,
    OperatingMode,
)
from .util import Temperature, constrain

if TYPE_CHECKING:
    from .client import ProflameClient

STATUS_INACTIVE = "Inactive"


def to_fahrenheit(value: float, unit: int | None) -> float | None:
    """Convert a value in the protocol unit (0 Celsius, 1 Fahrenheit) to °F."""
    if unit == 1:
        return float(value)
    if unit == 0:
        return Temperature.celcius(value).to_fahrenheit()
    return None


def valid_room_f(value: float | None) -> float | None:
    """Return a room temperature in °F, or None when it isn't plausible."""
    if value is None or not math.isfinite(value):
        return None
    low, high = THERMOSTAT_VALID_ROOM_F
    return value if low <= value <= high else None


def smart_flame(room_f: float, target_f: float) -> int:
    """Return the Smart flame height: one level per degree below target."""
    return constrain(
        1 + int(target_f - room_f), max(MIN_FLAME_HEIGHT, 1), MAX_FLAME_HEIGHT
    )


class SoftwareThermostat:
    """Run Thermostat/Smart by driving the fireplace in Manual mode."""

    def __init__(
        self,
        client: ProflameClient,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        """Create the controller for one fireplace."""
        self._client = client
        self._clock = clock
        self._wall_clock = wall_clock
        self.mode: OperatingMode | None = None
        self.status = STATUS_INACTIVE
        # Room temperature in °F, fed by the coordinator; None = unavailable.
        self.room_f: float | None = None
        # Seconds without a change before the fireplace turns off; None = never.
        self.auto_off: float | None = None
        self._flame = MAX_FLAME_HEIGHT
        self._fresh_start = False
        # Started and not yet commanded: only now may the fireplace be
        # switched to Manual from Off or one of the remote's modes.
        self._starting = False
        # Last burner state commanded (None = nothing to check) and whether
        # the fireplace has reported it since.
        self._expect_on: bool | None = None
        self._confirmed = False
        # The last command also switched the fireplace to Manual.
        self._mode_pending = False
        self._command_at = 0.0
        self._switched_at: float | None = None
        self._activity_at = 0.0
        self._activity_wall = 0.0
        # A target set from Home Assistant that the fireplace hasn't reported.
        self._pending_target: int | None = None
        self._pending_target_at = 0.0
        # Auto-off sent, waiting for the fireplace to report Off.
        self._auto_off_sent_at: float | None = None
        self._listeners: list[Callable[[], None]] = []
        client.register_callback(self.handle_state)
        client.register_connection_callback(self.handle_connection)

    @property
    def active(self) -> bool:
        """Return True while Thermostat or Smart is running."""
        return self.mode is not None

    @property
    def burning(self) -> bool:
        """Return True when the fireplace reports Manual with a flame."""
        flame = self._client.get_state(ApiAttrs.FLAME_HEIGHT)
        return (
            self._client.operating_mode == OperatingMode.MANUAL
            and isinstance(flame, int)
            and flame > 0
        )

    @property
    def flame(self) -> int:
        """Return the flame height Thermostat heats with."""
        return self._flame

    @property
    def target_f(self) -> float | None:
        """Return the fireplace's stored target temperature in °F."""
        target = self._client.get_state(ApiAttrs.TARGET_TEMPERATURE)
        if not isinstance(target, int) or isinstance(target, bool):
            return None
        unit = self._client.get_state(ApiAttrs.TEMPERATURE_UNIT)
        return to_fahrenheit(target / 10, unit)

    @property
    def auto_off_deadline(self) -> float | None:
        """Return when the automatic turn-off happens (epoch seconds), if any."""
        if not self.active or not self.auto_off:
            return None
        return self._activity_wall + self.auto_off

    def _mark_activity(self) -> None:
        self._activity_at = self._clock()
        self._activity_wall = self._wall_clock()

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call listener whenever mode or status changes; returns a remover."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def _notify(self) -> None:
        for listener in list(self._listeners):
            listener()

    def start(
        self,
        mode: OperatingMode,
        *,
        resume: bool = False,
        auto_off_remaining: float | None = None,
        flame: int | None = None,
    ) -> None:
        """Start (or switch to) Thermostat or Smart.

        ``resume`` restarts a thermostat that was running before Home Assistant
        restarted: the light is left as it is and ``flame`` restores the flame
        Thermostat heated with.
        """
        if mode not in (OperatingMode.THERMOSTAT, OperatingMode.SMART):
            raise ValueError(f"Not a thermostat mode: {mode}")
        client = self._client
        was_on = client.preset_is_on
        if not self.active:
            # Only a start may switch the fireplace to Manual; a mode switch
            # while running is already Manual or has Manual on its way.
            self._starting = True
            stored = flame if flame is not None else client.stored_flame
            self._flame = constrain(stored, 1, MAX_FLAME_HEIGHT)
            self._expect_on = None
            self._confirmed = False
            self._mode_pending = False
            self._switched_at = None
            self._auto_off_sent_at = None
        self.mode = mode
        client.remember_mode(mode)
        self._fresh_start = True
        self._mark_activity()
        if auto_off_remaining is not None and self.auto_off:
            elapsed = max(0.0, self.auto_off - auto_off_remaining)
            self._activity_at -= elapsed
            self._activity_wall -= elapsed
        self.status = "Starting"
        if not was_on and not resume:
            # The light follows the fireplace on.
            client.set_auxiliary(True)
        self.evaluate()
        self._notify()

    def stop(self, status: str = STATUS_INACTIVE) -> None:
        """Stop the thermostat without sending anything to the fireplace."""
        if not self.active:
            return
        self.mode = None
        self.status = status
        self._expect_on = None
        self._confirmed = False
        self._mode_pending = False
        self._fresh_start = False
        self._starting = False
        self._pending_target = None
        self._auto_off_sent_at = None
        self._notify()

    def user_change(self, target: int | None = None) -> None:
        """Note a user change: act on it at once and restart the auto-off timer.

        ``target`` is a new protocol target value: the change stays "at once"
        until the fireplace reports it.
        """
        if not self.active:
            return
        self._fresh_start = True
        self._mark_activity()
        if target is not None:
            self._pending_target = target
            self._pending_target_at = self._clock()

    def set_flame(self, flame: int) -> None:
        """Set the flame height while the thermostat runs.

        Thermostat heats with it from now on. In either mode a burning fire
        changes at once; Smart returns to its own flame at its next step.
        """
        flame = constrain(flame, 1, MAX_FLAME_HEIGHT)
        self._mark_activity()
        if self.mode == OperatingMode.THERMOSTAT:
            self._flame = flame
        turning_off = self._expect_on is False and self._settling()
        if self.burning and not turning_off:
            self._client.set_state(ApiAttrs.FLAME_HEIGHT, flame)
            self._command_at = self._clock()
            self._expect_on = True
            self._confirmed = False
            self._mode_pending = False

    def handle_connection(self, connected: bool) -> None:
        """Forget unconfirmed commands when the connection drops."""
        if not connected and not self._confirmed:
            # The command may never have been sent; decide afresh later.
            self._expect_on = None
            self._mode_pending = False

    def handle_state(self, key: str, value: int | str) -> None:
        """Stop when the fireplace is changed outside Home Assistant."""
        if not self.active or key != ApiAttrs.OPERATING_MODE:
            return
        if value == OperatingMode.MANUAL:
            self._mode_pending = False
            return
        if self._auto_off_sent_at is not None and value == OperatingMode.OFF:
            hours = (self.auto_off or 0) / 3600
            self.stop(f"Turned off: no changes for {hours:g} h")
            return
        if self._starting or self._mode_settling():
            # The old mode, reported before our switch to Manual was sent
            # (e.g. started while disconnected) or arrived.
            return
        self._stop_external(value)

    def _stop_external(self, mode: int | None) -> None:
        if mode == OperatingMode.OFF:
            self.stop("Stopped: the fireplace was turned off")
        else:
            self.stop("Stopped: the remote's thermostat took over")

    def _settling(self) -> bool:
        """Return True while a burner command may not be reported yet."""
        return (
            self._expect_on is not None
            and not self._confirmed
            and self._clock() - self._command_at < THERMOSTAT_COMMAND_SETTLE
        )

    def _mode_settling(self) -> bool:
        """Return True while our switch to Manual may not be reported yet."""
        return (
            self._mode_pending
            and self._clock() - self._command_at < THERMOSTAT_COMMAND_SETTLE
        )

    def _target_settling(self) -> bool:
        """Return True while a target set here isn't reported yet."""
        if self._pending_target is None:
            return False
        if self._client.get_state(ApiAttrs.TARGET_TEMPERATURE) == self._pending_target:
            self._pending_target = None
            return False
        if self._clock() - self._pending_target_at >= THERMOSTAT_COMMAND_SETTLE:
            self._pending_target = None
            return False
        return True

    def _command(self, flame: int) -> None:
        """Burn at flame (0 = idle) in Manual mode."""
        client = self._client
        client.set_state(ApiAttrs.FLAME_HEIGHT, flame)
        self._mode_pending = client.operating_mode != OperatingMode.MANUAL
        if self._mode_pending:
            client.set_state(ApiAttrs.OPERATING_MODE, OperatingMode.MANUAL)
        self._expect_on = flame > 0
        self._confirmed = False
        self._starting = False
        self._command_at = self._clock()

    def _auto_off(self, now: float) -> None:
        """Turn the fireplace off, resending until it reports Off."""
        client = self._client
        if client.operating_mode == OperatingMode.OFF:
            hours = (self.auto_off or 0) / 3600
            self.stop(f"Turned off: no changes for {hours:g} h")
            return
        if (
            self._auto_off_sent_at is None
            or now - self._auto_off_sent_at >= THERMOSTAT_COMMAND_SETTLE
        ):
            client.set_state(ApiAttrs.FLAME_HEIGHT, 0)
            client.set_state(ApiAttrs.OPERATING_MODE, OperatingMode.OFF)
            client.set_auxiliary(False)
            self._auto_off_sent_at = now
        if self.status != "Turning off":
            self.status = "Turning off"
            self._notify()

    def evaluate(self) -> None:  # noqa: C901
        """Decide whether the burner should be on and at which flame."""
        if not self.active:
            return
        client = self._client
        previous = self.status
        if not client.connected:
            self.status = "Waiting for the fireplace connection"
            if previous != self.status:
                self._notify()
            return
        now = self._clock()
        if self._auto_off_sent_at is not None or (
            self.auto_off and now - self._activity_at >= self.auto_off
        ):
            self._auto_off(now)
            return

        fresh = self._fresh_start
        mode = client.operating_mode
        starting = self._starting
        if mode == OperatingMode.MANUAL:
            self._starting = False
        if mode != OperatingMode.MANUAL and not starting and not self._mode_settling():
            if self._mode_pending:
                # Our switch to Manual never showed up: put out any flame
                # that lit anyway and give up.
                client.set_state(ApiAttrs.FLAME_HEIGHT, 0)
                self.stop("Stopped: the fireplace did not turn on")
                return
            # Off or handed to the remote's thermostat outside Home Assistant
            # (only starting may switch the fireplace to Manual).
            self._stop_external(mode)
            return

        burning = self.burning
        if (
            self._expect_on is not None
            and self._expect_on == burning
            and not self._mode_pending
        ):
            # Only once Manual is reported: before that, "not burning" is
            # just the old mode.
            self._confirmed = True
        settling = self._settling()
        if self._expect_on is not None and self._expect_on != burning and not settling:
            if self._confirmed:
                # The fireplace confirmed our last command and has changed
                # since: someone else is controlling it.
                self.stop("Stopped: the flame was changed outside Home Assistant")
                return
            if self._expect_on:
                # The flame never showed up: put it out in case it lit
                # anyway, and give up rather than retry forever.
                client.set_state(ApiAttrs.FLAME_HEIGHT, 0)
                self.stop("Stopped: the fireplace did not turn on")
                return
            # Off didn't take effect: retry (the safe direction).
            self._command(0)
            self.status = "Turning the flame off"
            self._notify()
            return

        room = valid_room_f(self.room_f)
        target = self.target_f
        have_temperature = room is not None and target is not None
        want = burning
        if not have_temperature:
            want = False
        elif room <= target - THERMOSTAT_HYSTERESIS_F:
            want = True
        elif room >= target + THERMOSTAT_HYSTERESIS_F:
            want = False

        flame = self._flame
        if self.mode == OperatingMode.SMART and have_temperature:
            flame = smart_flame(room, target)

        cycle_ok = (
            self._switched_at is None or now - self._switched_at >= THERMOSTAT_MIN_CYCLE
        )
        may_switch = cycle_ok or fresh or not have_temperature
        if (
            want == burning
            and mode == OperatingMode.MANUAL
            and not self._target_settling()
        ):
            self._fresh_start = False

        waiting = False
        if want != burning:
            if may_switch and not settling:
                self._command(flame if want else 0)
                self._switched_at = now
                self._fresh_start = False
            else:
                waiting = not may_switch and not settling
        elif (
            want
            and flame != client.get_state(ApiAttrs.FLAME_HEIGHT)
            and not settling
            and (
                fresh
                or (
                    self.mode == OperatingMode.SMART
                    and now - self._command_at >= THERMOSTAT_SMART_STEP
                )
            )
        ):
            # A user change applies its flame at once; Smart also steps on
            # its own as the room warms.
            self._command(flame)
        elif (
            not want
            and starting
            and mode != OperatingMode.MANUAL
            and not settling
            and not self._mode_settling()
        ):
            # Starting while off, or in one of the remote's modes: Manual with
            # flame 0 keeps the fan and light running without a flame.
            self._command(0)
            self._fresh_start = False

        if not have_temperature:
            self.status = (
                "Off: room temperature unavailable"
                if room is None
                else "Off: target temperature unavailable"
            )
        else:
            heating = self._expect_on if self._settling() else burning
            state = "Heating" if heating else "Idle"
            self.status = f"{state}: room {room:.1f} °F, target {target:.1f} °F" + (
                " (minimum cycle wait)" if waiting else ""
            )
        if previous != self.status:
            self._notify()
