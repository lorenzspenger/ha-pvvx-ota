"""The diagnostic sensor for the last clock drift measurement (disabled by default, restored, never connects)."""

from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import mock_restore_cache_with_extra_data

from custom_components.pvvx_ota.const import DOMAIN

from .test_clock import drift_setup, finish
from .test_config import enable, ent


async def test_the_drift_sensor_is_a_disabled_diagnostic_without_a_value(
    hass: HomeAssistant, enable_bluetooth, freezer
):
    sim, entry, ctx = await drift_setup(hass, freezer, ppm=100.0)
    try:
        eid = ent(hass, "sensor", "clock_drift")
        reg = er.async_get(hass).async_get(eid)
        assert reg.entity_category == "diagnostic" and reg.disabled_by is er.RegistryEntryDisabler.INTEGRATION
        assert reg.translation_key == "clock_drift" and reg.unit_of_measurement == "ppm"
        assert hass.states.get(eid) is None
    finally:
        await finish(hass, entry, ctx)


async def test_the_value_follows_a_measurement_without_a_connection_of_its_own(
    hass: HomeAssistant, enable_bluetooth, freezer
):
    sim, entry, ctx = await drift_setup(hass, freezer, ppm=100.0)
    try:
        eid = ent(hass, "sensor", "clock_drift")
        await enable(hass, eid)
        assert hass.states.get(eid).state == "unknown"  # nothing measured yet
        await sim.read(hass, 25)
        state = hass.states.get(eid)
        assert state.state == "100.0" and state.attributes["unit_of_measurement"] == "ppm"
        assert state.attributes["state_class"] == "measurement"
        assert state.attributes["window_hours"] == 25.0 and state.attributes["step_changed"] is True
        assert state.attributes["tick_step_delta"] == sim.client.tick_step - 16_000_000 != 0
        assert "measured_at" in state.attributes
        assert set(state.attributes) - {"friendly_name", "unit_of_measurement", "state_class"} == {
            "measured_at",
            "window_hours",
            "step_changed",
            "tick_step_delta",
        }  # no address or name
        calls_before = sim.client.step_commands[:]
        hass.states.async_set("sensor.unrelated", "1")  # nothing else triggers a read: the sensor is passive
        await hass.async_block_till_done()
        assert sim.client.step_commands == calls_before
    finally:
        await finish(hass, entry, ctx)


async def test_the_value_is_restored_after_a_restart(hass: HomeAssistant, enable_bluetooth, freezer):
    sim, entry, ctx = await drift_setup(hass, freezer, ppm=100.0)
    try:
        eid = ent(hass, "sensor", "clock_drift")
        await enable(hass, eid)
        attrs = {"measured_at": "2026-11-20T10:00:00+00:00", "window_hours": 70.5, "step_changed": False}
        await hass.config_entries.async_unload(entry.entry_id)  # (the entity stores its own state when it goes)
        mock_restore_cache_with_extra_data(
            hass,
            [(State(eid, "-12.3", attrs), {"native_value": -12.3, "native_unit_of_measurement": "ppm"})],
        )
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        state = hass.states.get(eid)
        assert state.state == "-12.3" and state.attributes["window_hours"] == 70.5
        assert state.attributes["step_changed"] is False
        await sim.read(hass, 25)  # a new measurement replaces it
        assert hass.states.get(eid).state != "-12.3"
    finally:
        await finish(hass, entry, ctx)


async def test_a_board_without_last_set_gets_the_entity_but_no_value(hass: HomeAssistant, enable_bluetooth, freezer):
    sim, entry, ctx = await drift_setup(hass, freezer, ppm=100.0)
    try:
        sim.client.last_set = None  # no TIME_ADJUST: nothing to measure
        eid = ent(hass, "sensor", "clock_drift")
        assert eid is not None
        await enable(hass, eid)
        await sim.read(hass, 25)
        assert hass.states.get(eid).state == "unknown"
        assert er.async_get(hass).async_get(eid).platform == DOMAIN
    finally:
        await finish(hass, entry, ctx)
