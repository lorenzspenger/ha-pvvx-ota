"""Offsets that firmware 4.2-4.6 keeps in the configuration block are not carried over: the dialog and a repair say so."""

from unittest.mock import patch

from homeassistant.components.update import DATA_COMPONENT
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.pvvx_ota import ISSUE_KEYS
from custom_components.pvvx_ota import config as cfg
from custom_components.pvvx_ota.const import CONF_VERIFY_PENDING, DOMAIN

from .fake_gatt import FakeClient
from .test_config import SAMPLE, fast_batch, issue, setup_cfg_entry  # noqa: F401
from .test_eep_boundary import flash_and_verify
from .test_lifecycle import HW0
from .waits import settle, wait_until

NOT_CARRIED = "calibration_not_carried"


def old_block(version=0x45, temp=3, humi=-20):
    block = bytearray(bytes([0x55, version]) + HW0[2:])
    block[4], block[5] = temp & 0xFF, humi & 0xFF
    return bytes(block)


def test_block_offsets_of_4_2_to_4_6_only():
    assert cfg.block_offsets(old_block()) == (0.3, -2.0)
    assert cfg.block_offsets(old_block(0x42, 0, 0)) is None  # zero: nothing to lose
    assert cfg.block_offsets(old_block(0x47)) is None  # 4.7 on: the bytes are reserved
    assert (
        cfg.block_offsets(old_block(0x41)) is None and cfg.block_offsets(old_block(0x20)) is None
    )  # unverified layout
    assert cfg.block_offsets(SAMPLE) is None and cfg.block_offsets(None) is None and cfg.block_offsets(b"\x55") is None


def test_the_repair_issue_is_a_known_key():
    assert NOT_CARRIED in ISSUE_KEYS


async def test_the_dialog_names_offsets_that_are_not_carried(hass: HomeAssistant, enable_bluetooth):
    entry, calls, ctx = await setup_cfg_entry(hass, FakeClient(cfg=old_block()), hw=0, version=0x45)
    try:
        entity = hass.data[DATA_COMPONENT].get_entity("update.atc_000001")
        line = "temperature +0.3 °C, humidity -2.0 %) are not carried over"
        assert line in await entity.async_release_notes()
        assert line in (entity.release_summary or "")
        assert "temperature/humidity calibration" not in await entity.async_release_notes()  # no write-back promise
    finally:
        [c.stop() for c in ctx]


async def test_no_offsets_no_warning(hass: HomeAssistant, enable_bluetooth):
    entry, calls, ctx = await setup_cfg_entry(hass, FakeClient(cfg=old_block(temp=0, humi=0)), hw=0, version=0x45)
    try:
        entity = hass.data[DATA_COMPONENT].get_entity("update.atc_000001")
        assert "not carried over" not in await entity.async_release_notes()
    finally:
        [c.stop() for c in ctx]


async def test_from_4_8_on_the_calibration_is_still_promised(hass: HomeAssistant, enable_bluetooth):
    entry, calls, ctx = await setup_cfg_entry(hass, FakeClient(cfg=old_block(0x57)), hw=0, version=0x57)
    try:
        entity = hass.data[DATA_COMPONENT].get_entity("update.atc_000001")
        assert "the temperature/humidity calibration" in await entity.async_release_notes()
    finally:
        [c.stop() for c in ctx]


async def test_a_flash_from_4_5_raises_the_issue_which_clears_when_ignored(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = FakeClient(cfg=old_block())
    client.flash_to = 0x59
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x45)
    try:
        entity = await flash_and_verify(hass, entry)
        await entity._async_verify_after_flash()
        found = issue(hass, entry, NOT_CARRIED)
        assert found is not None and not found.is_fixable
        assert found.translation_key == "calibration_not_carried_old_firmware"
        assert found.translation_placeholders["temperature"] == "+0.3"
        assert found.translation_placeholders["humidity"] == "-2.0"
        ir.async_ignore_issue(hass, DOMAIN, f"{NOT_CARRIED}_{entry.entry_id}", True)
        await hass.async_block_till_done()
        assert issue(hass, entry, NOT_CARRIED) is None
    finally:
        [c.stop() for c in ctx]


async def test_a_flash_to_4_7_has_its_own_text_and_no_reload(hass: HomeAssistant, enable_bluetooth):
    entry, calls, ctx = await setup_cfg_entry(hass, FakeClient(cfg=old_block()), hw=0, version=0x45)
    try:
        store = entry.runtime_data
        store.take_snapshot()
        store.raw = bytes([0x55, 0x47]) + HW0[2:]
        with patch.object(hass.config_entries, "async_schedule_reload") as reload:
            store.set_raw(store.raw)
            await store.async_after_flash()
        assert issue(hass, entry, NOT_CARRIED).translation_key == "calibration_not_carried_old_firmware_47"
        reload.assert_not_called()  # no offset numbers on either side of 4.7
    finally:
        [c.stop() for c in ctx]


async def test_crossing_4_8_reloads_so_the_offset_numbers_appear(hass: HomeAssistant, enable_bluetooth):
    entry, calls, ctx = await setup_cfg_entry(hass, FakeClient(cfg=old_block()), hw=0, version=0x45)
    try:
        store = entry.runtime_data
        with patch.object(hass.config_entries, "async_schedule_reload") as reload:
            store.set_raw(bytes([0x55, 0x59]) + HW0[2:])
            reload.assert_called_once_with(entry.entry_id)  # idle: at once
            reload.reset_mock()
            store.set_raw(bytes([0x55, 0x45]) + HW0[2:])  # and back below 4.8
            reload.assert_called_once_with(entry.entry_id)
            reload.reset_mock()
            store.set_raw(bytes([0x55, 0x46]) + HW0[2:])  # same side: nothing
            reload.assert_not_called()
    finally:
        [c.stop() for c in ctx]


async def test_the_summary_leads_with_the_offsets_and_stays_short(hass: HomeAssistant, enable_bluetooth):
    entry, calls, ctx = await setup_cfg_entry(hass, FakeClient(cfg=old_block()), hw=0, version=0x45)
    try:
        entity = hass.data[DATA_COMPONENT].get_entity("update.atc_000001")
        summary = entity.release_summary
        assert summary.startswith("Calibration offsets (temperature +0.3") and len(summary) <= 255
    finally:
        [c.stop() for c in ctx]


async def test_the_reload_waits_for_a_pending_check_after_a_restart(hass: HomeAssistant, enable_bluetooth):
    entry, calls, ctx = await setup_cfg_entry(hass, FakeClient(cfg=old_block()), hw=0, version=0x45)
    try:
        store = entry.runtime_data
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_VERIFY_PENDING: {"state": "unconfirmed", "expected": 0x59}}
        )
        assert store.session is None and store.reload_busy
        with (
            patch("custom_components.pvvx_ota.store.RELOAD_RECHECK", 0),  # look again on every loop turn
            patch.object(hass.config_entries, "async_schedule_reload") as reload,
        ):
            store.set_raw(bytes([0x55, 0x59]) + HW0[2:])
            await settle()
            reload.assert_not_called()  # the resumed check still has work to do
            store.clear_verify_marker()
            await wait_until(lambda: reload.called)
            reload.assert_called_once_with(entry.entry_id)
    finally:
        [c.stop() for c in ctx]
