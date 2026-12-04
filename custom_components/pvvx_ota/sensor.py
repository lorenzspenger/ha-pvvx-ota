"""Diagnostic sensors: hardware version byte of the config block, and the last measured clock drift (both read only)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import RestoreSensor, SensorEntity, SensorStateClass
from homeassistant.const import CONCENTRATION_PARTS_PER_MILLION, CONF_ADDRESS, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import config as cfgmod
from . import services as servicesmod
from .const import DOMAIN
from .entity import PvvxConfigEntity, wanted
from .shared import PvvxConfigEntry

PARALLEL_UPDATES = 1  # one Bluetooth operation at a time, like the shared lock


async def async_setup_entry(hass: HomeAssistant, entry: PvvxConfigEntry, add: AddConfigEntryEntitiesCallback) -> None:
    store = entry.runtime_data
    ents: list[PvvxConfigEntity] = []
    if wanted(store, "adv_interval"):
        ents.append(HwVerSensor(hass, entry))
        # Boards without the time-adjust service cannot measure drift. Unknown (not read yet) keeps the sensor; a read that says
        # no removes it at the next setup (like the offsets, see number.py).
        if servicesmod.has_time_adjust(entry) is not False:
            ents.append(ClockDriftSensor(hass, entry))
    if servicesmod.has_time_adjust(entry) is False:
        ent_reg = er.async_get(hass)
        if entity_id := ent_reg.async_get_entity_id("sensor", DOMAIN, f"{entry.data[CONF_ADDRESS]}_clock_drift"):
            ent_reg.async_remove(entity_id)
    add(ents)


class HwVerSensor(PvvxConfigEntity, SensorEntity):
    """hw_ver is read only in the firmware (it is copied from the device on every write), so no setter exists."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hass: HomeAssistant, entry: PvvxConfigEntry) -> None:
        super().__init__(hass, entry, "hw_ver", enabled_default=False)

    @property
    def native_value(self) -> int | None:
        return None if self.store.raw is None else cfgmod.hw_ver(self.store.raw)


_DRIFT_ATTRS = {  # attribute name -> key in ClockDrift.measured
    "measured_at": "at",
    "window_hours": "window_h",
    "step_changed": "step_changed",
    "tick_step_delta": "step_delta",
}


class ClockDriftSensor(PvvxConfigEntity, RestoreSensor):
    """The clock drift of the last measurement (ppm, positive: the sensor clock ran fast). It only reflects measurements
    made in connections that happen anyway and never causes one; the value is restored after a restart. Boards that do
    not report the last-set time (or have no tick step command) never get a value."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = CONCENTRATION_PARTS_PER_MILLION
    _attr_suggested_display_precision = 1

    def __init__(self, hass: HomeAssistant, entry: PvvxConfigEntry) -> None:
        super().__init__(hass, entry, "clock_drift", enabled_default=False)
        self._restored: dict[str, Any] = {}
        self._restored_ppm: float | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (data := await self.async_get_last_sensor_data()) is not None and isinstance(data.native_value, int | float):
            self._restored_ppm = float(data.native_value)
            if (last := await self.async_get_last_state()) is not None:
                self._restored = {k: last.attributes[k] for k in _DRIFT_ATTRS if k in last.attributes}

    @property
    def available(self) -> bool:
        return True  # a record of the past: it does not depend on the sensor being reachable now

    @property
    def native_value(self) -> float | None:
        measured = self.store.drift.measured
        return self._restored_ppm if measured is None else measured["ppm"]

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        measured = self.store.drift.measured
        if measured is None:
            return self._restored or None
        return {name: measured[key] for name, key in _DRIFT_ATTRS.items()}
