"""Gaps the 2026-11-28 review listed under "Test coverage of the reviewed paths" that no other test file covers:
a flash while the post-flash check is running (B1), a timeout on the end-marker write (R1) and the key write-back
(R2). R1 and R2 are open: their tests are marked ``xfail`` and show the expected behaviour."""

import asyncio
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.pvvx_ota import config as cfg
from custom_components.pvvx_ota import store as store_mod
from custom_components.pvvx_ota.const import CONF_VERIFY_PENDING
from custom_components.pvvx_ota.ota import OtaError
from custom_components.pvvx_ota.store import ConfigStore

from .test_config import fast_batch, issue, setup_cfg_entry  # noqa: F401
from .test_eep_boundary import OLD_KEY, REPLACED, carried, sensor
from .test_lifecycle import flash
from .test_verify_in_progress import entity_of, flashed, gated_read, start_check
from .test_verify_resume import capture_timers

# -- B1: a second install while the check of the first one is running -------------------------------------------


async def test_a_flash_is_refused_while_the_check_of_the_one_before_is_running(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = sensor()  # V5.7, encryption on: the flash crosses the EEPROM rewrite, the key is carried
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        start = await flashed(hass, entry)
        store = entry.runtime_data
        snapshot = dict(store.snapshot)
        gate, read = gated_read(entity_of(hass))
        with read:
            task = await start_check(entry, start)
            await asyncio.sleep(0.05)  # the check is in its version read
            assert not task.done()
            session, writes = store.session, len(client.writes)
            with pytest.raises(ServiceValidationError, match="still pending"):
                await flash(hass)
            assert len(client.writes) == writes  # no connection was opened for it
            assert store.session is session and carried(store) == OLD_KEY and store.snapshot == snapshot
            assert CONF_VERIFY_PENDING in entry.data and not task.done()
            gate.set()
            await asyncio.wait({task}, timeout=2)
        assert client.bindkey == OLD_KEY and cfg.get(client.cfg, "adv_crypto") == 1  # the first flash's work ran
    finally:
        [c.stop() for c in ctx]


# -- R1: the end-marker write times out ----------------------------------------------------------------------------


@pytest.mark.xfail(
    reason="R1: an OtaTimeout on the end-marker write is re-raised as a plain failure (ota._end_transfer), so the marker "
    "is cleared, the session ended and the carried key dropped although the sensor may have applied the image",
    strict=True,
)
async def test_a_timeout_on_the_end_marker_write_is_an_unconfirmed_flash(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        original = client.write_gatt_char

        async def write(char, data, response=False):
            await original(char, data, response=response)
            if client.marker_sent:  # the marker went out, but the proxy never confirmed it
                raise TimeoutError

        client.write_gatt_char = write
        started, timer = capture_timers()
        with timer, pytest.raises(HomeAssistantError, match="may or may not"):
            await flash(hass)
        store = entry.runtime_data
        assert client.marker_sent
        assert carried(store) == OLD_KEY  # the key stays for the check
        assert CONF_VERIFY_PENDING in entry.data and len(started) == 1
        assert store.snapshot and store.snapshot["crypto"] == 1
    finally:
        [c.stop() for c in ctx]


# -- R2: the carried key gets one attempt, a half-done write-back is "key replaced" --------------------------------


async def boundary_flash(hass):
    client = sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    started, timer = capture_timers()
    with timer:
        await flash(hass)
        await hass.async_block_till_done()
    return client, entry, ctx, entity_of(hass)


@pytest.mark.xfail(
    reason="R2: take_carry_key() removes the key before the attempt and _write_back_key tries once, so one failed "
    "connect loses the key for good",
    strict=True,
)
async def test_a_failed_connect_of_the_key_write_back_is_retried(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client, entry, ctx, entity = await boundary_flash(hass)
    try:
        real = ConfigStore._session
        calls: list[int] = []

        def session(self):
            calls.append(1)
            if len(calls) == 1:
                raise OtaError("connect failed")  # the write-back's first connection
            return real(self)

        with patch.object(ConfigStore, "_session", session):
            await entity._async_verify_after_flash()
        assert client.bindkey == OLD_KEY and cfg.get(client.cfg, "adv_crypto") == 1
        assert issue(hass, entry, REPLACED) is None
    finally:
        [c.stop() for c in ctx]


@pytest.mark.xfail(
    reason="R2: when the key was accepted and only the flag write failed, encryption_key_replaced is raised (and blocks "
    "the flag-only restore) instead of encryption_restore_failed",
    strict=True,
)
async def test_a_key_that_was_accepted_with_a_failed_flag_write_is_not_reported_as_replaced(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client, entry, ctx, entity = await boundary_flash(hass)
    try:

        async def refuse(*args, **kwargs):
            raise OtaError("settings write failed")

        with patch.object(store_mod, "write_cfg", refuse):
            await entity._async_verify_after_flash()
        assert client.bindkey == OLD_KEY  # the sensor holds the right key
        assert cfg.get(client.cfg, "adv_crypto") == 0
        assert issue(hass, entry, REPLACED) is None
        assert issue(hass, entry, "encryption_restore_failed")
    finally:
        [c.stop() for c in ctx]
