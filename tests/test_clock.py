"""Device clock: command 0x23 (local wall-clock seconds, like TelinkMiFlasher's Set Time)."""

import time
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import HomeAssistant

from custom_components.pvvx_ota import clock as clk
from custom_components.pvvx_ota.const import CONF_AUTO_CLOCK_SYNC
from custom_components.pvvx_ota.diagnostics import async_get_config_entry_diagnostics as get_diagnostics

from .fake_gatt import FakeClient
from .test_config import SAMPLE, ent, setup_cfg_entry

NOW_UTC = datetime(2026, 11, 23, 11, 0, 0, tzinfo=UTC)  # 12:00:00 in Berlin (CET, +1 h)
TARGET = int(NOW_UTC.timestamp()) + 3600


def test_local_epoch_adds_the_utc_offset():
    berlin_winter = NOW_UTC.astimezone(timezone(timedelta(hours=1)))
    berlin_summer = datetime(2026, 7, 1, 10, 0, 0, tzinfo=UTC).astimezone(timezone(timedelta(hours=2)))
    assert clk.local_epoch(berlin_winter) == int(NOW_UTC.timestamp()) + 3600
    assert clk.local_epoch(berlin_summer) == int(datetime(2026, 7, 1, 10, tzinfo=UTC).timestamp()) + 7200
    assert clk.local_epoch(NOW_UTC) == int(NOW_UTC.timestamp())  # UTC: no shift
    with pytest.raises(clk.ClockError):
        clk.local_epoch(datetime(2026, 1, 1))  # naive


def test_build_and_parse_bytes():
    assert clk.build_set(0x01020304) == bytes([0x23, 0x04, 0x03, 0x02, 0x01])  # little endian, as the web flasher
    assert clk.parse(bytes([0x23, 1, 0, 0, 0])) == clk.DeviceTime(1, None)
    assert clk.parse(bytes([0x23, 1, 0, 0, 0, 2, 0, 0, 0])) == clk.DeviceTime(1, 2)  # with the "last set" time
    for bad in (b"", b"\x23\x01", b"\x55" + bytes(8)):
        with pytest.raises(clk.ClockError):
            clk.parse(bad)
    for bad_time in (0, 2**32):
        with pytest.raises(clk.ClockError):
            clk.build_set(bad_time)


async def berlin(hass, freezer):
    await hass.config.async_set_time_zone("Europe/Berlin")
    freezer.move_to(NOW_UTC)


async def test_setup_sets_a_clock_that_is_far_off_in_the_same_connection(
    hass: HomeAssistant, enable_bluetooth, freezer
):
    await berlin(hass, freezer)
    client = FakeClient(cfg=SAMPLE)  # device time 0 (battery was changed)
    entry, calls, ctx = await setup_cfg_entry(hass, client)
    try:
        assert len(calls) == 1  # no extra connection for it
        assert client.time_writes == [clk.build_set(TARGET)]
        assert client.device_time == TARGET
        assert entry.runtime_data.last_clock["was_off_s"] == -TARGET
    finally:
        [c.stop() for c in ctx]


async def test_a_clock_within_tolerance_is_left_alone(hass: HomeAssistant, enable_bluetooth, freezer):
    await berlin(hass, freezer)
    client = FakeClient(cfg=SAMPLE)
    client.device_time = TARGET - 3
    entry, calls, ctx = await setup_cfg_entry(hass, client)
    try:
        assert client.time_writes == []
    finally:
        [c.stop() for c in ctx]


async def test_auto_sync_can_be_switched_off(hass: HomeAssistant, enable_bluetooth, freezer):
    await berlin(hass, freezer)
    client = FakeClient(cfg=SAMPLE)
    entry, calls, ctx = await setup_cfg_entry(hass, client, options={CONF_AUTO_CLOCK_SYNC: False})
    try:
        assert client.time_writes == []
    finally:
        [c.stop() for c in ctx]


async def test_clock_failure_never_breaks_the_connection(hass: HomeAssistant, enable_bluetooth):
    # no frozen time here: the reply timeout must really elapse
    client = FakeClient(cfg=SAMPLE)
    client.no_clock_reply = True
    with patch("custom_components.pvvx_ota.store.CLOCK_TIMEOUT", 0.05):
        entry, calls, ctx = await setup_cfg_entry(hass, client)
    try:
        assert hass.states.get(ent(hass, "number", "adv_interval")).state == "1.0"  # set up normally
    finally:
        [c.stop() for c in ctx]


