"""The entity is in progress (no percentage) from the moment a flash owns the firmware lock, not only from the transfer."""

import asyncio
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.pvvx_ota.store import ConfigStore

from .test_config import UPDATE, fast_batch, setup_cfg_entry  # noqa: F401
from .test_eep_boundary import sensor
from .test_lifecycle import flash
from .waits import settle


def attrs(hass):
    return hass.states.get(UPDATE).attributes


def idle(hass):
    return attrs(hass)["in_progress"] is False and attrs(hass)["update_percentage"] is None


async def test_in_progress_while_preparing_and_idle_after_success(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = sensor(version=0x55, flash_to=0x59)
    client.cfg = bytes([0x55, 0x58]) + client.cfg[2:]
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    gate = asyncio.Event()
    original = ConfigStore.prepare_carry

    async def slow(self, *args, **kwargs):
        await gate.wait()
        return await original(self, *args, **kwargs)

    try:
        assert idle(hass)
        with (
            patch.object(ConfigStore, "prepare_carry", slow),
            patch("custom_components.pvvx_ota.flash_session.async_call_later"),
        ):
            task = hass.async_create_task(flash(hass))
            await settle()
            assert attrs(hass)["in_progress"] is True and attrs(hass)["update_percentage"] is None
            gate.set()
            await task
        await hass.async_block_till_done()
        assert attrs(hass)["in_progress"] is True  # the pending version check keeps it in progress
    finally:
        gate.set()
        [c.stop() for c in ctx]


async def test_error_in_prepare_carry_ends_in_progress(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = sensor(version=0x55)
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)

    async def boom(self, *args, **kwargs):
        assert attrs(hass)["in_progress"] is True
        raise HomeAssistantError("boom")

    try:
        with patch.object(ConfigStore, "prepare_carry", boom), pytest.raises(HomeAssistantError):
            await flash(hass)
        assert idle(hass)
    finally:
        [c.stop() for c in ctx]


async def test_refusal_before_the_lock_is_not_in_progress(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = sensor(version=0x55)
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        with (
            patch(
                "custom_components.pvvx_ota.update.PvvxUpdateEntity._refuse_while_checking",
                side_effect=HomeAssistantError("unsettled"),
            ),
            pytest.raises(HomeAssistantError),
        ):
            await flash(hass)
        assert idle(hass)
    finally:
        [c.stop() for c in ctx]


async def test_refusal_inside_the_slot_ends_in_progress(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = sensor(version=0x55)
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    calls_to = {"n": 0}

    def refuse(self):
        calls_to["n"] += 1
        if calls_to["n"] == 2:  # the check inside the slot
            assert attrs(hass)["in_progress"] is True
            raise HomeAssistantError("unsettled")

    try:
        with (
            patch("custom_components.pvvx_ota.update.PvvxUpdateEntity._refuse_while_checking", refuse),
            pytest.raises(HomeAssistantError),
        ):
            await flash(hass)
        assert idle(hass)
    finally:
        [c.stop() for c in ctx]


async def test_wait_quiet_keeps_the_prior_state(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = sensor(version=0x55)
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    entity = hass.data["entity_components"]["update"].get_entity(UPDATE)
    try:
        with (
            patch.object(type(entity._store_cfg), "quiet_left", return_value=1),
            patch.object(type(entity._store_cfg), "wait_quiet", return_value=None),
        ):
            entity._attr_in_progress = True
            await entity._wait_quiet()
            assert entity._attr_in_progress is True
            entity._attr_in_progress = False
            await entity._wait_quiet()
            assert entity._attr_in_progress is False
    finally:
        [c.stop() for c in ctx]
