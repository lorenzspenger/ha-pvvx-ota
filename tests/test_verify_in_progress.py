"""The entity stays in progress (no percentage) from the end of the transfer until the post-flash version check ends."""

import asyncio
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.pvvx_ota.const import CONF_VERIFY_PENDING

from .fake_gatt import FakeClient
from .test_config import UPDATE, fast_batch, setup_cfg_entry  # noqa: F401
from .test_eep_boundary import sensor
from .test_lifecycle import HW0, flash
from .test_verify_resume import capture_timers, flash_then_restart, run_resumed
from .waits import settle


def attrs(hass):
    return hass.states.get(UPDATE).attributes


def entity_of(hass):
    return hass.data["entity_components"]["update"].get_entity(UPDATE)


async def flashed(hass, entry):
    """Flash with the check pending (its timer captured): the check starts when the test calls the returned function."""
    started, timer = capture_timers()
    with timer:
        await flash(hass)
        await hass.async_block_till_done()
    assert len(started) == 1
    return started[0][1]


async def start_check(entry, start):
    session = entry.runtime_data.session  # a check that fails at once has already ended (and dropped) its session
    start(None)
    task = session.verify_task
    assert task is not None
    return task


def gated_read(entity):
    """A version read that waits for the test: the check is running but not finished."""
    gate = asyncio.Event()
    original = type(entity)._async_read_device

    async def read(self, *args, **kwargs):
        await gate.wait()
        return await original(self, *args, **kwargs)

    return gate, patch.object(type(entity), "_async_read_device", read)