async def test_sync_clock_button_always_sets_it(hass: HomeAssistant, enable_bluetooth, freezer):
    await berlin(hass, freezer)
    client = FakeClient(cfg=SAMPLE)
    client.device_time = TARGET  # already right
    entry, calls, ctx = await setup_cfg_entry(hass, client)
    try:
        assert client.time_writes == []
        await hass.services.async_call(
            "button", "press", {"entity_id": ent(hass, "button", "sync_clock")}, blocking=True
        )
        assert client.time_writes == [clk.build_set(TARGET)]  # forced
    finally:
        [c.stop() for c in ctx]


async def test_reboot_and_flash_connections_sync_too(hass: HomeAssistant, enable_bluetooth):
    # real time (the flash path has real sleeps): compare the written time with "now" within a few seconds
    from homeassistant.util import dt as dt_util

    await hass.config.async_set_time_zone("Europe/Berlin")
    client = FakeClient(cfg=SAMPLE[:11] + bytes([0, 0]))
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0)

    def written(i):
        return int.from_bytes(client.time_writes[i][1:5], "little")

    try:
        client.device_time = 0  # the clock was lost again
        store = entry.runtime_data
        with patch("custom_components.pvvx_ota.store.REBOOT_WATCH", 0.0):
            await store.async_reboot()
        assert abs(written(-1) - clk.local_epoch(dt_util.now())) <= 5 and client.reboots == 1
        n = len(client.time_writes)
        client.device_time = 0
        store.quiet_until = 0.0  # the reboot's quiet period is over (a flash is refused while it lasts)
        with patch("custom_components.pvvx_ota.flash_session.async_call_later"):
            await hass.services.async_call(
                "pvvx_ota", "flash_latest", {"entity_id": "update.atc_000001"}, blocking=True
            )
        assert len(client.time_writes) == n + 1 and client.writes  # synced in the flash's pre-read, then flashed
    finally:
        [c.stop() for c in ctx]


async def test_unverified_firmware_gets_no_clock_writes(hass: HomeAssistant, enable_bluetooth, freezer):
    await berlin(hass, freezer)
    old = FakeClient(cfg=bytes([0x55, 0x5A]) + SAMPLE[2:])
    entry, calls, ctx = await setup_cfg_entry(hass, old, version=0x5A)
    try:
        assert old.time_writes == []
    finally:
        [c.stop() for c in ctx]


async def version_read_writes(hass, options=None):
    client = FakeClient(cfg=SAMPLE)
    entry, calls, ctx = await setup_cfg_entry(hass, client, options=options)
    try:
        client.time_writes.clear()
        client.device_time = 0  # the clock was lost since the setup read
        entity = hass.data["entity_components"]["update"].get_entity("update.atc_000001")
        await entity._async_read_device()
        return client.time_writes, client
    finally:
        [c.stop() for c in ctx]


async def test_the_version_read_sets_the_clock_in_its_own_connection(hass: HomeAssistant, enable_bluetooth, freezer):
    await berlin(hass, freezer)
    writes, client = await version_read_writes(hass)
    assert writes == [clk.build_set(TARGET)] and client.device_time == TARGET


async def test_the_version_read_leaves_the_clock_alone_when_auto_sync_is_off(
    hass: HomeAssistant, enable_bluetooth, freezer
):
    await berlin(hass, freezer)
    writes, _ = await version_read_writes(hass, options={CONF_AUTO_CLOCK_SYNC: False})
    assert writes == []


async def test_clock_read_and_last_set_are_logged(hass: HomeAssistant, enable_bluetooth, freezer, caplog):
    caplog.set_level("DEBUG", logger="custom_components.pvvx_ota")
    await berlin(hass, freezer)
    client = FakeClient(cfg=SAMPLE)
    client.last_set = 0
    entry, calls, ctx = await setup_cfg_entry(hass, client)
    try:
        assert f"sensor time 0, last set never, offset {-TARGET} s" in caplog.text
        assert f"clock set (it was {-TARGET} s off; sensor last set: never)" in caplog.text
        assert "restarted" not in caplog.text  # this run had not set it before
        assert entry.runtime_data.last_clock_read["offset_s"] == -TARGET
        assert client.time_reads == 1  # the read only, no read-back
    finally:
        [c.stop() for c in ctx]


async def test_restart_since_the_last_set_is_reported(hass: HomeAssistant, enable_bluetooth, freezer, caplog):
    await berlin(hass, freezer)
    client = FakeClient(cfg=SAMPLE)
    client.last_set = 0
    entry, calls, ctx = await setup_cfg_entry(hass, client)
    try:
        assert client.last_set == TARGET
        client.reboot()
        caplog.clear()
        entity = hass.data["entity_components"]["update"].get_entity("update.atc_000001")
        await entity._async_read_device()
        assert "sensor last set: never; sensor restarted since the last set" in caplog.text
    finally:
        [c.stop() for c in ctx]


