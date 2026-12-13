"""Wave 3 robustness: a raising cleanup cannot leave the flashing flag set, background tasks belong to the entry, an unexpected
error after a flash is not silent, a failed reset leaves no unsettled snapshot, and state attributes are free of side effects."""

from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir

from custom_components.pvvx_ota import get_shared
from custom_components.pvvx_ota.const import DOMAIN
from custom_components.pvvx_ota.store import ConfigStore

from .fake_gatt import FakeClient
from .test_config import SAMPLE, UPDATE, fast_batch, setup_cfg_entry  # noqa: F401
from .test_eep_boundary import OLD_KEY, REPLACED, sensor
from .test_lifecycle import HW0, flash
from .test_verify_in_progress import entity_of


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


async def test_unexpected_error_after_a_flash_raises_the_key_replaced_issue(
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
        with patch.object(ConfigStore, "async_after_flash", side_effect=ValueError("boom")):
            await entity._async_after_settled(store.session)  # must not raise
        assert ir.async_get(hass).async_get_issue(DOMAIN, f"{REPLACED}_{entry.entry_id}") is not None
        assert "unexpected error" in caplog.text
        assert store.session is None  # the session ended anyway
    finally:
        [c.stop() for c in ctx]


async def test_failed_reset_leaves_no_unsettled_snapshot(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = FakeClient(cfg=SAMPLE)
    entry, calls, ctx = await setup_cfg_entry(hass, client)
    try:
        store = entry.runtime_data
        assert store.snapshot is None
        with (
            patch("custom_components.pvvx_ota.store.send_command", side_effect=HomeAssistantError("no echo")),
            pytest.raises(HomeAssistantError),
        ):
            await store.async_reset_defaults()
        assert store.settled and not store.can_restore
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
