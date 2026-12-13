"""The comfort parameters (command 0x20) are carried over a flash across the 5.7/5.8 EEPROM rewrite."""

import logging
import struct
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.pvvx_ota import calib as calibmod
from custom_components.pvvx_ota import comfort as comfortmod
from custom_components.pvvx_ota import config as cfg
from custom_components.pvvx_ota.const import CONF_CARRY_COMFORT, CONF_VERIFY_PENDING, VERIFY_PENDING_MAX_AGE

from .test_config import fast_batch, issue, setup_cfg_entry  # noqa: F401
from .test_eep_boundary import flash_and_verify, sensor
from .test_verify_resume import flash_then_restart, run_resumed

MINE = struct.pack("<hhHH", 1900, 2400, 3500, 6500)  # 19.00 .. 24.00 degC, 35.00 .. 65.00 %
NOT_CARRIED = "comfort_not_carried"


def comfort_sensor(params=MINE, **kw):
    client = sensor(**kw)
    client.comfort = params
    client.default_comfort = comfortmod.DEFAULT
    client.restart_on_write = True
    return client


def writes(client):
    return [c for c in client.comfort_commands if len(c) > 1]


async def test_a_flash_across_5_8_carries_the_comfort_parameters(
    hass: HomeAssistant, enable_bluetooth, fast_batch, caplog
):
    caplog.set_level(logging.INFO)
    client = comfort_sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        entity = await flash_and_verify(hass, entry)
        assert client.comfort == comfortmod.DEFAULT  # the flash reset them
        assert entry.runtime_data.session.carry_comfort == MINE and entry.data[CONF_CARRY_COMFORT] == MINE.hex()
        await entity._async_verify_after_flash()
        assert client.comfort == MINE
        assert writes(client) == [b"\x20" + MINE]  # exactly the 8 bytes
        assert client.commands[-3:] == ["cfg", "comfort", "clock"]  # after the settings, before the clock
        assert "comfort parameters were carried" in caplog.text
        assert CONF_CARRY_COMFORT not in entry.data and entry.runtime_data.session is None
        assert issue(hass, entry, NOT_CARRIED) is None and issue(hass, entry, "settings_differ_after_flash") is None
    finally:
        [c.stop() for c in ctx]


async def test_a_downgrade_across_5_8_carries_them_too(hass: HomeAssistant, enable_bluetooth, fast_batch):
    from custom_components.pvvx_ota.firmware import Target

    client = comfort_sensor(version=0x59, flash_to=0x57)
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x59)
    try:
        with patch("custom_components.pvvx_ota.update.PvvxUpdateEntity._latest_plan") as choose:
            choose.return_value = Target(0x57)
            entity = await flash_and_verify(hass, entry)
        assert client.comfort == comfortmod.DEFAULT
        await entity._async_verify_after_flash()
        assert client.comfort == MINE
    finally:
        [c.stop() for c in ctx]


