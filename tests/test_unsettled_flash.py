"""A flash whose outcome is not settled yet (B1, B4, B5 of the 2026-11-28 review): no second flash over its key and snapshot, an
old check cannot touch a newer flash, a wrong version after a flash is a failure, and an unconfirmed flash is settled by the
next successful read, also after a restart."""

import asyncio
import logging
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir

from custom_components.pvvx_ota import config as cfg
from custom_components.pvvx_ota.const import CONF_VERIFY_PENDING, DOMAIN, VERIFY_PENDING_MAX_AGE
from custom_components.pvvx_ota.store import ConfigStore

from .fake_gatt import FakeClient
from .test_config import UPDATE, fast_batch, issue, setup_cfg_entry  # noqa: F401
from .test_eep_boundary import OLD_KEY, REPLACED, carried, carry_active, sensor
from .test_lifecycle import HW0, ISSUE, UNCONFIRMED, flash
from .test_verify_in_progress import entity_of, flashed, gated_read, start_check
from .test_verify_resume import capture_timers
from .waits import settle


def failed_issue(hass):
    return ir.async_get(hass).async_get_issue(DOMAIN, ISSUE)


def unconfirmed_issue(hass, entry):
    return ir.async_get(hass).async_get_issue(DOMAIN, UNCONFIRMED.format(entry.entry_id))


def spy_after_flash():
    """Count the runs of the after-flash work (the real work still runs)."""
    calls: list[int] = []
    original = ConfigStore.async_after_flash

    async def spy(self):
        calls.append(1)
        await original(self)

    return calls, patch.object(ConfigStore, "async_after_flash", spy)


async def check_without_answer(entity, session=None, **kwargs):
    """Run the post-flash check while the sensor does not answer: all attempts fail."""

    async def no_wait(seconds):
        pass

    with (
        patch("custom_components.pvvx_ota.update.asyncio.sleep", no_wait),
        patch.object(type(entity), "_async_read_device", side_effect=HomeAssistantError("out of range")),
    ):
        session = session or entity._store_cfg.open_session()
        for name, value in kwargs.items():  # expected=..., unverified=...: what the flash left in its session
            setattr(session, name, value)
        await entity._async_verify_after_flash(session)


async def verify_session(entity, expected, unverified, session):
    """Run the check of ``session`` after it was told what its flash should have left."""
    session.expected, session.unverified = expected, unverified
    await entity._async_verify_after_flash(session)


def same_side_sensor():
    client = sensor(version=0x55, flash_to=0x59)
    client.cfg = bytes([0x55, 0x58]) + client.cfg[2:]
    return client


# -- B1: a new flash does not start over an unsettled one ---------------------------------------------------


