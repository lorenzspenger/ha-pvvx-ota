"""The post-flash work across the 5.7/5.8 boundary: one connection (N2), one quiet period (N4), no stale pending key (N8), the
coefficients over a restart (B2) and the key written back whatever the option says (B3)."""

import asyncio
import json
import logging
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components.pvvx_ota import calib as calibmod
from custom_components.pvvx_ota import config as cfg
from custom_components.pvvx_ota.const import (
    CONF_AUTO_RESTORE_ENCRYPTION,
    CONF_CARRY_CALIB,
    CONF_LOST_CALIB,
    CONF_VERIFY_PENDING,
    VERIFY_PENDING_MAX_AGE,
)
from custom_components.pvvx_ota.diagnostics import async_get_config_entry_diagnostics
from custom_components.pvvx_ota.ota import OtaError

from .fake_gatt import FakeClient
from .test_config import UPDATE, fast_batch, issue, setup_cfg_entry  # noqa: F401
from .test_eep_boundary import CUSTOM_COEF, OLD_KEY, REPLACED, boundary_flash_with_coef, flash_and_verify, sensor
from .test_lifecycle import flash
from .test_store_flash_edges import fail_coef_commands
from .test_verify_resume import capture_timers, flash_then_restart, run_resumed

NOT_CARRIED = "calibration_not_carried"
STORE = "custom_components.pvvx_ota.store"


def secrets_absent(*texts: str) -> None:
    for secret in (OLD_KEY.hex(), str(list(OLD_KEY)), repr(OLD_KEY)):
        for text in texts:
            assert secret not in text


# -- N2: one connection after the version read -------------------------------------------------------------


async def test_the_post_flash_work_uses_one_connection_after_the_version_read(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = sensor()
    client.restart_on_write = True
    client.coef = CUSTOM_COEF
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        entity = await flash_and_verify(hass, entry)
        before = len(calls)
        await entity._async_verify_after_flash()
        assert len(calls) - before == 2  # the version read, then everything else in one connection
        assert client.commands[-5:] == ["key", "cfg", "coef", "cfg", "clock"]
        assert client.bindkey == OLD_KEY and client.coef == CUSTOM_COEF and cfg.get(client.cfg, "adv_interval") == 16
        assert cfg.get(client.cfg, "adv_crypto") == 1
    finally:
        [c.stop() for c in ctx]


async def test_a_connection_that_fails_is_repeated_for_what_is_missing_only(
    hass: HomeAssistant, enable_bluetooth, fast_batch, monkeypatch
):
    client = sensor()
    client.coef = CUSTOM_COEF
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        entity = await flash_and_verify(hass, entry)
        state = {"on": True}
        fail_coef_commands(monkeypatch, state)  # the coefficients fail in the first connection only

        real = entry.runtime_data._carry_calib_step

        async def heal(*a, **k):
            await real(*a, **k)
            state["on"] = False

        monkeypatch.setattr(entry.runtime_data, "_carry_calib_step", heal)
        before = len(calls)
        await entity._async_verify_after_flash()
        assert len(calls) - before == 3  # version read, the work, the retry
        assert client.key_writes == 1 and client.coef == CUSTOM_COEF  # the key was not written twice
        assert issue(hass, entry, NOT_CARRIED) is None
    finally:
        [c.stop() for c in ctx]


# -- N4: one quiet period, honoured by every connection -------------------------------------------------------


@pytest.fixture
def waits(monkeypatch):
    """Record the long sleeps (the quiet wait) and skip them."""
    monkeypatch.setattr(f"{STORE}.POST_FLASH_QUIET", 30)
    recorded: list[float] = []
    real_sleep = asyncio.sleep

    async def fake_sleep(seconds, *args):
        if seconds > 1:
            recorded.append(seconds)
            return
        await real_sleep(seconds, *args)

    monkeypatch.setattr(f"{STORE}.asyncio.sleep", fake_sleep)
    return recorded


async def test_the_session_and_the_reboot_share_one_quiet_period(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = FakeClient(cfg=sensor().cfg)
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0)
    try:
        store = entry.runtime_data
        session = store.open_session()
        assert not hasattr(session, "quiet_until")
        session.start_quiet(20)
        assert 15 < store.quiet_left() <= 20
        store.start_quiet(0)
        assert store.quiet_left() == 0
    finally:
        [c.stop() for c in ctx]


async def test_refresh_waits_out_the_quiet_period(hass: HomeAssistant, enable_bluetooth, fast_batch, waits):
    client = FakeClient(cfg=sensor().cfg)
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0)
    try:
        store = entry.runtime_data
        store.start_quiet(12)
        before = len(calls)
        await store.async_refresh()
        assert len(waits) == 1 and 10 < waits[0] <= 12 and len(calls) == before + 1  # waited, then read: not refused
        store.start_quiet(3600)
        waits.clear()
        await store.async_refresh()
        assert waits == [30]  # bounded
    finally:
        [c.stop() for c in ctx]


