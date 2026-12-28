"""Fixes of the follow-up reviews of 2026-11-28 (code review F1-F9 and leftovers, feature review N4, N6, N8, N10)."""

import asyncio
import inspect
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components.pvvx_ota import clock as clk
from custom_components.pvvx_ota import config as cfg
from custom_components.pvvx_ota import get_shared, pairing
from custom_components.pvvx_ota import update as upd
from custom_components.pvvx_ota.const import (
    CONF_AUTO_RESTORE_ENCRYPTION,
    CONF_CARRY_CALIB,
    CONF_LOST_CALIB,
    CONF_SNAPSHOT,
    CONF_VERIFY_PENDING,
    DOMAIN,
    PAIRING_PACKAGE_VERSION,
)
from custom_components.pvvx_ota.firmware import FirmwareSource
from custom_components.pvvx_ota.ota import FirmwareError, OtaLinkLost
from custom_components.pvvx_ota.store import ConfigStore, _CarryWork

from .fake_gatt import FakeClient
from .test_boundary_carry import NOT_CARRIED
from .test_clock import NOW_UTC, drift_setup, finish
from .test_config import UPDATE, fast_batch, issue, setup_cfg_entry  # noqa: F401
from .test_eep_boundary import CUSTOM_COEF, OLD_KEY, REPLACED, carried, sensor
from .test_lifecycle import HW0, flash
from .test_pin_pairing import PROXY, bonded_entry, esphome_node, node_entity, package_issue
from .test_repairs import start_flow
from .test_store_flash_edges import fail_coef_commands
from .test_unsettled_flash import (
    check_without_answer,
    failed_issue,
    same_side_sensor,
    unconfirmed_issue,
)
from .test_verify_in_progress import entity_of, flashed, start_check
from .test_verify_resume import capture_timers
from .translated import raises_key
from .waits import settle

# -- F1, F3: a second flash that fails early gives back what it took over ------------------------------------


async def unconfirmed_boundary(hass, coef=None):
    """A flash across the 5.7/5.8 boundary (encryption on) whose check got no answer: key and coefficients are carried."""
    client = sensor()
    if coef is not None:
        client.coef = coef
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    await flashed(hass, entry)
    entity, store = entity_of(hass), entry.runtime_data
    await check_without_answer(entity, store.session, expected=0x59)
    store.quiet_until = 0.0
    return client, entry, ctx, entity, store


FAILURES = {
    "link lost during the transfer": (
        lambda: patch.object(upd, "flash", AsyncMock(side_effect=OtaLinkLost("gone"))),
        "flash_failed_link_lost",
    ),
    "image download fails": (
        lambda: patch.object(
            FirmwareSource, "async_download_pinned", AsyncMock(side_effect=FirmwareError("bad image"))
        ),
        "flash_failed_download",
    ),
}


