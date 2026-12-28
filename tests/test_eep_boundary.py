"""A flash across the 5.7/5.8 EEPROM rewrite erases the sensor's settings and bindkey: both are carried over."""

import json
import logging
import struct
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from custom_components.pvvx_ota import config as cfg
from custom_components.pvvx_ota.const import DOMAIN
from custom_components.pvvx_ota.diagnostics import async_get_config_entry_diagnostics

from .fake_gatt import FakeClient
from .test_config import KEY, SAMPLE, UPDATE, fast_batch, issue, setup_cfg_entry  # noqa: F401
from .test_lifecycle import HW0, capture_verify, flash
from .translated import raises_key

OLD_KEY = bytes(range(1, 17))
REPLACED = "encryption_key_replaced"


def carried(store):
    """The key a flash carries across the EEPROM rewrite (memory only); None once the session is over."""
    return store.session.carry_key if store.session else None


def carry_active(store):
    return bool(store.session and store.session.carry_active)


def sensor(version=0x57, crypto=True, flash_to=0x59):
    """A sensor with settings that differ from the defaults it falls back to after an EEPROM erase."""
    client = FakeClient(cfg=bytes([0x55, version]) + HW0[2:])
    client.cfg = (
        client.cfg[:1]
        + bytes([version])
        + cfg.apply(client.cfg, {"adv_crypto": int(crypto)}, 0, frozenset({"adv_crypto"}))
    )
    client.bindkey = OLD_KEY if crypto else bytes(16)
    defaults = bytearray(HW0[2:])
    defaults[1] = 0  # flg2: smiley 0, encryption off
    defaults[4] = 50  # advertising interval
    client.eep_defaults = bytes(defaults)
    client.flash_to = flash_to
    return client


async def flash_and_verify(hass, entry):
    started, timer = capture_verify()
    with timer:
        await flash(hass)
    entity = hass.data["entity_components"]["update"].get_entity(UPDATE)
    return entity


async def test_boundary_flash_with_encryption_on_keeps_key_flag_and_settings(
    hass: HomeAssistant, enable_bluetooth, fast_batch, caplog
):
    caplog.set_level(logging.DEBUG)
    client = sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        entity = await flash_and_verify(hass, entry)
        assert client.cfg[1] == 0x59 and client.bindkey != OLD_KEY  # the sensor made up a new key
        assert client.cfg[2 + 4] == 50 and cfg.get(client.cfg, "adv_crypto") == 0  # and has defaults
        store = entry.runtime_data
        assert carried(store) == OLD_KEY  # in memory only
        await entity._async_verify_after_flash()
        assert client.bindkey == OLD_KEY and client.key_writes == 1
        assert cfg.get(client.cfg, "adv_crypto") == 1
        assert cfg.get(client.cfg, "adv_interval") == cfg.get(HW0, "adv_interval") == 16
        assert cfg.get(client.cfg, "smiley") == cfg.get(HW0, "smiley")
        assert issue(hass, entry, REPLACED) is None and issue(hass, entry, "settings_differ_after_flash") is None
        assert carried(store) is None and not carry_active(store)
        assert "pending_key" not in store.snapshot
        assert "carried over" in caplog.text
        for secret in (OLD_KEY.hex(), str(list(OLD_KEY)), repr(OLD_KEY)):
            assert secret not in caplog.text
            assert secret not in json.dumps(await async_get_config_entry_diagnostics(hass, entry), default=str)
            assert secret not in json.dumps(dict(entry.data), default=str)
            assert secret not in repr(hass.states.get(UPDATE).attributes)
    finally:
        [c.stop() for c in ctx]