async def test_a_settings_write_waits_out_the_quiet_period(hass: HomeAssistant, enable_bluetooth, fast_batch, waits):
    client = FakeClient(cfg=sensor().cfg)
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0)
    try:
        store = entry.runtime_data
        store.start_quiet(12)
        await store.async_request({"adv_interval": 20})
        assert len(waits) == 1 and 10 < waits[0] <= 12
        assert cfg.get(client.cfg, "adv_interval") == 20
    finally:
        [c.stop() for c in ctx]


async def test_the_first_read_waits_out_the_quiet_period(hass: HomeAssistant, enable_bluetooth, fast_batch, waits):
    client = FakeClient(cfg=sensor().cfg)
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0)
    try:
        store = entry.runtime_data
        store.start_quiet(7)
        await store.async_initial_read()
        assert len(waits) == 1 and 5 < waits[0] <= 7
    finally:
        [c.stop() for c in ctx]


async def test_no_quiet_period_no_wait(hass: HomeAssistant, enable_bluetooth, fast_batch, waits):
    client = FakeClient(cfg=sensor().cfg)
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0)
    try:
        await entry.runtime_data.async_refresh()
        assert waits == []
    finally:
        [c.stop() for c in ctx]


# -- N8: a flash that failed before the end marker leaves no pending key -------------------------------------------


