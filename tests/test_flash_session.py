"""The flash session: unload or removal while a flash runs, and per-sensor flash state."""

import asyncio
from unittest.mock import AsyncMock, patch

from homeassistant.core import CoreState, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir

from custom_components.pvvx_ota import config as cfg
from custom_components.pvvx_ota import get_shared, ota
from custom_components.pvvx_ota.const import CONF_VERIFY_PENDING, DOMAIN
from custom_components.pvvx_ota.flash_session import FlashSession

from .test_queue import BLOCK, MAC_A, MAC_B, setup_two
from .test_verify_resume import capture_timers, run_resumed
from .translated import raises_key
from .waits import wait_until

wait_for = wait_until  # the condition is polled between event-loop turns, no fixed delay


def start_install(hass, entity_id):
    return hass.async_create_task(
        hass.services.async_call("update", "install", {"entity_id": entity_id}, blocking=True)
    )


def hold_after_end_marker():
    """The transfer is through and the end marker is out; the watch for the reboot waits until ``release`` is set."""
    release = asyncio.Event()

    async def after_marker(client):
        await release.wait()

    return release, patch("custom_components.pvvx_ota.ota._after_marker", after_marker)


async def test_unload_during_the_transfer_cancels_it_and_keeps_the_old_firmware(hass: HomeAssistant, enable_bluetooth):
    gate = asyncio.Event()
    entries, log, ctx = await setup_two(hass, gate)
    try:
        entry = entries["A"]
        install = start_install(hass, "update.sensor_a")
        await wait_for(lambda: "A:started" in log)
        store = entry.runtime_data
        session = store.session
        assert session is not None and session.transferring and not session.end_marker_sent
        assert get_shared(hass).flashing_address == MAC_A and get_shared(hass).lock.locked()
        assert entry.data[CONF_VERIFY_PENDING]["expected"] == 0x59

        assert await hass.config_entries.async_unload(entry.entry_id)
        await asyncio.gather(install, return_exceptions=True)

        assert isinstance(install.exception(), HomeAssistantError)  # a flash error, not a crash
        assert install.exception().translation_key == "flash_failed_unloaded"  # its own text, not the generic one
        assert "A" not in log  # nothing but the start was sent: no data, no end marker
        assert not get_shared(hass).lock.locked() and get_shared(hass).flashing_address is None
        assert store.session is None and session.stop_requested
        assert CONF_VERIFY_PENDING not in entry.data  # the old firmware is still on the sensor: nothing to check
        assert ir.async_get(hass).async_get_issue(DOMAIN, f"flash_failed_{MAC_A}") is None
        assert store.last_flash["result"].startswith("cancelled")
        # the sensor can be set up again and is not blocked
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.runtime_data.session is None
    finally:
        gate.set()
        [c.stop() for c in ctx]


async def test_unload_after_the_end_marker_lets_the_transfer_end_and_resumes_the_check(
    hass: HomeAssistant, enable_bluetooth
):
    entries, log, ctx = await setup_two(hass, None)
    release, patcher = hold_after_end_marker()
    try:
        entry = entries["A"]
        with patcher:
            install = start_install(hass, "update.sensor_a")
            await wait_for(
                lambda: entry.runtime_data.session is not None and entry.runtime_data.session.end_marker_sent
            )
            store = entry.runtime_data
            session = store.session

            assert await hass.config_entries.async_unload(entry.entry_id)
            assert not install.done()  # not cancelled: the sensor may be applying the image
            assert get_shared(hass).lock.locked() and not session.stop_requested and session.detached
            assert entry.data[CONF_VERIFY_PENDING]["expected"] == 0x59  # the marker survives the unload

            release.set()
            await install  # the flash ends without writing for the unloaded entity
        assert not get_shared(hass).lock.locked() and get_shared(hass).flashing_address is None
        assert (
            session._cancel_timer is None and session.verify_task is None
        )  # nothing was scheduled on the unloaded entry
        assert entry.data[CONF_VERIFY_PENDING]["expected"] == 0x59

        resumed, timer = capture_timers()  # the next setup resumes the check from the marker
        with timer:
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
        assert len(resumed) == 1 and entry.runtime_data.session.expected == 0x59
        await run_resumed(hass, entry, resumed)
        assert CONF_VERIFY_PENDING not in entry.data and entry.runtime_data.session is None
    finally:
        release.set()
        [c.stop() for c in ctx]