async def test_boundary_flash_sets_the_clock_after_the_key_and_the_settings(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    from homeassistant.util import dt as dt_util

    from custom_components.pvvx_ota import clock as clk

    client = sensor()
    client.restart_on_write = True  # every write restarts the sensor: its clock is stale again
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        entity = await flash_and_verify(hass, entry)
        await entity._async_verify_after_flash()
        assert client.commands[-4:] == ["key", "cfg", "cfg", "clock"]  # key, flag, settings; the clock is the last step
        assert abs(int.from_bytes(client.time_writes[-1][1:5], "little") - clk.local_epoch(dt_util.now())) <= 5
        assert client.bindkey == OLD_KEY and cfg.get(client.cfg, "adv_interval") == 16
    finally:
        [c.stop() for c in ctx]


async def test_boundary_flash_without_settings_changes_sets_the_clock_in_the_key_connection(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = sensor()
    client.restart_on_write = True
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        entity = await flash_and_verify(hass, entry)
        store = entry.runtime_data
        store.snapshot["fields"] = {}  # nothing but the key to carry over
        store.snapshot.pop("block")
        before = len(calls)
        await entity._async_verify_after_flash()
        assert client.commands[-3:] == ["key", "cfg", "clock"]  # key, flag, then the clock
        assert len(calls) - before <= 2  # the version read and the key connection: no extra one for the clock
    finally:
        [c.stop() for c in ctx]


async def test_boundary_flash_carries_the_whole_block_over(hass: HomeAssistant, enable_bluetooth, fast_batch):
    """Settings the integration does not expose (latency, LCD refresh, flg3 with the advertising delay, event count) come back
    too; the hardware byte stays the new firmware's."""
    client = sensor()
    old = bytearray(client.cfg)
    old[4], old[5], old[9], old[10] = (
        0x05,
        0x02,
        0x40,
        0x22,
    )  # flg3 (delay nibble), event_adv_cnt, latency, LCD refresh step
    client.cfg = bytes(old)
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        entity = await flash_and_verify(hass, entry)
        assert client.cfg[9] != 0x40  # the erase put the defaults in
        hw_after = client.cfg[11]
        await entity._async_verify_after_flash()
        assert (client.cfg[4], client.cfg[5], client.cfg[9], client.cfg[10]) == (0x05, 0x02, 0x40, 0x22)
        assert client.cfg[11] == hw_after
        assert cfg.get(client.cfg, "adv_crypto") == 1 and client.bindkey == OLD_KEY
        assert issue(hass, entry, "settings_differ_after_flash") is None
    finally:
        [c.stop() for c in ctx]


def _block(version: int, **idx: int) -> bytes:
    b = bytearray(bytes([0x55, version]) + HW0[2:])
    for k, v in idx.items():
        b[int(k[1:])] = v
    return bytes(b)


def test_carry_block_between_5x_versions_copies_every_shared_byte():
    old = _block(0x57, i2=0x87, i3=0x18, i4=0x05, i5=0x02, i6=40, i7=4, i8=0xBF, i9=0x31, i10=0x22, i11=0x07)
    new = _block(0x59, i2=0x83, i3=0x00, i4=0x00, i5=0x01, i6=50, i7=2, i8=0xA9, i9=0x10, i10=0x31, i11=0x0E)
    out = b"\x55\x59" + cfg.carry_block(old, new)
    assert out[2] == 0x87 and out[4:11] == old[4:11]
    assert out[3] == 0x10  # flg2 from the old block, the encryption bit (0x08) from the new one
    assert out[11] == 0x0E  # the hardware byte is the new firmware's


def test_carry_block_from_4_8_keeps_the_new_flg3_and_event_count():
    old = _block(0x48, i4=0x00, i5=0x00, i9=0x31)
    new = _block(0x59, i4=0x00, i5=0x01, i9=0x10)
    out = b"\x55\x59" + cfg.carry_block(old, new)
    assert out[4:6] == new[4:6]  # reserved in 4.8: flg3 and event_adv_cnt stay the new defaults
    assert out[9] == 0x31


def test_carry_block_from_4_6_does_not_copy_the_offsets():
    old = _block(0x46, i4=0x0A, i5=0xF6)  # 4.6: temperature/humidity offsets live in bytes 4-5
    new = _block(0x59, i4=0x00, i5=0x01)
    assert (b"\x55\x59" + cfg.carry_block(old, new))[4:6] == new[4:6]


def test_carry_block_refuses_an_unverified_version():
    with pytest.raises(cfg.ConfigError):
        cfg.carry_block(_block(0x60), _block(0x59))


async def test_boundary_flash_with_encryption_off_restores_settings_and_never_reads_the_key(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = sensor(crypto=False)
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        entity = await flash_and_verify(hass, entry)
        await entity._async_verify_after_flash()
        assert client.key_reads == 0 and client.key_writes == 0
        assert cfg.get(client.cfg, "adv_crypto") == 0 and cfg.get(client.cfg, "adv_interval") == 16
        assert issue(hass, entry, REPLACED) is None and issue(hass, entry, "settings_differ_after_flash") is None
    finally:
        [c.stop() for c in ctx]


async def test_a_downgrade_across_the_boundary_is_carried_over_too(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = sensor(version=0x59, flash_to=0x57)
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x59)
    try:
        with patch("custom_components.pvvx_ota.update.PvvxUpdateEntity._latest_plan") as choose:
            from custom_components.pvvx_ota.firmware import Target

            choose.return_value = Target(0x57)
            entity = await flash_and_verify(hass, entry)
        await entity._async_verify_after_flash()
        assert client.bindkey == OLD_KEY and cfg.get(client.cfg, "adv_crypto") == 1
    finally:
        [c.stop() for c in ctx]


async def test_a_failed_write_back_leaves_encryption_off_and_raises_the_issue(
    hass: HomeAssistant, enable_bluetooth, fast_batch, caplog
):
    caplog.set_level(logging.DEBUG)
    client = sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        entity = await flash_and_verify(hass, entry)
        client.key_echo_wrong = True
        await entity._async_verify_after_flash()
        assert cfg.get(client.cfg, "adv_crypto") == 0
        found = issue(hass, entry, REPLACED)
        assert found and not found.is_fixable and found.translation_key == REPLACED
        assert cfg.get(client.cfg, "adv_interval") == 16  # the settings came back all the same
        assert carried(entry.runtime_data) is None
        assert OLD_KEY.hex() not in caplog.text
    finally:
        [c.stop() for c in ctx]


async def test_a_key_that_could_not_be_read_raises_the_issue(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        client.bindkey = bytes(16)  # the sensor answers "no key"
        entity = await flash_and_verify(hass, entry)
        await entity._async_verify_after_flash()
        assert issue(hass, entry, REPLACED) and cfg.get(client.cfg, "adv_crypto") == 0
    finally:
        [c.stop() for c in ctx]


async def test_a_restart_before_the_check_raises_the_issue_on_the_next_read(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        await flash_and_verify(hass, entry)
        store = entry.runtime_data
        store.clear_carry()  # Home Assistant restarted: the key in memory is gone
        assert issue(hass, entry, REPLACED) is None
        await store.async_refresh()
        assert issue(hass, entry, REPLACED)
        assert "pending_key" not in store.snapshot
        # ... and the check itself, had it still run, would do the same
        store._clear_issue(REPLACED)
        entity = hass.data["entity_components"]["update"].get_entity(UPDATE)
        await entity._async_verify_after_flash()
        assert client.key_writes == 0
    finally:
        [c.stop() for c in ctx]


async def test_the_flag_only_restore_is_not_offered_while_the_issue_is_open(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        entity = await flash_and_verify(hass, entry)
        client.key_echo_wrong = True
        await entity._async_verify_after_flash()
        assert issue(hass, entry, REPLACED)
        store = entry.runtime_data
        assert not store._crypto_lost()
        await store._restore_encryption(store.snapshot)
        assert cfg.get(client.cfg, "adv_crypto") == 0
    finally:
        [c.stop() for c in ctx]


async def test_a_flash_on_the_same_side_keeps_todays_behaviour(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = sensor(version=0x55, flash_to=0x59)  # the catalog image is 5.9: a crossing; use a same-side pair instead
    client.cfg = bytes([0x55, 0x58]) + client.cfg[2:]
    client.bindkey = OLD_KEY
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        entity = await flash_and_verify(hass, entry)
        assert client.bindkey == OLD_KEY  # the key survives a flash on the same side
        assert client.key_reads == 0 and carried(entry.runtime_data) is None
        assert "pending_key" not in entry.runtime_data.snapshot
        await entity._async_verify_after_flash()
        assert client.key_writes == 0 and cfg.get(client.cfg, "adv_crypto") == 1  # flag only, key untouched
        assert issue(hass, entry, REPLACED) is None
    finally:
        [c.stop() for c in ctx]


async def test_a_failed_flash_forgets_the_key(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = sensor()
    client.fail_status_at = 3
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        from homeassistant.exceptions import HomeAssistantError

        with patch("custom_components.pvvx_ota.flash_session.async_call_later"), pytest.raises(HomeAssistantError):
            await flash(hass)
        assert carried(entry.runtime_data) is None and not carry_active(entry.runtime_data)
    finally:
        [c.stop() for c in ctx]


async def test_keep_key_is_refused_while_the_issue_is_open_and_set_encryption_clears_it(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = FakeClient(cfg=SAMPLE)
    client.cfg = SAMPLE[:2] + cfg.apply(SAMPLE, {"adv_crypto": 0}, 10, frozenset({"adv_crypto"}))
    client.bindkey = bytes(range(9, 25))
    entry, calls, ctx = await setup_cfg_entry(hass, client)
    try:
        entry.runtime_data._issue(REPLACED)
        with raises_key("keep_key_after_key_replaced", ServiceValidationError):
            await hass.services.async_call(
                DOMAIN,
                "set_encryption",
                {"entity_id": UPDATE, "enable": True, "keep_key": True},
                blocking=True,
                return_response=True,
            )
        assert cfg.get(client.cfg, "adv_crypto") == 0 and issue(hass, entry, REPLACED)
        await hass.services.async_call(
            DOMAIN,
            "set_encryption",
            {"entity_id": UPDATE, "enable": True, "key": KEY},
            blocking=True,
            return_response=True,
        )
        assert issue(hass, entry, REPLACED) is None and client.bindkey.hex() == KEY
    finally:
        [c.stop() for c in ctx]


async def test_a_generated_key_clears_the_issue_too(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = FakeClient(cfg=SAMPLE)
    entry, calls, ctx = await setup_cfg_entry(hass, client)
    try:
        entry.runtime_data._issue(REPLACED)
        await hass.services.async_call(
            DOMAIN, "set_encryption", {"entity_id": UPDATE, "enable": True}, blocking=True, return_response=True
        )
        assert issue(hass, entry, REPLACED) is None
    finally:
        [c.stop() for c in ctx]


def test_the_boundary_helper():
    assert cfg.crosses_eep_boundary(0x57, 0x58) and cfg.crosses_eep_boundary(0x59, 0x55)
    assert not cfg.crosses_eep_boundary(0x55, 0x57) and not cfg.crosses_eep_boundary(0x58, 0x59)
    assert not cfg.crosses_eep_boundary(None, 0x59) and not cfg.crosses_eep_boundary(0x57, None)


async def test_flash_to_an_unverified_version_raises_the_issue_and_touches_nothing(
    hass: HomeAssistant, enable_bluetooth, fast_batch, caplog
):
    caplog.set_level(logging.INFO)
    from custom_components.pvvx_ota.firmware import Target

    client = sensor(version=0x59, flash_to=0x60)
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x59)
    try:
        with patch("custom_components.pvvx_ota.update.choose_target") as choose:
            choose.return_value = Target(0x60)
            entity = await flash_and_verify(hass, entry)
        assert "has verified" in caplog.text
        await entity._async_verify_after_flash()
        found = issue(hass, entry, "firmware_unverified")
        assert found and not found.is_fixable and found.translation_placeholders["version"] == "6.0"
        assert client.key_reads == 0 and client.key_writes == 0
        assert cfg.get(client.cfg, "adv_crypto") == 0  # the flag was not switched back on
        store = entry.runtime_data
        assert carried(store) is None and "pending_key" not in store.snapshot
        # a read on a verified version clears it (flashed back, or an integration update that verifies it)
        store.set_raw(bytes([0x55, 0x59]) + client.cfg[2:])
        assert issue(hass, entry, "firmware_unverified") is None
    finally:
        [c.stop() for c in ctx]


async def test_a_verified_flash_raises_no_unverified_issue(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        entity = await flash_and_verify(hass, entry)
        await entity._async_verify_after_flash()
        assert issue(hass, entry, "firmware_unverified") is None
    finally:
        [c.stop() for c in ctx]


CUSTOM_COEF = struct.pack("<IIhhIBB", 17500, 10000, -4500 + 150, -200, 0x12345678, 0x70, 1)  # +1.5 degC, -2 %RH


async def boundary_flash_with_coef(hass, client, coef=CUSTOM_COEF, **kw):
    client.coef = coef
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=kw.get("version", 0x57))
    entity = await flash_and_verify(hass, entry)
    return entry, ctx, entity


async def test_boundary_flash_carries_the_calibration_before_the_clock(
    hass: HomeAssistant, enable_bluetooth, fast_batch, caplog
):
    caplog.set_level(logging.INFO)  # the raw reply is only logged at DEBUG by ota.py
    client = sensor()
    client.restart_on_write = True
    entry, ctx, entity = await boundary_flash_with_coef(hass, client)
    try:
        assert client.coef == client.default_coef  # the flash reset them
        assert entry.runtime_data.session.carry_calib is not None
        await entity._async_verify_after_flash()
        assert client.coef == CUSTOM_COEF
        assert client.commands[-5:] == ["key", "cfg", "coef", "cfg", "clock"]
        assert entry.runtime_data.calib.temp_offset == 1.5 and entry.runtime_data.calib.humi_offset == -2.0
        assert entry.runtime_data.session is None or entry.runtime_data.session.carry_calib is None
        assert CUSTOM_COEF[:12].hex() not in caplog.text
        # only our own messages: on a busy machine asyncio's slow-task warning carries this test's name
        ours = [
            r for r in caplog.records if r.name.startswith("custom_components.pvvx_ota") and r.levelname == "WARNING"
        ]
        assert "calibration" not in " ".join(r.getMessage() for r in ours)
    finally:
        [c.stop() for c in ctx]


async def test_boundary_flash_carries_the_calibration_without_a_key_or_settings(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = sensor(crypto=False)
    client.restart_on_write = True
    entry, ctx, entity = await boundary_flash_with_coef(hass, client)
    try:
        entry.runtime_data.snapshot["fields"] = {}
        entry.runtime_data.snapshot.pop("block")
        await entity._async_verify_after_flash()
        assert client.coef == CUSTOM_COEF and client.commands[-2:] == ["coef", "clock"]
    finally:
        [c.stop() for c in ctx]


async def test_boundary_flash_skips_factory_coefficients(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = sensor()
    entry, ctx, entity = await boundary_flash_with_coef(hass, client, coef=FakeClient().coef)
    try:
        assert entry.runtime_data.session.carry_calib is None
        await entity._async_verify_after_flash()
        assert client.coef_writes == []
    finally:
        [c.stop() for c in ctx]


async def test_boundary_flash_to_firmware_below_4_8_skips_the_calibration(
    hass: HomeAssistant, enable_bluetooth, fast_batch, caplog
):
    from custom_components.pvvx_ota.firmware import Target

    caplog.set_level(logging.INFO)
    client = sensor(version=0x59, flash_to=0x47)
    client.coef = CUSTOM_COEF
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x59)
    try:
        with patch("custom_components.pvvx_ota.update.PvvxUpdateEntity._latest_plan") as choose:
            choose.return_value = Target(0x47)
            entity = await flash_and_verify(hass, entry)
        await entity._async_verify_after_flash()
        assert client.coef_writes == [] and "not carried over" in caplog.text
    finally:
        [c.stop() for c in ctx]


async def test_a_calibration_the_sensor_does_not_keep_logs_a_warning(
    hass: HomeAssistant, enable_bluetooth, fast_batch, caplog
):
    client = sensor()
    entry, ctx, entity = await boundary_flash_with_coef(hass, client)
    try:
        client.coef_ignore_writes = True
        await entity._async_verify_after_flash()
        assert "did not keep the calibration" in caplog.text
        assert len(client.coef_writes) == 1
        assert cfg.get(client.cfg, "adv_interval") == 16  # the rest still came back
    finally:
        [c.stop() for c in ctx]


async def test_a_same_side_flash_leaves_the_calibration_alone(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = sensor(version=0x58, flash_to=0x59)
    entry, ctx, entity = await boundary_flash_with_coef(hass, client, version=0x58)
    try:
        assert entry.runtime_data.session.carry_calib is None
        await entity._async_verify_after_flash()
        assert client.coef == CUSTOM_COEF and client.coef_writes == []
    finally:
        [c.stop() for c in ctx]


async def _encryption_call(hass, **data):
    return await hass.services.async_call(
        DOMAIN, "set_encryption", {"entity_id": UPDATE, "enable": True, **data}, blocking=True, return_response=True
    )


async def test_enable_without_key_is_refused_when_encryption_is_on(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = FakeClient(cfg=SAMPLE)
    client.cfg = SAMPLE[:2] + cfg.apply(SAMPLE, {"adv_crypto": 1}, 10, frozenset({"adv_crypto"}))
    client.bindkey = OLD_KEY
    entry, calls, ctx = await setup_cfg_entry(hass, client)
    try:
        before, writes = client.cfg, len(client.cfg_writes)
        with raises_key("key_replace_refused", ServiceValidationError):
            await _encryption_call(hass)
        assert client.key_writes == 0 and len(client.cfg_writes) == writes and client.cfg == before
        assert client.bindkey == OLD_KEY
        res = await _encryption_call(hass, keep_key=True)  # the flag only, as before
        assert client.key_writes == 0 and "bindkey" not in res[UPDATE] and client.bindkey == OLD_KEY
        res = await _encryption_call(hass, key=KEY)  # an explicit key is written
        assert client.bindkey.hex() == KEY and res[UPDATE]["bindkey"] == KEY
    finally:
        [c.stop() for c in ctx]


async def test_enable_without_key_generates_one_when_encryption_is_off(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = FakeClient(cfg=SAMPLE)
    client.cfg = SAMPLE[:2] + cfg.apply(SAMPLE, {"adv_crypto": 0}, 10, frozenset({"adv_crypto"}))
    entry, calls, ctx = await setup_cfg_entry(hass, client)
    try:
        res = await _encryption_call(hass)
        assert cfg.get(client.cfg, "adv_crypto") == 1 and client.bindkey.hex() == res[UPDATE]["bindkey"]
    finally:
        [c.stop() for c in ctx]


STEP = 16_000_000 + 1234  # a slow clock the drift correction has found


async def step_flash(hass, client, step=STEP, services=None, last_set=0, **kw):
    """A boundary flash of a sensor whose clock tick step was corrected (a board with time adjust unless ``last_set`` is None)."""
    client.last_set = last_set
    client.tick_step = step
    client.services = services
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=kw.get("version", 0x57))
    entity = await flash_and_verify(hass, entry)
    return entry, ctx, entity


async def test_boundary_flash_carries_the_tick_step_before_the_clock(
    hass: HomeAssistant, enable_bluetooth, fast_batch, caplog
):
    from custom_components.pvvx_ota.const import CONF_CARRY_STEP

    caplog.set_level(logging.INFO)
    client = sensor()
    client.restart_on_write = True
    entry, ctx, entity = await step_flash(hass, client)
    try:
        assert client.tick_step == 16_000_000  # the flash reset it
        assert entry.runtime_data.session.carry_step == STEP and entry.data[CONF_CARRY_STEP] == STEP
        await entity._async_verify_after_flash()
        assert client.tick_step == STEP
        assert client.commands[-3:] == ["cfg", "step", "clock"]  # after the settings, before the clock
        assert f"tick step carried over: {STEP}" in caplog.text
        assert CONF_CARRY_STEP not in entry.data
        assert entry.runtime_data.session is None or entry.runtime_data.session.carry_step is None
    finally:
        [c.stop() for c in ctx]


async def test_a_flash_that_does_not_cross_the_boundary_leaves_the_tick_step_alone(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = sensor(version=0x58, flash_to=0x59)
    entry, ctx, entity = await step_flash(hass, client, version=0x58)
    try:
        assert entry.runtime_data.session.carry_step is None
        await entity._async_verify_after_flash()
        assert client.tick_step == STEP and "step" not in client.commands
    finally:
        [c.stop() for c in ctx]


async def test_a_nominal_tick_step_is_not_carried(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = sensor()
    entry, ctx, entity = await step_flash(hass, client, step=16_000_000)
    try:
        assert entry.runtime_data.session.carry_step is None
        await entity._async_verify_after_flash()
        assert "step" not in client.commands
    finally:
        [c.stop() for c in ctx]


async def test_a_board_without_time_adjust_carries_no_tick_step(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = sensor()
    entry, ctx, entity = await step_flash(hass, client, last_set=None)
    try:
        assert entry.runtime_data.session.carry_step is None
        assert not any(c[:1] == b"\x24" for c in client.step_commands)
        await entity._async_verify_after_flash()
        assert "step" not in client.commands
    finally:
        [c.stop() for c in ctx]


async def test_a_tick_step_the_sensor_does_not_keep_logs_a_warning_without_a_retry(
    hass: HomeAssistant, enable_bluetooth, fast_batch, caplog
):
    client = sensor()
    entry, ctx, entity = await step_flash(hass, client)
    try:
        client.step_ignored = True
        await entity._async_verify_after_flash()
        assert "did not keep the clock tick step" in caplog.text
        assert sum(1 for c in client.step_commands if len(c) == 3) == 1
        assert cfg.get(client.cfg, "adv_interval") == 16  # the rest still came back
    finally:
        [c.stop() for c in ctx]


async def test_a_tick_step_that_cannot_be_read_does_not_stop_the_flash(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = sensor()
    client.step_no_reply = True
    entry, ctx, entity = await step_flash(hass, client)
    try:
        assert entry.runtime_data.session.carry_step is None
        client.step_no_reply = False
        await entity._async_verify_after_flash()
        assert cfg.get(client.cfg, "adv_interval") == 16 and "step" not in client.commands
    finally:
        [c.stop() for c in ctx]