async def test_a_flash_that_fails_before_the_end_marker_drops_the_pending_key(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = sensor()
    client.coef = CUSTOM_COEF
    client.fail_status_at = 3
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        with patch("custom_components.pvvx_ota.flash_session.async_call_later"), pytest.raises(HomeAssistantError):
            await flash(hass)
        store = entry.runtime_data
        assert "pending_key" not in (store.snapshot or {})
        assert CONF_CARRY_CALIB not in entry.data  # the coefficients kept for the flash go with it
        assert store.session is None
        assert issue(hass, entry, REPLACED) is None
    finally:
        [c.stop() for c in ctx]


async def test_a_flash_that_reaches_the_end_marker_keeps_the_pending_key_until_the_check(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        entity = await flash_and_verify(hass, entry)
        assert entry.runtime_data.snapshot.get("pending_key") is True
        await entity._async_verify_after_flash()
        assert "pending_key" not in entry.runtime_data.snapshot
    finally:
        [c.stop() for c in ctx]


# -- B2: the coefficients survive a restart in the window ---------------------------------------------------------


async def test_the_coefficients_are_kept_in_the_entry_while_the_check_is_outstanding(
    hass: HomeAssistant, enable_bluetooth, fast_batch, caplog
):
    caplog.set_level(logging.DEBUG)
    client = sensor()
    entry, ctx, entity = await boundary_flash_with_coef(hass, client)
    try:
        stored = entry.data[CONF_CARRY_CALIB]
        assert calibmod.load(stored).raw == CUSTOM_COEF[:12]
        assert CONF_VERIFY_PENDING in entry.data
        secrets_absent(
            json.dumps(dict(entry.data), default=str),
            caplog.text,
            json.dumps(await async_get_config_entry_diagnostics(hass, entry), default=str),
        )
        await entity._async_verify_after_flash()
        assert CONF_CARRY_CALIB not in entry.data  # written: removed
    finally:
        [c.stop() for c in ctx]


async def test_the_coefficients_are_written_back_after_a_restart_and_removed_from_the_entry(
    hass: HomeAssistant, enable_bluetooth, fast_batch, caplog
):
    caplog.set_level(logging.DEBUG)
    client = sensor()
    client.coef = CUSTOM_COEF
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        started, resumed = await flash_then_restart(hass, entry)
        assert client.coef == client.default_coef  # the flash reset them
        assert (
            CONF_CARRY_CALIB in entry.data and entry.runtime_data.session.carry_calib is None
        )  # only the entry has them
        await run_resumed(hass, entry, resumed)
        assert client.coef == CUSTOM_COEF  # written back by the resumed check
        assert CONF_CARRY_CALIB not in entry.data and CONF_VERIFY_PENDING not in entry.data
        assert issue(hass, entry, NOT_CARRIED) is None
        assert issue(hass, entry, REPLACED)  # the key is memory only: it did not survive
        assert cfg.get(client.cfg, "adv_interval") == 16  # the settings came back
        secrets_absent(caplog.text, json.dumps(dict(entry.data), default=str))
    finally:
        [c.stop() for c in ctx]


async def test_coefficients_that_cannot_be_written_after_a_restart_raise_a_repair_issue(
    hass: HomeAssistant, enable_bluetooth, fast_batch, monkeypatch, caplog
):
    client = sensor()
    client.coef = CUSTOM_COEF
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        started, resumed = await flash_then_restart(hass, entry)
        fail_coef_commands(monkeypatch, {"on": True})
        await run_resumed(hass, entry, resumed)
        found = issue(hass, entry, NOT_CARRIED)
        # Submit writes the saved offsets; a fixable issue has its own text (fix flow only, hassfest)
        assert found and found.is_fixable and found.translation_key == f"{NOT_CARRIED}_fixable"
        assert found.translation_placeholders["temperature"] and found.translation_placeholders["humidity"]
        assert client.coef == client.default_coef
        assert CONF_CARRY_CALIB not in entry.data  # given up: removed
        assert entry.data[CONF_LOST_CALIB]  # ... but the offsets stay until written or dismissed
        assert "calibration could not be carried" in caplog.text
    finally:
        [c.stop() for c in ctx]


async def test_a_different_chip_type_is_reported_as_not_carried(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = sensor()
    client.default_coef = CUSTOM_COEF[:-1] + bytes([2])
    entry, ctx, entity = await boundary_flash_with_coef(hass, client)
    try:
        await entity._async_verify_after_flash()
        assert issue(hass, entry, NOT_CARRIED) and CONF_CARRY_CALIB not in entry.data
    finally:
        [c.stop() for c in ctx]


async def test_setting_an_offset_clears_the_calibration_issue(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = sensor()
    client.default_coef = CUSTOM_COEF[:-1] + bytes([2])
    entry, ctx, entity = await boundary_flash_with_coef(hass, client)
    try:
        await entity._async_verify_after_flash()
        assert issue(hass, entry, NOT_CARRIED)
        client.coef = CUSTOM_COEF  # a chip type the table knows
        await entry.runtime_data.async_set_calibration(temp_offset=0.5)
        assert issue(hass, entry, NOT_CARRIED) is None
    finally:
        [c.stop() for c in ctx]


async def test_a_stale_marker_with_coefficients_raises_the_issue_and_drops_them(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = sensor(version=0x55)
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        stale = dt_util.utcnow().timestamp() - VERIFY_PENDING_MAX_AGE - 60
        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                CONF_VERIFY_PENDING: {"expected": 0x59, "unverified": False, "at": stale},
                CONF_CARRY_CALIB: calibmod.dump(calibmod.parse(bytes([0x25]) + CUSTOM_COEF)),
            },
        )
        resumed, timer = capture_timers()
        with timer:
            assert await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
        assert resumed == [] and CONF_CARRY_CALIB not in entry.data and CONF_VERIFY_PENDING not in entry.data
        assert issue(hass, entry, NOT_CARRIED)
    finally:
        [c.stop() for c in ctx]


def test_the_coefficients_round_trip_and_garbage_is_refused():
    coef = calibmod.parse(bytes([0x25]) + CUSTOM_COEF)
    assert calibmod.load(calibmod.dump(coef)) == coef
    assert calibmod.load(None) is None and calibmod.load("x") is None
    assert calibmod.load({"coef": "00", "sensor_id": 1, "sensor_type": 1}) is None
    assert calibmod.load({"coef": "zz" * 12, "sensor_id": 1, "sensor_type": 1}) is None
    assert calibmod.load({"coef": "00" * 12, "sensor_id": -1, "sensor_type": 1}) is None
    assert calibmod.load({"coef": "00" * 12}) is None


# -- B3: the key is written back whatever the option says --------------------------------------------------------------


async def test_with_the_option_off_the_key_is_written_back_and_the_flag_stays_off(
    hass: HomeAssistant, enable_bluetooth, fast_batch, caplog
):
    caplog.set_level(logging.DEBUG)
    client = sensor()
    entry, calls, ctx = await setup_cfg_entry(
        hass, client, hw=0, version=0x57, options={CONF_AUTO_RESTORE_ENCRYPTION: False}
    )
    try:
        entity = await flash_and_verify(hass, entry)
        assert client.bindkey != OLD_KEY
        await entity._async_verify_after_flash()
        assert client.bindkey == OLD_KEY and client.key_writes == 1
        assert cfg.get(client.cfg, "adv_crypto") == 0  # the flag was left alone
        assert issue(hass, entry, REPLACED) is None and issue(hass, entry, "encryption_restore_failed") is None
        assert cfg.get(client.cfg, "adv_interval") == 16  # the settings came back as usual
        secrets_absent(
            caplog.text,
            json.dumps(dict(entry.data), default=str),
            json.dumps(await async_get_config_entry_diagnostics(hass, entry), default=str),
            repr(hass.states.get(UPDATE).attributes),
        )
        assert all(OLD_KEY.hex() not in repr(i) for i in ir.async_get(hass).issues.values())
    finally:
        [c.stop() for c in ctx]


def test_the_option_text_names_the_key_and_the_flag():
    from pathlib import Path

    pkg = Path(__file__).parent.parent / "custom_components" / "pvvx_ota"
    for path in ("strings.json", "translations/en.json", "translations/de.json"):
        text = json.loads((pkg / path).read_text())["options"]["step"]["init"]["data_description"][
            "auto_restore_encryption"
        ]
        assert "key" in text.lower() or "schlüssel" in text.lower()
        assert "flag" in text.lower()


async def test_a_key_that_is_not_accepted_with_the_option_off_raises_the_replaced_issue(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = sensor()
    entry, calls, ctx = await setup_cfg_entry(
        hass, client, hw=0, version=0x57, options={CONF_AUTO_RESTORE_ENCRYPTION: False}
    )
    try:
        entity = await flash_and_verify(hass, entry)
        client.key_echo_wrong = True
        await entity._async_verify_after_flash()
        assert issue(hass, entry, REPLACED) and cfg.get(client.cfg, "adv_crypto") == 0
    finally:
        [c.stop() for c in ctx]


async def test_a_refused_link_for_every_attempt_is_reported_once(
    hass: HomeAssistant, enable_bluetooth, fast_batch, caplog
):
    client = sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        entity = await flash_and_verify(hass, entry)
        store = entry.runtime_data
        state = {"n": 0}

        def broken(wait_for_flash=False):
            state["n"] += 1
            raise OtaError("link refused")

        with patch.object(store, "_session", broken):
            await entity._async_verify_after_flash()
        assert state["n"] == 3  # 1 + the retries
        assert issue(hass, entry, REPLACED)
    finally:
        [c.stop() for c in ctx]