async def test_four_byte_reply_reports_not_reported(hass: HomeAssistant, enable_bluetooth, freezer, caplog):
    await berlin(hass, freezer)
    client = FakeClient(cfg=SAMPLE)  # no last_set field
    entry, calls, ctx = await setup_cfg_entry(hass, client)
    try:
        assert "sensor last set: not reported)" in caplog.text
        assert entry.runtime_data.last_clock_read["last_set"] is None
        assert "did not keep" not in caplog.text
    finally:
        [c.stop() for c in ctx]


async def test_a_clock_that_keeps_running_while_connected_is_not_a_warning(
    hass: HomeAssistant, enable_bluetooth, freezer, caplog
):
    """The sensor clock runs on during a connection (pvvx main_loop accumulates ticks). No read-back, so nothing to warn about."""
    caplog.set_level("DEBUG", logger="custom_components.pvvx_ota")
    await berlin(hass, freezer)
    client = FakeClient(cfg=SAMPLE)
    entry, calls, ctx = await setup_cfg_entry(hass, client)
    try:
        assert client.time_writes == [clk.build_set(TARGET)] and client.time_reads == 1
        assert not [r for r in caplog.records if r.name.startswith("custom_components.pvvx_ota") and r.levelno >= 30]
        assert "read back" not in caplog.text and "did not keep" not in caplog.text
    finally:
        [c.stop() for c in ctx]


def test_the_fake_clock_runs_while_connected():
    now = [1000.0]
    client = FakeClient(cfg=SAMPLE)
    client.time_source = lambda: now[0]
    client.device_time = 500
    now[0] += 10
    assert client.device_time == 510
    now[0] += 6  # a connection is open: the clock still counts
    assert client.device_time == 516


# ---- drift calibration (TelinkMiFlasher's method) -----------------------------------------------------------------

SET0 = 1_790_000_000  # a real local date for last_set


def utc_at(local_epoch_seconds):
    return datetime.fromtimestamp(local_epoch_seconds, UTC)


def test_drift_arithmetic():
    day2 = 2 * 86400
    reading = clk.DeviceTime(SET0 + day2 + 12, SET0)  # the sensor counted 12 s more than really passed
    d = clk.measure_drift(reading, utc_at(SET0 + day2), UTC)
    assert d is not None and d.problem is None and d.elapsed_s == day2 and d.offset_s == 12
    assert round(d.ppm, 2) == 69.44
    # TelinkMiFlasher: new_step = old_step * device_period / real_period
    assert clk.corrected_step(16_000_000, d) == round(16_000_000 * (day2 + 12) / day2) == 16_001_111
    assert clk.corrected_step(16_000_100, d) == round(16_000_100 * (day2 + 12) / day2)
    assert clk.build_step_write(16_000_833) == bytes([0x24]) + (833).to_bytes(2, "little", signed=True)
    assert clk.build_step_write(15_999_000) == bytes([0x24]) + (-1000).to_bytes(2, "little", signed=True)
    assert clk.parse_step(bytes([0x24]) + (16_000_833).to_bytes(4, "little")) == 16_000_833
    for bad in (b"", b"\x24\x00\x00", b"\x23" + bytes(4)):
        with pytest.raises(clk.ClockError):
            clk.parse_step(bad)
    for step in (clk.MIN_STEP - 1, clk.MAX_STEP + 1):
        with pytest.raises(clk.ClockError):
            clk.build_step_write(step)
    # not comparable: restart (0), not a date, no field, younger than 24 h
    assert clk.measure_drift(clk.DeviceTime(SET0 + day2, 0), utc_at(SET0 + day2), UTC) is None
    assert clk.measure_drift(clk.DeviceTime(5, 0x5FFFFFFF), utc_at(SET0 + day2), UTC) is None
    assert clk.measure_drift(clk.DeviceTime(SET0 + day2, None), utc_at(SET0 + day2), UTC) is None
    assert (
        clk.measure_drift(clk.DeviceTime(SET0 + 86400 + 12, SET0), utc_at(SET0 + 86399), UTC) is None
    )  # younger than 24 h
    assert clk.measure_drift(clk.DeviceTime(SET0 + 86400 + 12, SET0), utc_at(SET0 + 86400), UTC) is not None
    assert (
        clk.measure_drift(clk.DeviceTime(SET0 + day2 + 9, SET0), utc_at(SET0 + day2), UTC).problem == "offset too small"
    )
    assert (
        clk.measure_drift(clk.DeviceTime(SET0 + day2 + 1000, SET0), utc_at(SET0 + day2), UTC).problem == "implausible"
    )
    assert (
        clk.measure_drift(clk.DeviceTime(SET0 + day2, SET0), utc_at(SET0 + day2 + 3600), UTC).problem == "implausible"
    )  # a real period 1 h longer than the device counted
    assert clk.corrected_step(clk.MAX_STEP - 5, clk.Drift(172800.0, 80.0)) == clk.MAX_STEP  # clamped
    # fast sensors are plausible now: 1644 and 2450 ppm over 33 h, 5000 ppm still, 6000 ppm not
    hours33 = 33 * 3600
    for ppm, problem in ((1644, None), (2450, None), (-2450, None), (4999, None), (6000, "implausible")):
        drift = clk.Drift(float(hours33), ppm * hours33 / 1e6)
        assert drift.problem == problem, ppm
    fast = clk.Drift(float(hours33), 2450 * hours33 / 1e6)
    assert clk.corrected_step(clk.NOMINAL_STEP, fast) == clk.MAX_STEP  # sensor ahead: a larger step, at its limit
    assert clk.corrected_step(clk.NOMINAL_STEP, clk.Drift(float(hours33), -fast.offset_s)) == clk.MIN_STEP
    one_six = clk.Drift(float(hours33), 1644 * hours33 / 1e6)
    assert clk.NOMINAL_STEP < clk.corrected_step(clk.NOMINAL_STEP, one_six) < clk.MAX_STEP  # within the range