@pytest.mark.parametrize("failure", list(FAILURES))
async def test_a_second_flash_that_fails_early_puts_the_unconfirmed_state_back(
    failure, hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client, entry, ctx, entity, store = await unconfirmed_boundary(hass)
    try:
        patcher, key = FAILURES[failure]
        snapshot, marker = dict(store.snapshot), dict(entry.data[CONF_VERIFY_PENDING])
        assert marker["state"] == "unconfirmed" and carried(store) == OLD_KEY
        with patcher(), raises_key(key):
            await flash(hass)
        # unconfirmed again, with the key it held, the marker as it was and the issue
        assert store.session is not None and store.session.state == "unconfirmed" and carried(store) == OLD_KEY
        assert entity._unconfirmed == (0x59, False) and unconfirmed_issue(hass, entry)
        assert entry.data[CONF_VERIFY_PENDING] == marker and store.snapshot == snapshot
        # a read settles it: the key goes back
        await store.async_refresh()
        await hass.async_block_till_done()
        assert client.bindkey == OLD_KEY and cfg.get(client.cfg, "adv_crypto") == 1
        assert issue(hass, entry, REPLACED) is None and store.session is None
    finally:
        [c.stop() for c in ctx]


async def test_a_second_flash_that_fails_after_a_restart_keeps_the_coefficients_and_hands_them_over(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client, entry, ctx, entity, store = await unconfirmed_boundary(hass, CUSTOM_COEF)
    try:
        assert CONF_CARRY_CALIB in entry.data
        store.end_session(keep_persisted_calib=True)  # a restart: the memory is gone, the entry data stays
        assert store.session is None and entity._unconfirmed is not None
        with (
            patch.object(upd, "flash", AsyncMock(side_effect=OtaLinkLost("gone"))),
            raises_key("flash_failed_link_lost"),
        ):
            await flash(hass)
        assert CONF_CARRY_CALIB in entry.data  # not deleted by the failed flash
        assert store.session is not None and store.session.state == "unconfirmed" and store.session.carry_calib
        # the next flash gets them and writes them after its check
        client.marker_sent = False
        started, timer = capture_timers()
        with timer:
            await flash(hass)
        new = store.session
        assert new.inherited and new.carry_calib is not None and CONF_CARRY_CALIB in entry.data
        await entity._async_verify_after_flash(new)
        assert client.coef == CUSTOM_COEF and issue(hass, entry, NOT_CARRIED) is None
        assert CONF_CARRY_CALIB not in entry.data
    finally:
        [c.stop() for c in ctx]


async def test_a_flash_over_an_unconfirmed_one_after_a_restart_inherits_the_persisted_coefficients(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client, entry, ctx, entity, store = await unconfirmed_boundary(hass, CUSTOM_COEF)
    try:
        store.end_session(keep_persisted_calib=True)
        session = store.begin_flash(inherit=True)
        assert session.inherited and session.carry_calib is not None and CONF_CARRY_CALIB in entry.data
        await store.prepare_carry(AsyncMock(), store.raw, 0x59)  # the inherited carry is not what the sensor holds now
        assert session.carry_calib is not None and CONF_CARRY_CALIB in entry.data
    finally:
        [c.stop() for c in ctx]


# -- F2: a failed flash does not leave a fresh, unsettled snapshot -----------------------------------------------


async def test_a_flash_that_fails_early_puts_the_earlier_snapshot_back(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = FakeClient(cfg=HW0)
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0)
    try:
        store = entry.runtime_data
        store.take_snapshot()
        old = {**store.snapshot, "version": 0x55}  # an earlier flash, still waiting for Restore
        hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_SNAPSHOT: old})
        with (
            patch.object(upd, "flash", AsyncMock(side_effect=OtaLinkLost("gone"))),
            raises_key("flash_failed_link_lost"),
        ):
            await flash(hass)
        assert store.snapshot == old and store.session is None
    finally:
        [c.stop() for c in ctx]


async def test_a_flash_that_fails_early_settles_the_snapshot_it_took(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = FakeClient(cfg=HW0)
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0)
    try:
        store = entry.runtime_data
        hass.config_entries.async_update_entry(entry, data={k: v for k, v in entry.data.items() if k != CONF_SNAPSHOT})
        with (
            patch.object(upd, "flash", AsyncMock(side_effect=OtaLinkLost("gone"))),
            raises_key("flash_failed_link_lost"),
        ):
            await flash(hass)
        assert store.snapshot is not None and store.settled and not store.can_restore
        await store.async_request({"adv_interval": 40})  # a deliberate change a week later: Restore is not offered
        assert not store.can_restore
    finally:
        [c.stop() for c in ctx]


async def test_a_check_that_finds_the_old_version_settles_the_snapshot(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = same_side_sensor()
    client.flash_to = 0x58  # not applied
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        start = await flashed(hass, entry)
        store = entry.runtime_data
        assert not store.settled
        await (await start_check(entry, start))
        await hass.async_block_till_done()
        assert failed_issue(hass).translation_key == "flash_failed_wrong_version"
        assert store.settled and not store.can_restore
    finally:
        [c.stop() for c in ctx]


# -- F4: the carry-over waits for another sensor's flash instead of using up its attempts ---------------------------


async def test_the_carry_over_waits_for_the_flash_of_another_sensor(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        await flashed(hass, entry)
        store = entry.runtime_data
        await store.async_refresh()  # the post-flash block, as the version read leaves it
        shared = get_shared(hass)
        await shared.lock.acquire()
        shared.set_flashing(hass, "AA:BB:CC:00:00:99")  # another sensor's flash holds the lock
        task = hass.async_create_task(store.async_after_flash())
        await settle()
        assert not task.done()  # waiting, no attempt used up
        shared.set_flashing(hass, None)
        shared.lock.release()
        await task
        assert client.bindkey == OLD_KEY and cfg.get(client.cfg, "adv_crypto") == 1
        assert issue(hass, entry, REPLACED) is None
    finally:
        [c.stop() for c in ctx]


# -- F5: the package version watch is installed when the proxy shows up later ---------------------------------------


async def test_the_version_watch_is_installed_when_the_version_sensor_appears_later(hass: HomeAssistant):
    node = esphome_node(hass)  # an older package, or the node still starting: no version sensor yet
    entry = bonded_entry(hass)
    scanner = SimpleNamespace(name="proxy-1 (AA:BB:CC:DD:EE:FF)", source=PROXY)
    unloads: list = []
    entry.async_on_unload = unloads.append  # type: ignore[method-assign]
    with patch.object(pairing.bluetooth, "async_current_scanners", return_value=[scanner]):
        pairing.async_watch_package_version(hass, entry)
        assert package_issue(hass) is None
        version = node_entity(hass, node, "sensor", "pvvx package version", "version")  # the entity registry "create"
        hass.states.async_set(version, "1")
        await hass.async_block_till_done()
        assert package_issue(hass) is not None  # judged now, and the sensor is watched
        hass.states.async_set(version, str(PAIRING_PACKAGE_VERSION))
        await hass.async_block_till_done()
        assert package_issue(hass) is None
    for unsub in unloads:
        unsub()


async def test_the_version_watch_is_installed_when_the_proxys_scanner_appears_after_start(hass: HomeAssistant):
    node = esphome_node(hass)
    version = node_entity(hass, node, "sensor", "pvvx package version", "version")
    hass.states.async_set(version, "1")
    entry = bonded_entry(hass)
    scanner = SimpleNamespace(name="proxy-1 (AA:BB:CC:DD:EE:FF)", source=PROXY)
    unloads: list = []
    entry.async_on_unload = unloads.append  # type: ignore[method-assign]
    started: list = []
    with (
        patch.object(pairing, "async_at_started", lambda hass_, cb: started.append(cb) or (lambda: None)),
        patch.object(pairing.bluetooth, "async_current_scanners", return_value=[]),
    ):
        pairing.async_watch_package_version(hass, entry)
    assert package_issue(hass) is None and len(started) == 1
    with patch.object(pairing.bluetooth, "async_current_scanners", return_value=[scanner]):
        started[0](hass)  # Home Assistant has started: the proxy is a scanner now
    assert package_issue(hass) is not None
    hass.states.async_set(version, str(PAIRING_PACKAGE_VERSION))
    await hass.async_block_till_done()
    assert package_issue(hass) is None
    for unsub in unloads:
        unsub()


async def test_unloading_the_entry_stops_the_retries_of_the_version_watch(hass: HomeAssistant):
    node = esphome_node(hass)
    entry = bonded_entry(hass)
    scanner = SimpleNamespace(name="proxy-1 (AA:BB:CC:DD:EE:FF)", source=PROXY)
    unloads: list = []
    entry.async_on_unload = unloads.append  # type: ignore[method-assign]
    with patch.object(pairing.bluetooth, "async_current_scanners", return_value=[scanner]):
        pairing.async_watch_package_version(hass, entry)
        for unsub in unloads:
            unsub()
        version = node_entity(hass, node, "sensor", "pvvx package version", "version")
        hass.states.async_set(version, "1")
        await hass.async_block_till_done()
    assert package_issue(hass) is None


# -- F6: the repr of the carry work never shows the key --------------------------------------------------------------


def test_the_repr_of_the_carry_work_never_shows_the_key():
    work = _CarryWork(key=OLD_KEY, flag=True, calib=None, changes={"adv_interval": 16})
    text = repr(work)
    assert OLD_KEY.hex() not in text and repr(OLD_KEY) not in text and str(list(OLD_KEY)) not in text
    assert "key_done=False" in text and "adv_interval" in text  # the rest is still there


# -- F7: no flash while the after-flash work of a settled one is running ---------------------------------------------


async def test_a_flash_is_refused_while_the_after_flash_work_of_a_settled_flash_runs(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client, entry, ctx, entity, store = await unconfirmed_boundary(hass)
    try:
        gate = asyncio.Event()
        real = ConfigStore.async_after_flash

        async def slow(self):
            await gate.wait()
            await real(self)

        with patch.object(ConfigStore, "async_after_flash", slow):
            await store.async_refresh()  # the read settles the unconfirmed flash, its work starts and waits
            await settle()
            assert store.session is not None and store.session.state == "settling" and carried(store) == OLD_KEY
            with pytest.raises(ServiceValidationError, match="still pending"):
                await flash(hass)
            gate.set()
            await hass.async_block_till_done()
        assert store.session is None and client.bindkey == OLD_KEY
        assert not hasattr(entity, "_store")  # (N6) the entity keeps no second copy of the version
    finally:
        [c.stop() for c in ctx]


async def test_a_restart_case_settles_with_a_session_too(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client, entry, ctx, entity, store = await unconfirmed_boundary(hass, CUSTOM_COEF)
    try:
        store.end_session(keep_persisted_calib=True)  # no session after a restart
        gate = asyncio.Event()
        real = ConfigStore.async_after_flash

        async def slow(self):
            await gate.wait()
            await real(self)

        with patch.object(ConfigStore, "async_after_flash", slow):
            await store.async_refresh()
            await settle()
            assert store.session is not None and store.session.state == "settling"
            gate.set()
            await hass.async_block_till_done()
        assert store.session is None and client.coef == CUSTOM_COEF
    finally:
        [c.stop() for c in ctx]


# -- F8: one reference time for one clock reading ---------------------------------------------------------------------


async def test_the_offset_and_the_drift_measurement_use_the_middle_of_request_and_reply(
    hass: HomeAssistant, enable_bluetooth, freezer
):
    sim, entry, ctx = await drift_setup(hass, freezer, ppm=50.0)
    try:
        sim.client.on_clock_command = lambda req: (
            sim.now.__setitem__(0, sim.now[0] + 6) if req == b"\x23" else None
        )  # the round trip of the read takes 6 s
        await sim.read(hass, 25)
        mid = datetime.fromtimestamp(NOW_UTC.timestamp() + 25 * 3600 + 3, UTC)
        store = entry.runtime_data
        assert store.drift.last["at"] == mid.isoformat()  # the measurement
        assert store.last_clock_read["offset_s"] == store.last_clock_read["sensor_time"] - clk.local_epoch(
            dt_util.as_local(mid)
        )  # the offset: the same moment
    finally:
        await finish(hass, entry, ctx)


def test_the_drift_check_takes_no_second_host_time():
    from custom_components.pvvx_ota.drift import ClockDrift

    assert list(inspect.signature(ClockDrift.check).parameters) == ["self", "client", "reading", "now", "name"]


# -- F9: the quiet wait does not hold the shared lock -----------------------------------------------------------------


async def test_the_quiet_wait_of_a_flash_does_not_hold_the_shared_lock(
    hass: HomeAssistant, enable_bluetooth, fast_batch, monkeypatch
):
    monkeypatch.setattr("custom_components.pvvx_ota.store.POST_FLASH_QUIET", 30)
    entry, calls, ctx = await setup_cfg_entry(hass, FakeClient(cfg=HW0), hw=0)
    try:
        entry.runtime_data.quiet_until = asyncio.get_running_loop().time() + 25
        held: list[bool] = []
        real_sleep = asyncio.sleep

        async def fake_sleep(seconds, *args):
            if seconds > 1:
                held.append(get_shared(hass).lock.locked())  # other sensors read and write meanwhile
                entry.runtime_data.quiet_until = 0.0
                return
            await real_sleep(seconds, *args)

        with patch("custom_components.pvvx_ota.update.asyncio.sleep", fake_sleep), capture_timers()[1]:
            await flash(hass)
        assert held == [False]
    finally:
        [c.stop() for c in ctx]


# -- N3, N6 of the code review: the entity keeps no copies --------------------------------------------------------------


def test_the_verify_takes_only_the_session():
    assert list(inspect.signature(upd.PvvxUpdateEntity._async_verify_after_flash).parameters) == ["self", "session"]


async def test_the_installed_version_follows_the_entry_the_store_writes(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    entry, calls, ctx = await setup_cfg_entry(hass, FakeClient(cfg=HW0), hw=0)
    try:
        entity = entity_of(hass)
        assert isinstance(upd.PvvxUpdateEntity._version, property) and "_version" not in vars(entity)
        raw = bytearray(entry.runtime_data.raw)
        raw[1] = 0x57
        entry.runtime_data.set_raw(bytes(raw))
        assert entity.installed_version == "5.7" and entry.data["installed_version"] == 0x57
    finally:
        [c.stop() for c in ctx]


# -- N4: the lost calibration is shown and can be written back ------------------------------------------------------


async def lost_calibration(hass, monkeypatch):
    from .test_boundary_carry import flash_then_restart, run_resumed

    client = sensor()
    client.coef = CUSTOM_COEF
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    started, resumed = await flash_then_restart(hass, entry)
    state = {"on": True}
    fail_coef_commands(monkeypatch, state)
    await run_resumed(hass, entry, resumed)
    return client, entry, ctx, state


async def test_the_lost_offsets_are_named_in_the_issue_and_kept_until_written(
    hass: HomeAssistant, enable_bluetooth, fast_batch, monkeypatch
):
    client, entry, ctx, state = await lost_calibration(hass, monkeypatch)
    try:
        found = issue(hass, entry, NOT_CARRIED)
        assert found.is_fixable and found.translation_placeholders["temperature"] == "+1.50"
        assert found.translation_placeholders["humidity"] == "-2.00" and found.translation_placeholders["name"]
        assert CONF_LOST_CALIB in entry.data and CONF_CARRY_CALIB not in entry.data
        assert client.coef == client.default_coef
    finally:
        [c.stop() for c in ctx]


async def test_submit_in_the_repair_writes_the_offsets_back(
    hass: HomeAssistant, enable_bluetooth, fast_batch, monkeypatch
):
    client, entry, ctx, state = await lost_calibration(hass, monkeypatch)
    try:
        mgr, flow = await start_flow(hass, f"calibration_not_carried_{entry.entry_id}")
        assert flow["type"] == "form" and flow["step_id"] == "confirm"
        assert flow["description_placeholders"]["temperature"] == "+1.50"
        result = await mgr.async_configure(flow["flow_id"], {})  # the sensor still refuses
        assert result["type"] == "form" and result["errors"] == {"base": "write_failed"}
        assert issue(hass, entry, NOT_CARRIED) and CONF_LOST_CALIB in entry.data
        state["on"] = False
        result = await mgr.async_configure(flow["flow_id"], {})
        assert result["type"] == "create_entry"
        assert client.coef == CUSTOM_COEF and entry.runtime_data.calib.temp_offset == 1.5
        assert issue(hass, entry, NOT_CARRIED) is None and CONF_LOST_CALIB not in entry.data
    finally:
        [c.stop() for c in ctx]


async def test_the_repair_aborts_without_saved_offsets(hass: HomeAssistant, enable_bluetooth, fast_batch, monkeypatch):
    client, entry, ctx, state = await lost_calibration(hass, monkeypatch)
    try:
        hass.config_entries.async_update_entry(
            entry, data={k: v for k, v in entry.data.items() if k != CONF_LOST_CALIB}
        )
        mgr, flow = await start_flow(hass, f"calibration_not_carried_{entry.entry_id}")
        assert flow["type"] == "abort" and flow["reason"] == "cannot_restore"
        with raises_key("nothing_to_restore"):
            await entry.runtime_data.async_write_lost_calibration()
    finally:
        [c.stop() for c in ctx]


async def test_ignoring_the_issue_or_setting_an_offset_drops_the_saved_offsets(
    hass: HomeAssistant, enable_bluetooth, fast_batch, monkeypatch
):
    client, entry, ctx, state = await lost_calibration(hass, monkeypatch)
    try:
        ir.async_ignore_issue(hass, DOMAIN, f"calibration_not_carried_{entry.entry_id}", True)
        await hass.async_block_till_done()
        assert CONF_LOST_CALIB not in entry.data and issue(hass, entry, NOT_CARRIED) is None
    finally:
        [c.stop() for c in ctx]


async def test_an_offset_set_by_hand_drops_the_saved_offsets(
    hass: HomeAssistant, enable_bluetooth, fast_batch, monkeypatch
):
    client, entry, ctx, state = await lost_calibration(hass, monkeypatch)
    try:
        state["on"] = False
        await entry.runtime_data.async_set_calibration(temp_offset=0.5)
        assert CONF_LOST_CALIB not in entry.data and issue(hass, entry, NOT_CARRIED) is None
    finally:
        [c.stop() for c in ctx]


async def test_an_unknown_chip_type_cannot_name_the_offsets_and_a_lost_one_is_not_fixable(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    entry, calls, ctx = await setup_cfg_entry(hass, FakeClient(cfg=HW0), hw=0)
    try:
        store = entry.runtime_data
        coef = __import__("custom_components.pvvx_ota.calib", fromlist=["x"]).parse(bytes([0x25]) + CUSTOM_COEF)
        assert store.lost_offsets(coef) == {"temperature": "+1.50", "humidity": "-2.00"}
        unknown = type(coef)(coef.tk, coef.hk, coef.tz, coef.hz, coef.sensor_id, 99, coef.raw)
        assert store.lost_offsets(unknown) == {"temperature": "?", "humidity": "?"}
        store.calibration_not_carried(coef, writable=False)  # older firmware / other chip: nothing to write
        found = issue(hass, entry, NOT_CARRIED)
        assert not found.is_fixable and CONF_LOST_CALIB not in entry.data
        store.calibration_not_carried()  # nothing known at all
        assert issue(hass, entry, NOT_CARRIED).translation_placeholders["temperature"] == "?"
    finally:
        [c.stop() for c in ctx]


# -- N6, N8 of the feature review: translated texts whatever the signal; own reasons ------------------------------


async def test_a_weak_signal_keeps_the_translated_text_in_the_error_and_the_issue(
    hass: HomeAssistant, enable_bluetooth, fast_batch, caplog
):
    entry, calls, ctx = await setup_cfg_entry(hass, FakeClient(cfg=HW0), hw=0)
    try:
        caplog.set_level(logging.WARNING)
        with (
            patch.object(upd, "expected_path", return_value=("proxy-3", -88)),
            patch.object(upd, "flash", AsyncMock(side_effect=OtaLinkLost("gone"))),
            raises_key("flash_failed_link_lost"),
        ):
            await flash(hass)
        found = ir.async_get(hass).async_get_issue(DOMAIN, f"flash_failed_{entry.data['address']}")
        assert found.translation_key == "flash_failed_link_lost" and found.translation_placeholders == {
            "name": "ATC_000001"
        }
        assert "weak signal: -88 dBm via proxy-3" in caplog.text
    finally:
        [c.stop() for c in ctx]


async def test_a_failed_download_has_its_own_reason_in_the_error_and_the_issue(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    entry, calls, ctx = await setup_cfg_entry(hass, FakeClient(cfg=HW0), hw=0)
    try:
        with (
            patch.object(
                FirmwareSource, "async_download_pinned", AsyncMock(side_effect=FirmwareError("no route to host"))
            ),
            raises_key("flash_failed_download") as info,
        ):
            await flash(hass)
        assert "no route" not in str(info.value.translation_placeholders)  # the detail is in the log
        found = ir.async_get(hass).async_get_issue(DOMAIN, f"flash_failed_{entry.data['address']}")
        assert found.translation_key == "flash_failed_download"
        assert entry.runtime_data.last_flash["result"] == "failed: no route to host"
        # an image that does not fit the board (a file the user chose) keeps its own message
        assert flash_reason_of(FirmwareError("wrong board")) is None
    finally:
        [c.stop() for c in ctx]


def flash_reason_of(err):
    from custom_components.pvvx_ota.errors import flash_reason

    return flash_reason(err)


async def test_the_wrong_version_issue_names_both_versions(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = same_side_sensor()
    client.flash_to = 0x58
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x58)
    try:
        start = await flashed(hass, entry)
        await (await start_check(entry, start))
        await hass.async_block_till_done()
        found = failed_issue(hass)
        assert found.translation_key == "flash_failed_wrong_version"
        assert found.translation_placeholders == {"name": "ATC_000001", "found": "5.8", "expected": "5.9"}
    finally:
        [c.stop() for c in ctx]


# -- N10: Restore does not stay available with nothing to ignore ----------------------------------------------------------


async def test_encryption_left_off_by_the_option_does_not_keep_restore_available(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    from . import test_config as tc

    real = tc.MockConfigEntry

    def with_option(*a, **k):
        k["options"] = {**k.get("options", {}), CONF_AUTO_RESTORE_ENCRYPTION: False}
        return real(*a, **k)

    with patch.object(tc, "MockConfigEntry", with_option):
        entry, state, clients = await tc.post_flash(hass, crypto_before=True, has_key=True)
    store = entry.runtime_data
    assert cfg.get(state["cfg"], "adv_crypto") == 0  # left off on purpose
    assert store.settled and not store.can_restore
    assert issue(hass, entry, "settings_differ_after_flash") is None and issue(hass, entry, "reset_defaults") is None


async def test_a_reset_that_switched_encryption_off_still_offers_restore_with_the_option_off(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = FakeClient(cfg=cfg_with_crypto())
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, options={CONF_AUTO_RESTORE_ENCRYPTION: False})
    try:
        store = entry.runtime_data
        client.default_cfg = HW0
        await store.async_reset_defaults()
        assert issue(hass, entry, "reset_defaults") and not store.settled and store.can_restore
    finally:
        [c.stop() for c in ctx]


def cfg_with_crypto():
    return HW0[:1] + HW0[1:2] + cfg.apply(HW0, {"adv_crypto": 1}, 0, frozenset({"adv_crypto"}))