async def test_a_flash_that_stays_on_one_side_does_not_touch_them(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = comfort_sensor(version=0x58, flash_to=0x59)
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        entity = await flash_and_verify(hass, entry)
        assert entry.runtime_data.session.carry_comfort is None and client.comfort_commands == []
        await entity._async_verify_after_flash()
        assert client.comfort == MINE and client.comfort_commands == []
    finally:
        [c.stop() for c in ctx]


async def test_default_parameters_are_not_carried(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = comfort_sensor(params=comfortmod.DEFAULT)
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        entity = await flash_and_verify(hass, entry)
        assert entry.runtime_data.session.carry_comfort is None and CONF_CARRY_COMFORT not in entry.data
        await entity._async_verify_after_flash()
        assert writes(client) == []
    finally:
        [c.stop() for c in ctx]


async def test_a_board_without_comfort_parameters_carries_nothing(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = comfort_sensor()
    client.comfort = None  # answers 0x20 0xFF
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        entity = await flash_and_verify(hass, entry)
        assert entry.runtime_data.session.carry_comfort is None
        await entity._async_verify_after_flash()
        assert writes(client) == [] and issue(hass, entry, NOT_CARRIED) is None
        assert cfg.get(client.cfg, "adv_interval") == 16  # the rest still came back
    finally:
        [c.stop() for c in ctx]


async def test_a_board_known_to_have_no_screen_is_not_asked(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = comfort_sensor()
    client.services = 0x000000B1 & ~0x20  # no SERVICE_SCREEN
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        await flash_and_verify(hass, entry)
        assert client.comfort_commands == []
    finally:
        [c.stop() for c in ctx]


async def test_a_version_below_the_minimum_is_not_asked(hass: HomeAssistant, enable_bluetooth, fast_batch, monkeypatch):
    monkeypatch.setattr("custom_components.pvvx_ota.comfort.MIN_VERSION", 0x58)
    client = comfort_sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        entity = await flash_and_verify(hass, entry)
        await entity._async_verify_after_flash()
        assert client.comfort_commands == [] and client.comfort == comfortmod.DEFAULT
    finally:
        [c.stop() for c in ctx]


async def test_a_failed_write_is_retried_in_another_connection(
    hass: HomeAssistant, enable_bluetooth, fast_batch, monkeypatch
):
    monkeypatch.setattr("custom_components.pvvx_ota.store.CLOCK_TIMEOUT", 0.05)
    client = comfort_sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        entity = await flash_and_verify(hass, entry)
        client.comfort_failures = 1
        await entity._async_verify_after_flash()
        assert client.comfort == MINE and len(writes(client)) == 2
        assert issue(hass, entry, NOT_CARRIED) is None and CONF_CARRY_COMFORT not in entry.data
    finally:
        [c.stop() for c in ctx]


async def test_a_write_that_never_works_ends_in_the_repair_issue(
    hass: HomeAssistant, enable_bluetooth, fast_batch, monkeypatch
):
    monkeypatch.setattr("custom_components.pvvx_ota.store.CLOCK_TIMEOUT", 0.05)
    client = comfort_sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        entity = await flash_and_verify(hass, entry)
        client.comfort_failures = 99
        await entity._async_verify_after_flash()
        assert len(writes(client)) == 3  # the first connection and two retries
        found = issue(hass, entry, NOT_CARRIED)
        assert found is not None and found.translation_placeholders["temp_low"] == "19.00"
        assert found.translation_placeholders["humi_high"] == "65.00"
        assert cfg.get(client.cfg, "adv_interval") == 16 and CONF_CARRY_COMFORT not in entry.data
    finally:
        [c.stop() for c in ctx]


async def test_a_sensor_that_reports_other_values_is_not_asked_again(
    hass: HomeAssistant, enable_bluetooth, fast_batch, caplog
):
    client = comfort_sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        entity = await flash_and_verify(hass, entry)
        client.comfort_ignored = True
        await entity._async_verify_after_flash()
        assert len(writes(client)) == 1 and "did not keep the comfort parameters" in caplog.text
        assert issue(hass, entry, NOT_CARRIED) is not None
    finally:
        [c.stop() for c in ctx]


async def test_a_sensor_that_answers_without_parameters_after_the_flash_raises_the_issue(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = comfort_sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        entity = await flash_and_verify(hass, entry)
        client.comfort = None
        await entity._async_verify_after_flash()
        assert len(writes(client)) == 1 and issue(hass, entry, NOT_CARRIED) is not None
    finally:
        [c.stop() for c in ctx]


async def test_a_restart_in_the_window_still_writes_them_back(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = comfort_sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        started, resumed = await flash_then_restart(hass, entry)
        assert entry.data[CONF_CARRY_COMFORT] == MINE.hex()  # the entry data is the carrier now
        await run_resumed(hass, entry, resumed)
        assert client.comfort == MINE and CONF_CARRY_COMFORT not in entry.data
        assert issue(hass, entry, NOT_CARRIED) is None
    finally:
        [c.stop() for c in ctx]


async def test_a_marker_that_is_too_old_raises_the_issue_and_drops_the_parameters(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = comfort_sensor(version=0x55)
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        stale = dt_util.utcnow().timestamp() - VERIFY_PENDING_MAX_AGE - 60
        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                CONF_CARRY_COMFORT: MINE.hex(),
                CONF_VERIFY_PENDING: {"expected": 0x59, "unverified": False, "at": stale},
            },
        )
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert CONF_CARRY_COMFORT not in entry.data and issue(hass, entry, NOT_CARRIED) is not None
        assert writes(client) == []
    finally:
        [c.stop() for c in ctx]


async def test_a_broken_stored_value_is_ignored(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = comfort_sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        for bad in ("zz", "0102", 5):
            hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_CARRY_COMFORT: bad})
            assert entry.runtime_data._persisted_comfort() is None
    finally:
        [c.stop() for c in ctx]


async def test_restore_offers_nothing_after_a_carried_flash(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = comfort_sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        entity = await flash_and_verify(hass, entry)
        await entity._async_verify_after_flash()
        store = entry.runtime_data
        assert store.settled and not store.can_restore
        assert "comfort" not in store.snapshot  # Restore knows the configuration block only
    finally:
        [c.stop() for c in ctx]


async def test_restore_still_offers_the_settings_when_the_comfort_write_failed(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = comfort_sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        entity = await flash_and_verify(hass, entry)
        client.comfort_ignored = True
        await entity._async_verify_after_flash()
        store = entry.runtime_data
        assert store.settled and not store.can_restore  # the settings matched: nothing for Restore to write
        assert issue(hass, entry, NOT_CARRIED) is not None
    finally:
        [c.stop() for c in ctx]


def test_the_helpers():
    assert comfortmod.build_read() == b"\x20" and comfortmod.build_write(MINE) == b"\x20" + MINE
    assert comfortmod.parse(b"\x20" + MINE) == MINE
    assert comfortmod.limits(MINE) == ("19.00", "24.00", "35.00", "65.00")
    for bad in (b"\x20\xff", b"\x25" + MINE, b""):
        try:
            comfortmod.parse(bad)
        except comfortmod.ComfortError:
            pass
        else:
            raise AssertionError(bad)
    try:
        comfortmod.build_write(b"\x00")
    except comfortmod.ComfortError:
        pass
    else:
        raise AssertionError


async def test_a_stale_marker_raises_both_repairs_when_calibration_and_comfort_were_carried(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    from custom_components.pvvx_ota.const import CONF_CARRY_CALIB

    client = comfort_sensor(version=0x55)
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        stale = dt_util.utcnow().timestamp() - VERIFY_PENDING_MAX_AGE - 60
        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                CONF_CARRY_COMFORT: MINE.hex(),
                CONF_CARRY_CALIB: calibmod.dump(calibmod.parse(b"\x25" + client.coef)),
                CONF_VERIFY_PENDING: {"expected": 0x59, "unverified": False, "at": stale},
            },
        )
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert issue(hass, entry, NOT_CARRIED) is not None and issue(hass, entry, "calibration_not_carried") is not None
        assert CONF_CARRY_COMFORT not in entry.data and CONF_CARRY_CALIB not in entry.data
    finally:
        [c.stop() for c in ctx]