async def test_removing_the_entry_during_the_transfer_cancels_it_and_writes_nothing(
    hass: HomeAssistant, enable_bluetooth
):
    gate = asyncio.Event()
    entries, log, ctx = await setup_two(hass, gate)
    try:
        entry = entries["A"]
        install = start_install(hass, "update.sensor_a")
        await wait_for(lambda: "A:started" in log)
        assert await hass.config_entries.async_remove(entry.entry_id) is not None
        await asyncio.gather(install, return_exceptions=True)
        assert isinstance(install.exception(), HomeAssistantError)
        assert hass.config_entries.async_get_entry(entry.entry_id) is None
        assert "A" not in log and not get_shared(hass).lock.locked() and get_shared(hass).flashing_address is None
        assert CONF_VERIFY_PENDING not in entry.data
        assert ir.async_get(hass).async_get_issue(DOMAIN, f"flash_failed_{MAC_A}") is None
    finally:
        gate.set()
        [c.stop() for c in ctx]


async def test_removing_the_entry_after_the_end_marker_writes_nothing_afterwards(hass: HomeAssistant, enable_bluetooth):
    entries, log, ctx = await setup_two(hass, None)
    release, patcher = hold_after_end_marker()
    try:
        entry = entries["A"]
        with patcher:
            install = start_install(hass, "update.sensor_a")
            await wait_for(
                lambda: entry.runtime_data.session is not None and entry.runtime_data.session.end_marker_sent
            )
            session = entry.runtime_data.session
            await hass.config_entries.async_remove(entry.entry_id)
            data_after_removal = dict(entry.data)
            release.set()
            await install
        assert hass.config_entries.async_get_entry(entry.entry_id) is None
        assert dict(entry.data) == data_after_removal  # the flash's tail did not touch the removed entry
        assert session._cancel_timer is None and session.verify_task is None
        assert not get_shared(hass).lock.locked() and get_shared(hass).flashing_address is None
        assert ir.async_get(hass).async_get_issue(DOMAIN, f"flash_failed_{MAC_A}") is None
    finally:
        release.set()
        [c.stop() for c in ctx]


async def test_flash_state_is_per_sensor_but_writes_are_blocked_for_all(hass: HomeAssistant, enable_bluetooth):
    gate = asyncio.Event()
    entries, log, ctx = await setup_two(hass, gate)
    try:
        store_a, store_b = entries["A"].runtime_data, entries["B"].runtime_data
        for store in (store_a, store_b):
            store.set_raw(BLOCK)
            store.take_snapshot()
            store.set_raw(BLOCK[:2] + cfg.apply(BLOCK, {"adv_interval": 20}, 0))  # differs from the snapshot
        assert store_a.available and store_b.available and store_a.can_restore and store_b.can_restore
        seen_b: list[tuple[bool, bool]] = []
        store_b.async_add_listener(lambda: seen_b.append((store_b.available, store_b.can_restore)))

        install = start_install(hass, "update.sensor_a")
        await wait_for(lambda: "A:started" in log)
        shared = get_shared(hass)
        assert shared.flashing and shared.flashing_address == MAC_A
        assert store_a.flashing and not store_b.flashing
        assert not store_a.available and not store_a.can_restore  # the sensor that is being flashed
        assert store_b.available and store_b.can_restore  # another sensor is not affected
        assert seen_b and seen_b[0] == (True, True)  # its entities were told when the flash started
        with raises_key("flash_running"):  # the rule stays: no configuration write while any flash runs
            await store_b.async_request({"screen_off": 1})

        n = len(seen_b)
        gate.set()
        await install
        assert shared.flashing_address is None and not shared.flashing
        assert len(seen_b) > n  # and when it ended
    finally:
        gate.set()
        [c.stop() for c in ctx]