async def test_a_retry_after_an_unconfirmed_flash_is_refused_and_keeps_the_carry_and_the_snapshot(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = sensor()  # V5.7, encryption on: the flash crosses the EEPROM rewrite
    client.after_marker = "stall"  # the end marker went over, the sensor then never answered: not confirmed
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        started, timer = capture_timers()
        with timer, pytest.raises(HomeAssistantError, match="may or may not"):
            await flash(hass)
        store = entry.runtime_data
        snapshot = dict(store.snapshot)
        assert carried(store) == OLD_KEY and snapshot["crypto"] == 1 and snapshot["pending_key"]
        session = store.session
        writes = len(client.writes)
        with timer, pytest.raises(ServiceValidationError, match="still pending"):
            await flash(hass)  # the retry the user makes after "flash not confirmed"
        assert len(client.writes) == writes  # nothing was sent, no connection was opened for it
        assert store.session is session and carried(store) == OLD_KEY
        assert store.snapshot == snapshot  # not replaced by the post-flash block (defaults, crypto 0)
        assert CONF_VERIFY_PENDING in entry.data
        # the check ends, the work after the flash is done with the carried key
        client.after_marker = "reboot"
        await verify_session(entity_of(hass), 0x59, True, session)
        assert client.bindkey == OLD_KEY and cfg.get(client.cfg, "adv_crypto") == 1
        assert issue(hass, entry, REPLACED) is None
    finally:
        [c.stop() for c in ctx]


async def test_a_flash_over_an_unconfirmed_outcome_is_allowed_and_keeps_the_snapshot_and_the_carry(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = sensor()  # V5.7, encryption on: the first flash crosses the EEPROM rewrite
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        await flashed(hass, entry)
        entity = entity_of(hass)
        store = entry.runtime_data
        snapshot = dict(store.snapshot)
        await check_without_answer(entity, store.session, expected=0x59)  # a silent sensor: the outcome stays open
        assert entity._unconfirmed == (0x59, False) and unconfirmed_issue(hass, entry)
        old = store.session
        assert old is not None and old.state == "unconfirmed" and carried(store) == OLD_KEY
        client.flash_to = 0x5A
        client.marker_sent = False  # the sensor has booted since
        entry.runtime_data.quiet_until = 0.0  # the quiet period of the first flash is over
        started, timer = capture_timers()
        with timer:
            await flash(hass)  # not refused, although nothing has been read since
        new = store.session
        assert new is not old and len(started) == 1
        assert store.snapshot == snapshot and snapshot["crypto"] == 1  # not the post-flash block (defaults, crypto 0)
        assert new.inherited and carried(store) == OLD_KEY and carry_active(store)  # the key moved to the new flash
        assert entity._unconfirmed is None and unconfirmed_issue(hass, entry) is None  # the new check decides
        marker = entry.data[CONF_VERIFY_PENDING]
        assert marker["state"] == "pending" and marker["expected"] == 0x59
    finally:
        [c.stop() for c in ctx]


async def test_a_flash_over_an_unconfirmed_outcome_without_a_snapshot_takes_one(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = same_side_sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        await flashed(hass, entry)
        entity = entity_of(hass)
        await check_without_answer(entity, entry.runtime_data.session, expected=0x59)
        hass.config_entries.async_update_entry(entry, data={k: v for k, v in entry.data.items() if k != "cfg_snapshot"})
        assert entry.runtime_data.snapshot is None
        client.flash_to = 0x5A
        client.marker_sent = False  # the sensor has booted since
        entry.runtime_data.quiet_until = 0.0  # the quiet period of the first flash is over
        with capture_timers()[1]:
            await flash(hass)
        assert entry.runtime_data.snapshot is not None
    finally:
        [c.stop() for c in ctx]


async def test_a_refresh_read_settles_an_unconfirmed_flash_with_the_carried_key(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        await flashed(hass, entry)
        store = entry.runtime_data
        await check_without_answer(entity_of(hass), store.session, expected=0x59)
        await store.async_refresh()
        await hass.async_block_till_done()
        assert client.bindkey == OLD_KEY and cfg.get(client.cfg, "adv_crypto") == 1  # carried over after all
        assert store.session is None and issue(hass, entry, REPLACED) is None
    finally:
        [c.stop() for c in ctx]


async def test_a_flash_waits_out_the_quiet_period_of_a_rebooting_sensor(
    hass: HomeAssistant, enable_bluetooth, fast_batch, monkeypatch
):
    monkeypatch.setattr("custom_components.pvvx_ota.store.POST_FLASH_QUIET", 30)
    client = FakeClient(cfg=HW0)
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0)
    try:
        entry.runtime_data.quiet_until = asyncio.get_running_loop().time() + 25
        waits = []
        real_sleep = asyncio.sleep

        async def fake_sleep(seconds, *args):
            if seconds > 1:
                waits.append((round(seconds), hass.states.get(UPDATE).attributes["in_progress"]))
                entry.runtime_data.quiet_until = 0.0  # the time that passed
                return
            await real_sleep(seconds, *args)

        with patch("custom_components.pvvx_ota.update.asyncio.sleep", fake_sleep), capture_timers()[1]:
            await flash(hass)
        assert waits == [(25, True)]  # waited once, shown as in progress, then flashed
        assert client.writes and failed_issue(hass) is None
    finally:
        [c.stop() for c in ctx]


async def test_the_quiet_wait_is_bounded(hass: HomeAssistant, enable_bluetooth, fast_batch, monkeypatch):
    monkeypatch.setattr("custom_components.pvvx_ota.store.POST_FLASH_QUIET", 30)
    client = FakeClient(cfg=HW0)
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0)
    try:
        entry.runtime_data.quiet_until = asyncio.get_running_loop().time() + 3600
        waits = []

        async def fake_sleep(seconds, *args):
            waits.append(seconds)

        with patch("custom_components.pvvx_ota.update.asyncio.sleep", fake_sleep), capture_timers()[1]:
            await flash(hass)
        assert waits[0] <= 30
    finally:
        [c.stop() for c in ctx]


async def test_ending_a_session_cancels_its_running_check(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = same_side_sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        start = await flashed(hass, entry)
        gate, read = gated_read(entity_of(hass))
        with read:
            task = await start_check(entry, start)
            await settle()  # the check is blocked on the gated read
            entry.runtime_data.end_session()
            await asyncio.wait({task}, timeout=2)
        assert task.cancelled()
        assert CONF_VERIFY_PENDING in entry.data  # a cancel leaves the marker
    finally:
        [c.stop() for c in ctx]


async def test_an_old_check_cannot_clear_the_marker_or_touch_the_session_of_a_newer_flash(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = same_side_sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        await flashed(hass, entry)
        store = entry.runtime_data
        old = store.session
        new = store.begin_flash()  # a newer flash replaced it
        new.expected = 0x5A
        new.write_marker()
        new.set_carry_key(OLD_KEY)
        marker = dict(entry.data[CONF_VERIFY_PENDING])
        reads = len(client.writes)
        results, spy = spy_after_flash()
        with spy:
            await verify_session(entity_of(hass), 0x59, False, old)  # the old check finally runs
        assert store.session is new and carried(store) == OLD_KEY
        assert entry.data[CONF_VERIFY_PENDING] == marker and marker["expected"] == 0x5A
        assert results == [] and len(client.writes) == reads
    finally:
        [c.stop() for c in ctx]


async def test_an_old_check_that_finishes_after_a_newer_flash_began_leaves_it_alone(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = same_side_sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        start = await flashed(hass, entry)
        store = entry.runtime_data
        old = store.session
        gate, read = gated_read(entity_of(hass))
        results, spy = spy_after_flash()
        with read, spy:
            task = await start_check(entry, start)
            await settle()  # the check is blocked on the gated read
            # begin_flash replaces the session without cancelling (as end_session does), so the old check is still waiting
            store.session = None
            new = store.begin_flash()
            new.expected = 0x5A
            new.write_marker()
            gate.set()
            await task
        assert store.session is new and entry.data[CONF_VERIFY_PENDING]["expected"] == 0x5A
        assert results == [] and old is not new
    finally:
        [c.stop() for c in ctx]


# -- B4: another version than the expected one is a failure -----------------------------------------------------


async def test_the_check_finding_the_old_version_raises_flash_failed_and_skips_the_after_flash_work(
    hass: HomeAssistant, enable_bluetooth, fast_batch, caplog
):
    client = same_side_sensor()
    client.flash_to = 0x58  # the link dropped after the end marker, the old firmware is still on the sensor
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        start = await flashed(hass, entry)
        results, spy = spy_after_flash()
        with spy, caplog.at_level(logging.WARNING):
            await (await start_check(entry, start))
            await hass.async_block_till_done()
        assert results == []  # no restore, no settings check
        found = failed_issue(hass)
        assert found and found.translation_key == "flash_failed_wrong_version"
        assert (found.translation_placeholders["found"], found.translation_placeholders["expected"]) == ("5.8", "5.9")
        assert "probably not applied" in caplog.text
        assert unconfirmed_issue(hass, entry) is None and CONF_VERIFY_PENDING not in entry.data
        assert entity_of(hass)._unconfirmed is None
    finally:
        [c.stop() for c in ctx]


async def test_the_check_finding_the_expected_version_runs_the_after_flash_work_once(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = same_side_sensor()
    client.bindkey = OLD_KEY
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        start = await flashed(hass, entry)
        results, spy = spy_after_flash()
        with spy:
            await (await start_check(entry, start))
            await hass.async_block_till_done()
        assert results == [1] and failed_issue(hass) is None
        assert cfg.get(client.cfg, "adv_crypto") == 1
    finally:
        [c.stop() for c in ctx]


async def test_a_newer_version_than_expected_still_counts_but_not_for_a_downgrade(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    entry, calls, ctx = await setup_cfg_entry(hass, FakeClient(cfg=HW0), hw=0)
    try:
        entity = entity_of(hass)
        assert not entity._version_differs(0x5A, 0x59, False)  # not exact: at or above is fine
        assert entity._version_differs(0x58, 0x59, False)
        assert entity._version_differs(0x5A, 0x59, True)  # a downgrade: exactly that version
        assert not entity._version_differs(0x59, 0x59, True)
        assert not entity._version_differs(0x58, None, True)  # a local file: nothing to compare with
    finally:
        [c.stop() for c in ctx]


# -- B5: an unconfirmed flash is settled by the next successful read -----------------------------------------------


async def test_the_unconfirmed_state_is_kept_in_the_marker_without_secrets(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = same_side_sensor()
    client.bindkey = OLD_KEY
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        await flashed(hass, entry)
        entity = entity_of(hass)
        await check_without_answer(entity, entry.runtime_data.session, expected=0x59)
        marker = entry.data[CONF_VERIFY_PENDING]
        assert marker["state"] == "unconfirmed" and marker["expected"] == 0x59 and marker["exact"] is False
        assert set(marker) == {"expected", "unverified", "exact", "state", "at"}
        assert unconfirmed_issue(hass, entry)
        assert OLD_KEY.hex() not in repr(dict(entry.data))
        assert entry.runtime_data.session.state == "unconfirmed"  # keeps what the flash held
    finally:
        [c.stop() for c in ctx]


async def test_a_refresh_read_settles_an_unconfirmed_flash_and_runs_the_after_flash_work_once(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = same_side_sensor()
    client.bindkey = OLD_KEY
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        await flashed(hass, entry)
        entity = entity_of(hass)
        await check_without_answer(entity, entry.runtime_data.session, expected=0x59)
        assert cfg.get(client.cfg, "adv_crypto") == 0  # the flash cleared the flag; nobody restored it yet
        results, spy = spy_after_flash()
        with spy:
            await (
                entry.runtime_data.async_refresh()
            )  # the button; the version changes only in the sensor, not in HA yet
            await hass.async_block_till_done()
            await entry.runtime_data.async_refresh()  # a second read must not run the work again
            await hass.async_block_till_done()
        assert results == [1]
        assert unconfirmed_issue(hass, entry) is None and failed_issue(hass) is None
        assert CONF_VERIFY_PENDING not in entry.data and entity._unconfirmed is None
        assert cfg.get(client.cfg, "adv_crypto") == 1 and client.bindkey == OLD_KEY
        assert hass.states.get(UPDATE).attributes["installed_version"] == "5.9"
    finally:
        [c.stop() for c in ctx]


async def test_a_notification_without_a_new_read_does_not_settle_anything(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = same_side_sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        await flashed(hass, entry)
        entity = entity_of(hass)
        await check_without_answer(entity, entry.runtime_data.session, expected=0x59)
        for _ in range(3):
            entry.runtime_data.async_notify()  # the block in memory still shows V5.8: it is from before the flash
        await hass.async_block_till_done()
        assert entity._unconfirmed == (0x59, False) and failed_issue(hass) is None and unconfirmed_issue(hass, entry)
    finally:
        [c.stop() for c in ctx]


async def test_a_read_showing_another_version_settles_an_unconfirmed_flash_as_failed(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = same_side_sensor()
    client.flash_to = 0x58  # not applied
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        await flashed(hass, entry)
        entity = entity_of(hass)
        await check_without_answer(entity, entry.runtime_data.session, expected=0x59)
        results, spy = spy_after_flash()
        with spy:
            await entry.runtime_data.async_refresh()
            await hass.async_block_till_done()
        assert results == [] and entity._unconfirmed is None and CONF_VERIFY_PENDING not in entry.data
        assert unconfirmed_issue(hass, entry) is None
        assert failed_issue(hass).translation_key == "flash_failed_wrong_version"
    finally:
        [c.stop() for c in ctx]


async def test_an_unconfirmed_flash_is_settled_after_a_restart(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = same_side_sensor()
    client.bindkey = OLD_KEY
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        await flashed(hass, entry)
        await check_without_answer(entity_of(hass), entry.runtime_data.session, expected=0x59)
        assert cfg.get(client.cfg, "adv_crypto") == 0
        results, spy = spy_after_flash()
        resumed, timer = capture_timers()
        with spy, timer, patch.object(ConfigStore, "async_first_read"):  # the test makes the first read itself
            assert await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
            assert entity_of(hass)._unconfirmed == (0x59, False)  # restored from the marker, no check is scheduled
            assert results == [] and unconfirmed_issue(hass, entry)
            await entry.runtime_data.async_refresh()  # any successful read after the restart
            await hass.async_block_till_done()
        assert resumed == []
        assert results == [1]
        assert unconfirmed_issue(hass, entry) is None and CONF_VERIFY_PENDING not in entry.data
        assert cfg.get(client.cfg, "adv_crypto") == 1
    finally:
        [c.stop() for c in ctx]


async def test_an_unconfirmed_marker_is_not_dropped_by_age(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = same_side_sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        await flashed(hass, entry)
        await check_without_answer(entity_of(hass), entry.runtime_data.session, expected=0x59)
        marker = dict(entry.data[CONF_VERIFY_PENDING])
        marker["at"] -= VERIFY_PENDING_MAX_AGE + 3600
        hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_VERIFY_PENDING: marker})
        with patch.object(ConfigStore, "async_first_read"):  # no read at setup: only the marker is under test
            assert await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
        assert entity_of(hass)._unconfirmed == (0x59, False) and CONF_VERIFY_PENDING in entry.data
    finally:
        [c.stop() for c in ctx]


async def test_a_pairing_error_in_the_check_keeps_the_unconfirmed_state(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    from custom_components.pvvx_ota.ota import PairingRequiredError

    client = same_side_sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        await flashed(hass, entry)
        entity = entity_of(hass)
        err = HomeAssistantError("pairing needed")
        err.__cause__ = PairingRequiredError("pairing needed")
        results, spy = spy_after_flash()
        with spy, patch.object(type(entity), "_async_read_device", side_effect=err):
            await verify_session(entity, 0x59, False, entry.runtime_data.session)
        assert results == []  # the check did not get an answer
        assert entity._unconfirmed == (0x59, False)
        assert entry.data[CONF_VERIFY_PENDING]["state"] == "unconfirmed"
        assert entry.runtime_data.session.state == "unconfirmed" and entity.in_progress is False
        assert unconfirmed_issue(hass, entry) is None  # the pairing issue explains it, the flash is not in doubt
        # a later successful read settles it
        with spy:
            await entry.runtime_data.async_refresh()
            await hass.async_block_till_done()
        assert results == [1] and CONF_VERIFY_PENDING not in entry.data
    finally:
        [c.stop() for c in ctx]