def last_set_local(local: datetime) -> int:
    """The ``last_set`` a sensor reports for a set at this local wall-clock time."""
    return int(local.replace(tzinfo=UTC).timestamp())


def test_drift_is_measured_in_utc_across_a_dst_change():
    tz = ZoneInfo("Europe/Berlin")
    # set 2026-07-01 12:00 CEST, read 2026-11-09 12:00 CET
    set_local = datetime(2026, 7, 1, 12, 0)
    now = datetime(2026, 11, 9, 12, 0, tzinfo=tz)  # after the change back on 2026-10-25
    real = now.timestamp() - datetime(2026, 7, 1, 12, 0, tzinfo=tz).timestamp()  # UTC difference: 131 days + 1 h
    assert real == 131 * 86400 + 3600
    last = last_set_local(set_local)
    # a sensor 20 ppm fast counted this much; the old local arithmetic would see 3600 s more offset (~ -318 ppm)
    counted = round(real * (1 + 20e-6))
    d = clk.measure_drift(clk.DeviceTime(last + counted, last), now, tz)
    assert d is not None and d.problem is None
    assert d.elapsed_s == real and abs(d.ppm - 20.0) < 0.1
    # the same window as seen in the local wall clock would have been rejected or wrongly accepted
    naive = clk.local_epoch(now) - last
    assert naive == 131 * 86400 and abs((counted - naive) / naive * 1e6 - 20.0) > 300


def test_a_100_day_window_over_a_dst_change_is_not_a_3600_s_error():
    tz = ZoneInfo("Europe/Berlin")
    last = last_set_local(datetime(2026, 7, 10, 8, 0))
    now = datetime(2026, 10, 28, 8, 0, tzinfo=tz)  # 110 days + 1 h in UTC, change back on 2026-10-25
    real = now.timestamp() - datetime(2026, 7, 10, 8, 0, tzinfo=tz).timestamp()
    d = clk.measure_drift(clk.DeviceTime(last + round(real), last), now, tz)
    assert d is not None and d.offset_s == 0 and d.problem == "offset too small"
    d = clk.measure_drift(clk.DeviceTime(last + round(real) + 40, last), now, tz)
    assert d is not None and d.offset_s == 40 and d.problem is None


def test_a_window_inside_one_dst_period_matches_the_local_arithmetic():
    tz = ZoneInfo("Europe/Berlin")
    last = last_set_local(datetime(2026, 7, 1, 12, 0))
    now = datetime(2026, 8, 20, 12, 0, tzinfo=tz)
    local_window = clk.local_epoch(now) - last
    d = clk.measure_drift(clk.DeviceTime(last + local_window + 30, last), now, tz)
    assert d is not None and d.elapsed_s == local_window == 50 * 86400 and d.offset_s == 30