async def test_set_flashing_notifies_every_store_once_per_change(hass: HomeAssistant, enable_bluetooth):
    entries, log, ctx = await setup_two(hass, None)
    try:
        calls = {"A": 0, "B": 0}
        for key in calls:
            entries[key].runtime_data.async_add_listener(lambda key=key: calls.__setitem__(key, calls[key] + 1))
        shared = get_shared(hass)
        shared.set_flashing(hass, MAC_B)
        shared.set_flashing(hass, MAC_B)  # no change, no notification
        assert calls == {"A": 1, "B": 1}
        shared.set_flashing(hass, None)
        assert calls == {"A": 2, "B": 2} and not shared.flashing
    finally:
        [c.stop() for c in ctx]


def test_the_session_never_shows_its_key():
    session = FlashSession.__new__(FlashSession)
    session.expected, session.unverified, session.end_marker_sent = 0x59, False, False
    session._store = type("S", (), {"drop_persisted_calib": lambda self: None})()
    session._carry_key = b"\x01" * 16
    assert "01" not in repr(session) and "carry" not in repr(session)
    assert session.carry_key == b"\x01" * 16
    session.clear_carry()
    assert session.carry_key is None


# -- Home Assistant itself stops while a flash runs -------------------------------------------------------------

NON_CRITICAL = "should cancel non-critical tasks"


async def stop_ha(hass: HomeAssistant) -> float:
    """Stop Home Assistant (the stop event, then the stages) and say how long it took."""
    start = asyncio.get_running_loop().time()
    await hass.async_stop(force=True)
    return asyncio.get_running_loop().time() - start


async def test_ha_stopping_during_the_transfer_stops_it_cleanly_and_keeps_the_old_firmware(
    hass: HomeAssistant, enable_bluetooth, caplog
):
    """The stop event cancels the transfer like an unload does: no end marker, the old firmware stays, nothing to check."""
    gate = asyncio.Event()
    entries, log, ctx = await setup_two(hass, gate)
    try:
        entry = entries["A"]
        install = start_install(hass, "update.sensor_a")
        await wait_for(lambda: "A:started" in log)
        assert entry.data[CONF_VERIFY_PENDING]["expected"] == 0x59
        session = entry.runtime_data.session

        assert await stop_ha(hass) < 5  # bounded: the gate is never released
        await asyncio.gather(install, return_exceptions=True)

        assert install.exception().translation_key == "ha_stopping"  # the clean stop, not a bare cancel
        assert session.stop_requested and "A" not in log  # nothing but the start went over: no data, no end marker
        assert not get_shared(hass).lock.locked() and get_shared(hass).flashing_address is None
        assert entry.runtime_data.session is None
        assert CONF_VERIFY_PENDING not in entry.data  # the old firmware is still on the sensor: nothing to check
        assert ir.async_get(hass).async_get_issue(DOMAIN, f"flash_failed_{MAC_A}") is None
        assert entry.runtime_data.last_flash["result"].startswith("cancelled")
        assert NON_CRITICAL not in caplog.text
        # the next start finds a consistent entry
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.runtime_data.session is None and CONF_VERIFY_PENDING not in entry.data
    finally:
        gate.set()
        [c.stop() for c in ctx]


