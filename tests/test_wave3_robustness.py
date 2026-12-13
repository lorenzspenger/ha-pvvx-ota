"""Wave 3 robustness: a raising cleanup cannot leave the flashing flag set, background tasks belong to the entry, an unexpected
error after a flash is not silent, a failed reset leaves no unsettled snapshot, and state attributes are free of side effects."""

import asyncio
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir

from custom_components.pvvx_ota import get_shared
from custom_components.pvvx_ota import store as store_mod
from custom_components.pvvx_ota.const import DOMAIN
from custom_components.pvvx_ota.store import ConfigStore

from .fake_gatt import FakeClient
from .test_config import SAMPLE, UPDATE, fast_batch, setup_cfg_entry  # noqa: F401
from .test_eep_boundary import OLD_KEY, REPLACED, sensor
from .test_lifecycle import HW0, flash
from .test_verify_in_progress import entity_of
from .translated import raises_key


async def test_raising_flash_cleanup_still_clears_the_flashing_flag(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = FakeClient(cfg=HW0, fail_status_at=3, status_code=2)
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0)
    try:
        with (
            patch("custom_components.pvvx_ota.flash_session.async_call_later"),
            patch.object(ConfigStore, "rollback_snapshot", side_effect=RuntimeError("cleanup broke")),
            pytest.raises(RuntimeError, match="cleanup broke"),
        ):
            await flash(hass)
        assert not get_shared(hass).flashing  # a stuck flag would block every write of every sensor
    finally:
        [c.stop() for c in ctx]