async def test_in_progress_stays_true_through_the_check_and_ends_after_success(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = sensor(version=0x55, flash_to=0x59)
    client.cfg = bytes([0x55, 0x58]) + client.cfg[2:]
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        start = await flashed(hass, entry)
        # transfer over, check not started yet: still in progress, indeterminate
        assert attrs(hass)["in_progress"] is True and attrs(hass)["update_percentage"] is None
        gate, read = gated_read(entity_of(hass))
        with read:
            task = await start_check(entry, start)
            await settle()  # the check is blocked on the gated read
            assert attrs(hass)["in_progress"] is True and attrs(hass)["update_percentage"] is None
            gate.set()
            await task
        await hass.async_block_till_done()
        assert attrs(hass)["in_progress"] is False
        assert attrs(hass)["installed_version"] == "5.9"
    finally:
        [c.stop() for c in ctx]


async def test_install_during_the_check_is_refused(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = sensor(version=0x55, flash_to=0x59)
    client.cfg = bytes([0x55, 0x58]) + client.cfg[2:]
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        await flashed(hass, entry)
        assert attrs(hass)["in_progress"] is True
        writes = len(client.writes)
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call("update", "install", {"entity_id": UPDATE}, blocking=True)
        assert len(client.writes) == writes  # nothing was sent to the sensor
        assert attrs(hass)["in_progress"] is True  # the refused call did not end the state
    finally:
        [c.stop() for c in ctx]


async def test_in_progress_ends_when_the_check_finds_no_answer(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = sensor(version=0x55, flash_to=0x59)
    client.cfg = bytes([0x55, 0x58]) + client.cfg[2:]
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        start = await flashed(hass, entry)

        async def no_wait(seconds):
            assert attrs(hass)["in_progress"] is True  # still in progress between the attempts

        with (
            patch("custom_components.pvvx_ota.update.asyncio.sleep", no_wait),
            patch.object(type(entity_of(hass)), "_async_read_device", side_effect=HomeAssistantError("out of range")),
        ):
            await (await start_check(entry, start))
        await hass.async_block_till_done()
        assert attrs(hass)["in_progress"] is False
        assert entity_of(hass)._unconfirmed is not None  # the "may not have been applied" outcome
    finally:
        [c.stop() for c in ctx]


async def test_in_progress_ends_when_the_check_raises(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = sensor(version=0x55, flash_to=0x59)
    client.cfg = bytes([0x55, 0x58]) + client.cfg[2:]
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        start = await flashed(hass, entry)
        with patch.object(type(entity_of(hass)), "_async_read_device", side_effect=RuntimeError("boom")):
            task = await start_check(entry, start)
            await asyncio.gather(task, return_exceptions=True)
        await hass.async_block_till_done()
        assert attrs(hass)["in_progress"] is False
    finally:
        [c.stop() for c in ctx]


async def test_in_progress_ends_when_the_check_is_cancelled(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = sensor(version=0x55, flash_to=0x59)
    client.cfg = bytes([0x55, 0x58]) + client.cfg[2:]
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        start = await flashed(hass, entry)
        gate, read = gated_read(entity_of(hass))
        with read:
            task = await start_check(entry, start)
            await settle()  # the check is blocked on the gated read
            assert attrs(hass)["in_progress"] is True
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await hass.async_block_till_done()
        assert attrs(hass)["in_progress"] is False
        assert CONF_VERIFY_PENDING in entry.data  # the marker still resumes the check
    finally:
        [c.stop() for c in ctx]


async def test_unconfirmed_transfer_stays_in_progress_until_its_check_ends(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    """The link stalled after the end marker: the flash raises, the check is still scheduled, so the entity stays busy."""
    client = FakeClient(cfg=HW0, after_marker="stall")
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0)
    try:
        started, timer = capture_timers()
        with timer, pytest.raises(HomeAssistantError):
            await flash(hass)
        assert len(started) == 1
        assert attrs(hass)["in_progress"] is True and attrs(hass)["update_percentage"] is None

        async def no_wait(seconds):
            pass

        with patch.object(type(entity_of(hass)), "_async_read_device", side_effect=HomeAssistantError("no")):
            with patch("custom_components.pvvx_ota.update.asyncio.sleep", no_wait):
                await (await start_check(entry, started[0][1]))
        await hass.async_block_till_done()
        assert attrs(hass)["in_progress"] is False
    finally:
        [c.stop() for c in ctx]


async def test_a_failed_transfer_is_not_in_progress(hass: HomeAssistant, enable_bluetooth, fast_batch):
    from .test_lifecycle import failing_flash

    client = sensor(version=0x55)
    client.fail_status_at = 3
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        await failing_flash(hass)
        assert attrs(hass)["in_progress"] is False
        assert entity_of(hass)._verifying is False
    finally:
        [c.stop() for c in ctx]


async def test_unload_during_the_check_does_not_leave_it_in_progress(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = sensor(version=0x55, flash_to=0x59)
    client.cfg = bytes([0x55, 0x58]) + client.cfg[2:]
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        start = await flashed(hass, entry)
        gate, read = gated_read(entity_of(hass))
        entity = entity_of(hass)
        with read:
            task = await start_check(entry, start)
            await settle()  # the check is blocked on the gated read
            assert attrs(hass)["in_progress"] is True
            assert await hass.config_entries.async_unload(entry.entry_id)
            await asyncio.gather(task, return_exceptions=True)
        await hass.async_block_till_done()
        assert entity._verifying is False
        assert hass.states.get(UPDATE).state == "unavailable"  # no stale in-progress state written after removal
    finally:
        [c.stop() for c in ctx]


async def test_unload_before_the_check_starts_does_not_leave_it_in_progress(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = sensor(version=0x55, flash_to=0x59)
    client.cfg = bytes([0x55, 0x58]) + client.cfg[2:]
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        await flashed(hass, entry)
        entity = entity_of(hass)
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert entity._verifying is False
        assert CONF_VERIFY_PENDING in entry.data
    finally:
        [c.stop() for c in ctx]


async def test_a_resumed_check_is_in_progress_and_ends_with_it(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = sensor(version=0x55, flash_to=0x59)
    client.cfg = bytes([0x55, 0x58]) + client.cfg[2:]
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        started, resumed = await flash_then_restart(hass, entry)
        assert attrs(hass)["in_progress"] is True and attrs(hass)["update_percentage"] is None
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call("update", "install", {"entity_id": UPDATE}, blocking=True)
        await run_resumed(hass, entry, resumed)
        assert attrs(hass)["in_progress"] is False
        assert attrs(hass)["installed_version"] == "5.9"
    finally:
        [c.stop() for c in ctx]


async def test_a_stale_marker_does_not_show_in_progress(hass: HomeAssistant, enable_bluetooth, fast_batch):
    from homeassistant.util import dt as dt_util

    from custom_components.pvvx_ota.const import VERIFY_PENDING_MAX_AGE

    client = sensor(version=0x55)
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        stale = dt_util.utcnow().timestamp() - VERIFY_PENDING_MAX_AGE - 60
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_VERIFY_PENDING: {"expected": 0x59, "unverified": False, "at": stale}}
        )
        resumed, timer = capture_timers()
        with timer:
            assert await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
        assert attrs(hass)["in_progress"] is False
    finally:
        [c.stop() for c in ctx]