async def test_ha_stopping_after_the_end_marker_keeps_the_marker_and_the_next_start_resumes(
    hass: HomeAssistant, enable_bluetooth, caplog
):
    """The image may be applied by now: no new Bluetooth work, the marker stays (unverified) and the next setup resumes."""
    entries, log, ctx = await setup_two(hass, None)
    release, patcher = hold_after_end_marker()
    try:
        entry = entries["A"]
        with patcher:
            install = start_install(hass, "update.sensor_a")
            await wait_for(
                lambda: entry.runtime_data.session is not None and entry.runtime_data.session.end_marker_sent
            )
            assert await stop_ha(hass) < 5
            await asyncio.gather(install, return_exceptions=True)
        assert install.cancelled()
        assert not get_shared(hass).lock.locked() and get_shared(hass).flashing_address is None
        marker = entry.data[CONF_VERIFY_PENDING]
        assert marker["expected"] == 0x59 and marker["unverified"] is True
        assert ir.async_get(hass).async_get_issue(DOMAIN, f"flash_failed_{MAC_A}") is None  # not a failure: undecided
        assert NON_CRITICAL not in caplog.text

        resumed, timer = capture_timers()  # the next start resumes the check from the marker
        with timer:
            assert await hass.config_entries.async_unload(entry.entry_id)
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
        assert len(resumed) == 1 and entry.runtime_data.session.expected == 0x59
        await run_resumed(hass, entry, resumed)
        assert CONF_VERIFY_PENDING not in entry.data
    finally:
        release.set()
        [c.stop() for c in ctx]


async def test_ha_stopping_drops_a_queued_flash_and_the_one_running(hass: HomeAssistant, enable_bluetooth, caplog):
    gate = asyncio.Event()
    entries, log, ctx = await setup_two(hass, gate)
    try:
        first = start_install(hass, "update.sensor_a")
        await wait_for(lambda: "A:started" in log)
        queued = start_install(hass, "update.sensor_b")
        await wait_for(lambda: len(get_shared(hass).waiting) == 1)

        assert await stop_ha(hass) < 5
        await asyncio.gather(first, queued, return_exceptions=True)

        assert queued.exception().translation_key == "ha_stopping"  # a clear refusal, not a bare cancel
        assert "B:started" not in log and "B" not in log  # the queued flash never ran
        assert not get_shared(hass).waiting and not get_shared(hass).lock.locked()
        assert CONF_VERIFY_PENDING not in entries["B"].data and entries["B"].runtime_data.session is None
        assert NON_CRITICAL not in caplog.text
    finally:
        gate.set()
        [c.stop() for c in ctx]


async def test_a_flash_that_gets_the_lock_while_ha_stops_does_not_start(hass: HomeAssistant, enable_bluetooth):
    entries, log, ctx = await setup_two(hass, None)
    try:
        shared = get_shared(hass)
        await shared.lock.acquire()
        install = start_install(hass, "update.sensor_b")
        await wait_for(lambda: len(shared.waiting) == 1)
        hass.set_state(CoreState.stopping)
        shared.lock.release()
        await asyncio.gather(install, return_exceptions=True)
        hass.set_state(CoreState.running)
        assert install.exception().translation_key == "ha_stopping"
        assert "B" not in log and not shared.lock.locked()
    finally:
        [c.stop() for c in ctx]


async def test_ha_stopping_cancels_the_background_work_and_a_waiting_batch(hass: HomeAssistant, enable_bluetooth):
    """A device poll and the batch flush are cancelled by the stop event, not left to the shutdown."""
    entries, log, ctx = await setup_two(hass, None)
    try:
        entry = entries["A"]
        store = entry.runtime_data
        entity = hass.data["entity_components"]["update"].get_entity("update.sensor_a")
        started = asyncio.Event()

        async def slow() -> None:
            started.set()
            await asyncio.sleep(3600)

        entity._spawn(slow(), "pvvx_ota test work", background=True)
        flush = hass.async_create_task(slow())
        store._flush = flush
        await started.wait()
        assert entity._work

        await stop_ha(hass)
        assert flush.cancelled() and not entity._work
        assert store._closed and entity._cancel_device_poll is None
    finally:
        [c.stop() for c in ctx]