async def test_device_poll_and_batch_flush_are_background_tasks_of_the_entry(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = FakeClient(cfg=SAMPLE)
    entry, calls, ctx = await setup_cfg_entry(hass, client)
    try:
        names: list[str] = []
        real = entry.async_create_background_task

        def spy(hass_, target, name, *args, **kwargs):
            names.append(name)
            return real(hass_, target, name, *args, **kwargs)

        with patch.object(entry, "async_create_background_task", side_effect=spy):
            entity_of(hass)._device_poll_due(None)
            await entry.runtime_data.async_request({"screen_off": 1})
            await hass.async_block_till_done()
        assert "pvvx_ota device poll" in names and "pvvx_ota batch write" in names
    finally:
        [c.stop() for c in ctx]


async def test_unexpected_error_inside_the_carry_raises_the_key_replaced_issue(
    hass: HomeAssistant, enable_bluetooth, fast_batch, caplog
):
    client = sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        with patch("custom_components.pvvx_ota.flash_session.async_call_later"):
            await flash(hass)
        entity = hass.data["entity_components"]["update"].get_entity(UPDATE)
        store = entry.runtime_data
        assert store.session is not None and store.session.carry_key == OLD_KEY
        await entity._async_read_device()  # the version check's read: the block is the new firmware's
        with patch.object(ConfigStore, "_carry_retried", side_effect=ValueError("boom")):
            await entity._async_after_settled(store.session)  # must not raise
        assert ir.async_get(hass).async_get_issue(DOMAIN, f"{REPLACED}_{entry.entry_id}") is not None
        assert "unexpected error" in caplog.text
        assert store.session is None  # the session ended anyway
    finally:
        [c.stop() for c in ctx]


async def test_unexpected_error_in_the_main_post_flash_check_raises_the_issue(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        with patch("custom_components.pvvx_ota.flash_session.async_call_later"):
            await flash(hass)
        entity = hass.data["entity_components"]["update"].get_entity(UPDATE)
        with patch.object(ConfigStore, "_carry_retried", side_effect=ValueError("boom")):
            await entity._async_verify_after_flash()  # must not raise
        assert ir.async_get(hass).async_get_issue(DOMAIN, f"{REPLACED}_{entry.entry_id}") is not None
    finally:
        [c.stop() for c in ctx]


async def _failed_reset(store):
    with (
        patch("custom_components.pvvx_ota.store.send_command", side_effect=HomeAssistantError("no echo")),
        pytest.raises(HomeAssistantError),
    ):
        await store.async_reset_defaults()


async def test_failed_reset_keeps_the_snapshot_and_counts_it_as_compared(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    entry, calls, ctx = await setup_cfg_entry(hass, FakeClient(cfg=SAMPLE))
    try:
        store = entry.runtime_data
        assert store.snapshot is None
        await _failed_reset(store)
        # the reset may have been applied with only the echo lost: Restore must stay available if the settings differ
        assert store.snapshot is not None and store.snapshot["compared"] and not store.settled
        store.set_raw(store.raw)
        store._clear_fixed_issues(store.raw)  # a read shows nothing differs: settled
        assert store.settled
    finally:
        [c.stop() for c in ctx]


async def test_failed_reset_with_an_applied_reset_keeps_restore(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = FakeClient(cfg=SAMPLE)
    client.default_cfg = bytes([0x55, 0x59, 0x01, 0x00, 0x04, 0x06, 0x01, 0x03, 0xA9, 0x13, 0x37, 0x0A, 0x00])
    entry, calls, ctx = await setup_cfg_entry(hass, client)
    try:
        store = entry.runtime_data
        real = store_mod.send_command

        async def applied_then_lost(c, *args, **kwargs):
            await real(c, *args, **kwargs)  # the sensor resets
            raise HomeAssistantError("echo lost")

        with patch("custom_components.pvvx_ota.store.send_command", applied_then_lost):
            with pytest.raises(HomeAssistantError):
                await store.async_reset_defaults()
        assert client.resets == 1 and store.snapshot is not None and not store.settled
        store.set_raw(client.cfg)  # the next read shows the defaults: the old settings can be restored
        assert store.can_restore
    finally:
        [c.stop() for c in ctx]


async def test_failed_reset_with_an_earlier_unsettled_snapshot_leaves_it(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    entry, calls, ctx = await setup_cfg_entry(hass, FakeClient(cfg=SAMPLE))
    try:
        store = entry.runtime_data
        store.set_raw(store.raw)
        store.take_snapshot()
        before = dict(store.snapshot)
        await _failed_reset(store)
        assert {k: v for k, v in store.snapshot.items() if k != "compared"} == {
            k: v for k, v in before.items() if k != "compared"
        }
    finally:
        [c.stop() for c in ctx]


async def test_a_waiter_whose_batch_was_cancelled_by_unload_gets_an_error_but_its_own_cancel_propagates(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    entry, calls, ctx = await setup_cfg_entry(hass, FakeClient(cfg=SAMPLE))
    try:
        store = entry.runtime_data
        store._closed = True
        store._flush = asyncio.ensure_future(asyncio.sleep(60))
        waiter = asyncio.ensure_future(store._await_flush())
        await asyncio.sleep(0)
        store._flush.cancel()  # unload cancels the batch
        with raises_key("setting_not_written_unloaded"):
            await waiter
        store._flush = asyncio.ensure_future(asyncio.sleep(60))
        waiter = asyncio.ensure_future(store._await_flush())
        await asyncio.sleep(0)
        waiter.cancel()
        store._flush.cancel()  # both at once: the waiter's own cancellation wins
        with pytest.raises(asyncio.CancelledError):
            await waiter
    finally:
        [c.stop() for c in ctx]


async def test_a_listener_raising_on_the_flag_change_does_not_skip_the_flash_cleanup(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = FakeClient(cfg=HW0, fail_status_at=3, status_code=2)
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0)
    try:
        shared = get_shared(hass)
        real = type(shared).set_flashing

        def raising(self, hass_, address):
            real(self, hass_, address)
            if address is None:
                raise RuntimeError("listener broke")

        with (
            patch("custom_components.pvvx_ota.flash_session.async_call_later"),
            patch.object(type(shared), "set_flashing", raising),
            pytest.raises(RuntimeError, match="listener broke"),
        ):
            await flash(hass)
        assert not shared.flashing and not entity_of(hass).in_progress
        assert entry.runtime_data.last_flash is not None  # the cleanup ran before the flag was cleared
    finally:
        [c.stop() for c in ctx]


async def test_extra_state_attributes_do_not_change_the_entity(hass: HomeAssistant, enable_bluetooth, fast_batch):
    entry, calls, ctx = await setup_cfg_entry(hass, FakeClient(cfg=HW0), hw=0)
    try:
        entity = entity_of(hass)
        before = dict(vars(entity))
        first = entity.extra_state_attributes
        second = entity.extra_state_attributes
        assert first == second
        assert "battery_check" in first and "no BTHome voltage sensor" in first["battery_check"]
        assert not hasattr(entity, "_battery_note") and dict(vars(entity)) == before
    finally:
        [c.stop() for c in ctx]
