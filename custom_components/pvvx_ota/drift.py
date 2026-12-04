"""Automatic clock drift calibration (no state that must survive a restart).

The same method as pvvx's TelinkMiFlasher: the 0x23 reply carries ``last_set``, the local time the clock was set to at the moment
of setting (by this integration or any other tool), so ``current - last_set`` is what the sensor counted and ``now -
last_set`` (in UTC, see ``clock.measure_drift``) what really passed. The ratio corrects the tick step. Nothing is remembered
between connections, so it works across Home Assistant restarts; it cannot work after a sensor restart (``last_set`` is 0).
The sensor clock keeps counting during a connection (pvvx ``main_loop`` accumulates ticks), so the host time must be taken at
the moment of the read. After a change the caller sets the clock again, with the host time taken at the moment of the write:
the step write and its read-back take seconds, and that time would otherwise be missing from the new baseline.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.util import dt as dt_util

from . import clock as clockmod
from .ota import OtaError, send_command

_LOGGER = logging.getLogger(__name__)

TIMEOUT = 5.0


@dataclass
class ClockDrift:
    last_try: datetime | None = None  # the last attempt to change the step (at most one per day)
    last: dict[str, Any] | None = None  # the last measurement and what was done with it (diagnostics, not stable)
    measured: dict[str, Any] | None = None  # the last plausible measurement for the diagnostic sensor (memory only)
    on_measure: Callable[[], None] | None = None  # called after ``measured`` changed (the store notifies its entities)

    def _publish(self) -> None:
        """Keep the measurement for the drift sensor. A measurement beyond DRIFT_MAX_PPM is not one (a daylight saving
        change or a wrong ``last_set`` in the window) and is not shown."""
        info = self.last
        if info is None or info["result"] == "implausible":
            return
        adjusted = info["result"] == "adjusted"
        step = info["new_step"] if adjusted else info["old_step"]
        previous = (self.measured or {}).get("step_delta")
        self.measured = {
            "ppm": info["ppm"],
            "at": info["at"],
            "window_h": round(info["elapsed_s"] / 3600, 1),
            "step_changed": adjusted,
            "step_delta": step - clockmod.NOMINAL_STEP if step is not None else previous,
        }
        if self.on_measure is not None:
            self.on_measure()

    async def check(self, client: Any, reading: clockmod.DeviceTime, now: datetime, name: str) -> bool:
        """Measure at the start of a connection (``now``: the host time of the reading, the middle of request and reply, the
        same one the caller compares the reading with) and adjust the tick step when it is warranted. Returns True when the step
        changed (or may have changed): the baseline is gone and the caller must set the clock again. Never raises."""
        before = self.last
        try:
            return await self._check(client, reading, now, name)
        finally:
            if self.last is not before:  # a new measurement was made (not: too early or no date to compare)
                self._publish()

    async def _check(self, client: Any, reading: clockmod.DeviceTime, now: datetime, name: str) -> bool:
        drift = clockmod.measure_drift(reading, now, dt_util.get_default_time_zone())
        if drift is None:
            return False
        info: dict[str, Any] = {
            "at": now.isoformat(),
            "elapsed_s": round(drift.elapsed_s),
            "offset_s": round(drift.offset_s, 1),
            "ppm": round(drift.ppm, 1),
            "old_step": None,
            "new_step": None,
            "result": "",
        }
        self.last = info
        info["result"] = drift.problem or ""
        if drift.problem:
            return False
        if self.last_try is not None and (now - self.last_try).total_seconds() < clockmod.DRIFT_MIN_INTERVAL:
            info["result"] = "rate limited"
            return False
        self.last_try = now
        try:
            return await self._adjust(client, drift, info, name)
        except (OtaError, clockmod.ClockError) as err:
            info["result"] = f"failed: {err}"
            _LOGGER.debug("%s: clock drift adjustment skipped: %s", name, err)
            return False

    async def _adjust(self, client: Any, drift: clockmod.Drift, info: dict[str, Any], name: str) -> bool:
        old = clockmod.parse_step(await send_command(client, clockmod.build_step_read(), clockmod.CMD_TADJUST, TIMEOUT))
        info["old_step"] = old
        if not clockmod.MIN_STEP <= old <= clockmod.MAX_STEP:
            info["result"] = "unexpected step"  # not a nominal 16 MHz timer: the arithmetic does not apply
            return False
        new = clockmod.corrected_step(old, drift)
        if new == old:
            info["result"] = "no change"  # at the end of the range, or too small to be one tick
            return False
        info["new_step"] = new
        try:
            await send_command(client, clockmod.build_step_write(new), clockmod.CMD_TADJUST, TIMEOUT)
            stored = clockmod.parse_step(
                await send_command(client, clockmod.build_step_read(), clockmod.CMD_TADJUST, TIMEOUT)
            )
        except (OtaError, clockmod.ClockError) as err:
            # the write was sent (or may have been): the step may have changed, so the old baseline is void
            info["result"] = f"write not confirmed: {err}"
            _LOGGER.debug(
                "%s: tick step write %s -> %s not confirmed (%s); the clock is set again", name, old, new, err
            )
            return True
        if stored != new:
            info["result"] = "read-back mismatch"
            _LOGGER.warning("%s: the sensor reports tick step %s after writing %s; not retried", name, stored, new)
            return stored != old  # the rate may have changed: the caller sets the clock again
        info["result"] = "adjusted"
        if clockmod.ideal_step(old, drift) != new:  # once: the next measurement at the limit is "no change"
            _LOGGER.info("%s: drift %.1f ppm beyond the adjustable range, tick step at its limit", name, drift.ppm)
        _LOGGER.info(
            "%s: clock drift %.1f ppm over %.1f h, tick step %s -> %s",
            name,
            drift.ppm,
            drift.elapsed_s / 3600,
            old,
            new,
        )
        return True