async def test_ha_stopping_during_the_after_flash_work_puts_the_marker_back(hass: HomeAssistant, enable_bluetooth):
    """The settling read dropped the unconfirmed marker; a stop that cancels the work leaves it for the next start."""
    entries, log, ctx = await setup_two(hass, None)
    try:
        entry = entries["A"]
        store = entry.runtime_data
        entity = hass.data["entity_components"]["update"].get_entity("update.sensor_a")
        session = store.open_session(0x58, False)
        session.state = "settling"
        assert CONF_VERIFY_PENDING not in entry.data
        started = asyncio.Event()

        async def slow() -> None:
            started.set()
            await asyncio.sleep(3600)

        with patch.object(entity, "_async_after_flash_guarded", slow):
            entity._spawn(entity._async_after_settled(session), "pvvx_ota after-flash work")
            await started.wait()
            await stop_ha(hass)
        assert entry.data[CONF_VERIFY_PENDING]["state"] == "unconfirmed"
        assert entry.data[CONF_VERIFY_PENDING]["expected"] == 0x58

        # the next start: the first successful read settles the unconfirmed flash and runs the after-flash work again
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        entity = hass.data["entity_components"]["update"].get_entity("update.sensor_a")
        with patch("custom_components.pvvx_ota.store.ConfigStore.async_after_flash", AsyncMock()) as work:
            await entity._async_read_device()
            await hass.async_block_till_done()
        work.assert_awaited_once()
        assert CONF_VERIFY_PENDING not in entry.data
    finally:
        [c.stop() for c in ctx]


async def test_ha_stopping_at_the_last_status_read_writes_no_end_marker(hass: HomeAssistant, enable_bluetooth):
    """The status read right before the end marker is the last chance: a stop there keeps the old firmware."""
    entries, log, ctx = await setup_two(hass, None)
    reached = asyncio.Event()
    never = asyncio.Event()
    real_status = ota._status

    async def status(client, wt, where):
        if where.startswith("after the last block"):
            reached.set()
            await never.wait()
        await real_status(client, wt, where)

    try:
        entry = entries["A"]
        with patch("custom_components.pvvx_ota.ota._status", status):
            install = start_install(hass, "update.sensor_a")
            await asyncio.wait_for(reached.wait(), 10)
            session = entry.runtime_data.session
            assert session.transferring and not session.end_marker_sent
            assert await stop_ha(hass) < 5
            await asyncio.gather(install, return_exceptions=True)
        assert install.exception().translation_key == "ha_stopping"
        assert not session.end_marker_sent and not get_shared(hass).lock.locked()
        assert CONF_VERIFY_PENDING not in entry.data and entry.runtime_data.session is None
        assert ir.async_get(hass).async_get_issue(DOMAIN, f"flash_failed_{MAC_A}") is None
    finally:
        [c.stop() for c in ctx]


async def test_a_queued_flash_gets_ha_stopping_while_an_earlier_unconfirmed_session_is_pending(
    hass: HomeAssistant, enable_bluetooth
):
    """The end-marker check looks at the cancelled flash's own session, not at an earlier one with its end marker sent."""
    gate = asyncio.Event()
    entries, log, ctx = await setup_two(hass, gate)
    try:
        earlier = entries["B"].runtime_data.open_session(0x59, False)  # an earlier flash of B, unconfirmed
        earlier.end_marker_sent, earlier.state = True, "unconfirmed"
        first = start_install(hass, "update.sensor_a")
        await wait_for(lambda: "A:started" in log)
        queued = start_install(hass, "update.sensor_b")
        await wait_for(lambda: len(get_shared(hass).waiting) == 1)
        await stop_ha(hass)
        await asyncio.gather(first, queued, return_exceptions=True)
        assert queued.exception().translation_key == "ha_stopping"
    finally:
        gate.set()
        [c.stop() for c in ctx]