def test_a_changed_time_zone_setting_does_not_shift_the_period():
    # the sensor was set when HA ran in Berlin (12:00 local); HA is now configured to New York.
    set_berlin = datetime(2026, 7, 1, 12, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    last = last_set_local(set_berlin.replace(tzinfo=None))
    ny = ZoneInfo("America/New_York")
    now = datetime(2026, 8, 20, 12, 0, tzinfo=ZoneInfo("Europe/Berlin")).astimezone(ny)
    # last_set is read in the configured zone (New York), so the baseline moves by the zone difference: the measurement
    # is the same one the new setting would give for a set made at 12:00 New York time, never a mix of two zones
    d = clk.measure_drift(clk.DeviceTime(last + 50 * 86400, last), now, ny)
    base = datetime(2026, 7, 1, 12, 0, tzinfo=ny)
    assert d is not None and d.elapsed_s == now.timestamp() - base.timestamp()


def test_a_set_inside_the_repeated_hour_is_rejected_not_misread():
    tz = ZoneInfo("Europe/Berlin")
    last = last_set_local(datetime(2026, 10, 25, 2, 30))  # 02:30 happens twice; the first (CEST) one is used
    now = datetime(2026, 10, 27, 2, 30, tzinfo=tz)
    real_first = now.timestamp() - datetime(2026, 10, 25, 2, 30, tzinfo=tz, fold=0).timestamp()
    d = clk.measure_drift(clk.DeviceTime(last + round(real_first), last), now, tz)
    assert d is not None and d.offset_s == 0
    # if it was really the second occurrence the sensor counted 1 h less: far beyond 5000 ppm on this window
    d = clk.measure_drift(clk.DeviceTime(last + round(real_first) - 3600, last), now, tz)
    assert d is not None and d.problem == "implausible"


class Drifting:
    """A sensor whose crystal runs fast, with a host clock the test moves (the fake follows it)."""

    def __init__(self, ppm=150.0, start=None):
        self.now = [NOW_UTC.timestamp() if start is None else start]
        self.client = FakeClient(cfg=SAMPLE)
        self.client.time_source = lambda: self.now[0]
        self.client.last_set = 0
        self.client.crystal_ppm = ppm

    def patches(self):
        """The integration's view of the time follows the simulated host; Home Assistant's own clock is not shifted (that
        would fire its timers, e.g. catalog retries)."""
        from homeassistant.util import dt as dt_util

        def moved():
            return datetime.fromtimestamp(self.now[0], UTC)

        return (
            patch.object(dt_util, "utcnow", moved),
            patch.object(dt_util, "now", lambda time_zone=None: moved().astimezone(dt_util.get_default_time_zone())),
        )

    @property
    def target(self):
        return TARGET + int(self.now[0] - NOW_UTC.timestamp())

    async def read(self, hass, hours):
        """Wait ``hours``, then run a connection that reads the clock (the version read)."""
        self.now[0] += hours * 3600
        entity = hass.data["entity_components"]["update"].get_entity("update.atc_000001")
        await entity._async_read_device()


async def finish(hass, entry, ctx):
    await hass.config_entries.async_unload(
        entry.entry_id
    )  # the update entity's catalog retry timer would outlive the test
    await hass.async_block_till_done()
    [c.stop() for c in ctx]


async def drift_setup(hass, freezer, options=None, **kw):
    await berlin(hass, freezer)
    sim = Drifting(**kw)
    started = list(sim.patches())
    for p in started:
        p.start()
    entry, calls, ctx = await setup_cfg_entry(hass, sim.client, options=options)
    return sim, entry, (*ctx, *started)


async def test_nothing_happens_before_24_hours_even_when_the_clock_is_11_s_off(
    hass: HomeAssistant, enable_bluetooth, freezer
):
    sim, entry, ctx = await drift_setup(hass, freezer, ppm=500.0)  # 11 s off after 6 h
    try:
        n = len(sim.client.time_writes)
        await sim.read(hass, 6)
        assert sim.client.step_commands == [] and sim.client.tick_step == 16_000_000
        assert len(sim.client.time_writes) == n  # within 60 s: left alone, so the window keeps growing
        assert entry.runtime_data.drift.last is None
    finally:
        await finish(hass, entry, ctx)


async def test_the_drift_is_measured_after_24_hours_across_connections_in_between(
    hass: HomeAssistant, enable_bluetooth, freezer
):
    sim, entry, ctx = await drift_setup(hass, freezer, ppm=200.0)  # 17 s per day
    try:
        n = len(sim.client.time_writes)
        for hours in (8, 8):
            await sim.read(hass, hours)  # refreshes, version reads: none of them sets the clock
        assert len(sim.client.time_writes) == n and sim.client.step_commands == []
        await sim.read(hass, 9)  # 25 h after the set
        assert (
            entry.runtime_data.drift.last["result"] == "adjusted"
            and entry.runtime_data.drift.last["elapsed_s"] == 25 * 3600
        )
        assert len(sim.client.time_writes) == n + 1 and sim.client.time_writes[-1] == clk.build_set(sim.target)
    finally:
        await finish(hass, entry, ctx)


async def test_the_clock_is_set_only_when_never_set_or_far_off(hass: HomeAssistant, enable_bluetooth, freezer):
    sim, entry, ctx = await drift_setup(hass, freezer, ppm=0.0)
    try:
        n = len(sim.client.time_writes)
        sim.client.device_time = sim.target + 30  # 30 s ahead: left alone
        await sim.read(hass, 1)
        assert len(sim.client.time_writes) == n
        sim.client.device_time = sim.target + 90  # beyond 60 s (a DST switch, a big drift)
        await sim.read(hass, 1)
        assert len(sim.client.time_writes) == n + 1
        sim.client.device_time = sim.target - 1
        sim.client.last_set = 0  # the sensor restarted: set at once, however close
        await sim.read(hass, 1)
        assert len(sim.client.time_writes) == n + 2
        sim.client.device_time = sim.target - 1
        sim.client.last_set = 12345  # not a date
        await sim.read(hass, 1)
        assert len(sim.client.time_writes) == n + 3
    finally:
        await finish(hass, entry, ctx)


async def test_a_board_without_last_set_keeps_the_old_5_second_rule(hass: HomeAssistant, enable_bluetooth, freezer):
    sim, entry, ctx = await drift_setup(hass, freezer, ppm=0.0)
    try:
        sim.client.last_set = None  # no TIME_ADJUST
        n = len(sim.client.time_writes)
        sim.client.device_time = sim.target + 4
        await sim.read(hass, 1)
        assert len(sim.client.time_writes) == n
        sim.client.device_time = sim.target + 6
        await sim.read(hass, 1)
        assert len(sim.client.time_writes) == n + 1 and sim.client.step_commands == []
    finally:
        await finish(hass, entry, ctx)


async def test_a_measured_drift_adjusts_the_tick_step(hass: HomeAssistant, enable_bluetooth, freezer, caplog):
    caplog.set_level("INFO", logger="custom_components.pvvx_ota")
    sim, entry, ctx = await drift_setup(hass, freezer, ppm=150.0)  # +150 ppm: 13 s fast per day
    try:
        await sim.read(hass, 49)  # 8.8 s ahead
        # 16 ticks per ppm: 50 ppm = 800 ticks (the integer second readings may be a second off)
        assert 2200 <= sim.client.tick_step - 16_000_000 <= 2500
        assert [c[0] for c in sim.client.step_commands] == [0x24, 0x24, 0x24]  # read, write, read-back
        assert "ppm over 49.0 h, tick step 16000000 -> 160" in caplog.text
        last = entry.runtime_data.drift.last
        assert last["result"] == "adjusted" and last["old_step"] == 16_000_000 and last["elapsed_s"] == 49 * 3600
        assert last["new_step"] == sim.client.tick_step
        assert sim.client.time_writes[-1] == clk.build_set(sim.target)  # a fresh baseline for the new rate
        data = (await get_diagnostics(hass, entry))["clock_drift"]
        assert data["result"] == "adjusted"
    finally:
        await finish(hass, entry, ctx)


async def test_the_second_round_is_exact(hass: HomeAssistant, enable_bluetooth, freezer):
    sim, entry, ctx = await drift_setup(hass, freezer, ppm=150.0)
    try:
        await sim.read(hass, 48)
        step = sim.client.tick_step
        assert step != 16_000_000
        n = len(sim.client.time_writes)
        await sim.read(hass, 48)  # corrected: 0 or 1 s off, nothing to do
        assert sim.client.tick_step == step and len(sim.client.time_writes) == n
        assert entry.runtime_data.drift.last["result"] == "offset too small"
    finally:
        await finish(hass, entry, ctx)


async def test_it_survives_a_home_assistant_restart(hass: HomeAssistant, enable_bluetooth, freezer):
    sim, entry, ctx = await drift_setup(hass, freezer, ppm=150.0)
    try:
        assert await hass.config_entries.async_reload(entry.entry_id)  # a new store: nothing in memory
        await hass.async_block_till_done()
        assert entry.runtime_data.drift.last is None
        await sim.read(hass, 49)
        assert entry.runtime_data.drift.last["result"] == "adjusted"
    finally:
        await finish(hass, entry, ctx)


async def test_a_set_by_another_tool_is_a_valid_baseline(hass: HomeAssistant, enable_bluetooth, freezer):
    sim, entry, ctx = await drift_setup(hass, freezer, ppm=150.0)
    try:
        sim.now[0] += 3600
        sim.client.device_time = sim.target  # someone else sets the right local time ...
        sim.client.last_set = sim.target  # ... and the sensor remembers when
        await sim.read(hass, 50)
        assert entry.runtime_data.drift.last["result"] == "adjusted"
        assert entry.runtime_data.drift.last["elapsed_s"] == 50 * 3600
    finally:
        await finish(hass, entry, ctx)


async def test_no_adjustment_after_a_sensor_restart(hass: HomeAssistant, enable_bluetooth, freezer):
    sim, entry, ctx = await drift_setup(hass, freezer, ppm=150.0)
    try:
        sim.client.reboot(stale=sim.client.device_time - 1000)  # last_set 0, clock stale
        await sim.read(hass, 50)
        assert sim.client.step_commands == [] and entry.runtime_data.drift.last is None
    finally:
        await finish(hass, entry, ctx)


async def test_an_implausible_drift_is_ignored(hass: HomeAssistant, enable_bluetooth, freezer):
    sim, entry, ctx = await drift_setup(hass, freezer, ppm=6000.0)
    try:
        await sim.read(hass, 50)
        assert sim.client.step_commands == [] and entry.runtime_data.drift.last["result"] == "implausible"
    finally:
        await finish(hass, entry, ctx)


async def test_the_step_is_clamped_to_the_command_range(hass: HomeAssistant, enable_bluetooth, freezer):
    sim, entry, ctx = await drift_setup(hass, freezer, ppm=2117.0)
    try:
        sim.client.tick_step = clk.MAX_STEP - 500  # near the end of the range; net +100 ppm, which needs 1600 ticks
        await sim.read(hass, 50)
        assert sim.client.tick_step == clk.MAX_STEP
        assert sim.client.step_commands[1] == clk.build_step_write(clk.MAX_STEP)
    finally:
        await finish(hass, entry, ctx)


async def test_a_fast_sensor_is_corrected(hass: HomeAssistant, enable_bluetooth, freezer, caplog):
    caplog.set_level("INFO", logger="custom_components.pvvx_ota")
    sim, entry, ctx = await drift_setup(hass, freezer, ppm=1644.0)
    try:
        n = len(sim.client.time_writes)
        await sim.read(hass, 33)
        info = entry.runtime_data.drift.last
        assert info["result"] == "adjusted" and clk.NOMINAL_STEP < sim.client.tick_step < clk.MAX_STEP
        assert "beyond the adjustable range" not in caplog.text
        assert len(sim.client.time_writes) == n + 1  # the clock is set again after the change
    finally:
        await finish(hass, entry, ctx)


async def test_a_drift_beyond_the_range_sets_the_step_to_its_limit_once(
    hass: HomeAssistant, enable_bluetooth, freezer, caplog
):
    caplog.set_level("INFO", logger="custom_components.pvvx_ota")
    sim, entry, ctx = await drift_setup(hass, freezer, ppm=2450.0)
    try:
        n = len(sim.client.time_writes)
        await sim.read(hass, 33)
        assert entry.runtime_data.drift.last["result"] == "adjusted"
        assert sim.client.tick_step == clk.MAX_STEP  # sensor ahead: a larger step
        assert sim.client.step_commands[1] == clk.build_step_write(clk.MAX_STEP)
        assert caplog.text.count("beyond the adjustable range") == 1
        assert len(sim.client.time_writes) == n + 1  # the clock is set again after the change
        # at the limit already: the next day nothing is written and nothing is logged at INFO
        commands = len(sim.client.step_commands)
        writes = len(sim.client.time_writes)
        await sim.read(hass, 33)
        assert entry.runtime_data.drift.last["result"] == "no change"
        assert caplog.text.count("beyond the adjustable range") == 1
        assert all(c[0] == clk.CMD_TADJUST and len(c) == 1 for c in sim.client.step_commands[commands:])  # reads only
        assert sim.client.tick_step == clk.MAX_STEP and len(sim.client.time_writes) >= writes
    finally:
        await finish(hass, entry, ctx)


async def test_a_slow_sensor_beyond_the_range_gets_the_smallest_step(hass: HomeAssistant, enable_bluetooth, freezer):
    sim, entry, ctx = await drift_setup(hass, freezer, ppm=-2450.0)
    try:
        await sim.read(hass, 33)
        assert entry.runtime_data.drift.last["result"] == "adjusted" and sim.client.tick_step == clk.MIN_STEP
    finally:
        await finish(hass, entry, ctx)


async def test_a_sensor_without_the_command_is_not_asked(hass: HomeAssistant, enable_bluetooth, freezer):
    sim, entry, ctx = await drift_setup(hass, freezer, ppm=150.0)
    try:
        sim.client.last_set = None  # 4 byte clock replies: no TIME_ADJUST in this build
        await sim.read(hass, 50)
        assert sim.client.step_commands == [] and entry.runtime_data.drift.last is None
    finally:
        await finish(hass, entry, ctx)


async def test_the_option_switches_the_calibration_off(hass: HomeAssistant, enable_bluetooth, freezer):
    sim, entry, ctx = await drift_setup(hass, freezer, options={CONF_AUTO_CLOCK_SYNC: False}, ppm=150.0)
    try:
        await sim.read(hass, 50)
        assert sim.client.step_commands == []
    finally:
        await finish(hass, entry, ctx)


async def test_a_read_back_mismatch_is_logged_and_not_retried(hass: HomeAssistant, enable_bluetooth, freezer, caplog):
    sim, entry, ctx = await drift_setup(hass, freezer, ppm=70.0)  # 12 s after 49 h: measured, not set
    try:
        sim.client.step_ignored = True  # answered, not kept
        await sim.read(hass, 49)
        assert sim.client.tick_step == 16_000_000
        assert "not retried" in caplog.text and entry.runtime_data.drift.last["result"] == "read-back mismatch"
        assert [c for c in caplog.records if c.levelno >= 30 and "tick step" in c.getMessage()]
        n = len(sim.client.step_commands)
        await sim.read(hass, 1)  # same day: no second attempt
        assert len(sim.client.step_commands) == n and entry.runtime_data.drift.last["result"] == "rate limited"
    finally:
        await finish(hass, entry, ctx)


async def test_no_answer_to_the_step_command_is_not_fatal(hass: HomeAssistant, enable_bluetooth):
    # real time: the reply timeout must really elapse
    sim = Drifting(ppm=150.0, start=time.time())
    started = list(sim.patches())
    for p in started:
        p.start()
    entry, calls, ctx = await setup_cfg_entry(hass, sim.client)
    try:
        sim.client.step_no_reply = True
        with patch("custom_components.pvvx_ota.drift.TIMEOUT", 0.05):
            await sim.read(hass, 49)
        assert entry.runtime_data.drift.last["result"].startswith("failed")
        assert hass.states.get(ent(hass, "number", "adv_interval")).state == "1.0"
    finally:
        await finish(hass, entry, (*ctx, *started))


async def test_a_step_outside_the_range_is_left_alone(hass: HomeAssistant, enable_bluetooth, freezer):
    sim, entry, ctx = await drift_setup(hass, freezer, ppm=150.0)
    try:
        sim.client.tick_step = 24_000_000  # not a 16 MHz timer
        sim.client.crystal_ppm = 500_225.0  # a 24 MHz timer 150 ppm fast, so the drift itself is plausible
        await sim.read(hass, 49)
        assert len(sim.client.step_commands) == 1 and entry.runtime_data.drift.last["result"] == "unexpected step"
    finally:
        await finish(hass, entry, ctx)


async def test_a_step_already_at_the_limit_is_not_written(hass: HomeAssistant, enable_bluetooth, freezer):
    sim, entry, ctx = await drift_setup(hass, freezer, ppm=2147.0)
    try:
        sim.client.tick_step = clk.MAX_STEP  # the clock still runs 100 ppm fast, nothing left to correct with
        await sim.read(hass, 50)
        assert [len(c) for c in sim.client.step_commands] == [1]  # the read only
        assert entry.runtime_data.drift.last["result"] == "no change"
    finally:
        await finish(hass, entry, ctx)


async def test_a_step_stored_as_something_else_sets_the_clock_again(
    hass: HomeAssistant, enable_bluetooth, freezer, caplog
):
    sim, entry, ctx = await drift_setup(hass, freezer, ppm=150.0)
    try:
        sim.client.step_stores = 16_000_123
        await sim.read(hass, 49)
        assert "not retried" in caplog.text and entry.runtime_data.drift.last["result"] == "read-back mismatch"
        assert sim.client.time_writes[-1] == clk.build_set(sim.target)  # the rate changed: set the clock again
    finally:
        await finish(hass, entry, ctx)


async def test_the_set_value_is_taken_at_the_write_not_at_the_read(hass: HomeAssistant, enable_bluetooth, freezer):
    """Time passes inside the drift check (the 0x24 operations): the clock is set to the time of the write."""
    sim, entry, ctx = await drift_setup(hass, freezer, ppm=200.0)
    try:
        sim.client.on_clock_command = lambda req: sim.now.__setitem__(0, sim.now[0] + 3) if req[:1] == b"\x24" else None
        await sim.read(hass, 49)
        assert entry.runtime_data.drift.last["result"] == "adjusted"
        assert [c[0] for c in sim.client.step_commands] == [0x24, 0x24, 0x24]
        assert sim.now[0] - (NOW_UTC.timestamp() + 49 * 3600) == 9  # three 0x24 operations, 3 s each
        assert sim.client.time_writes[-1] == clk.build_set(sim.target)  # the time at the write, not 9 s earlier
        assert sim.client.time_writes[-1] != clk.build_set(sim.target - 9)
    finally:
        await finish(hass, entry, ctx)
