"""Services bitmap (command 0x00): parsing, storing, the clock-reply fallback, and the clock drift sensor that depends on it."""

import json
import struct
from types import SimpleNamespace

import pytest
from homeassistant.core import HomeAssistant

from custom_components.pvvx_ota import services as svc
from custom_components.pvvx_ota.const import CONF_CLOCK_LAST_SET, CONF_SERVICES, CONF_VERSION
from custom_components.pvvx_ota.diagnostics import async_get_config_entry_diagnostics

from .fake_gatt import FakeClient
from .test_config import SAMPLE, ent, setup_cfg_entry

TIME_ADJUST = 0x1000
SAMPLE_46 = bytes([0x55, 0x46]) + SAMPLE[2:]  # firmware 4.6: the bitmap has no time-adjust bit yet


def reply(services: int = 0x00B1, bsensors: int = 0) -> bytes:
    return struct.pack("<BBHHHII", 0, 0, 10, 0x59, 0x0101, services, bsensors)


# -- pure -----------------------------------------------------------------------------------------
def test_parse_reads_every_field_little_endian():
    dev = svc.parse(reply(0x00003FB1, 0x11))
    assert (dev.revision, dev.hw_version, dev.sw_version, dev.dev_spec_data) == (0, 10, 0x59, 0x0101)
    assert (dev.services, dev.bsensors) == (0x3FB1, 0x11)


def test_parse_is_defensive():
    assert svc.parse(reply()[:12]).bsensors is None  # a reply without the last field still has the bitmap
    for bad in (b"", b"\x00", reply()[:11], b"\x55" + reply()[1:]):
        with pytest.raises(svc.ServicesError):
            svc.parse(bad)


def test_service_names_decode_the_bits():
    assert svc.service_names(0x1001) == ["ota", "time_adjust"]
    assert svc.service_names(0x10000000) == ["bit28"]
    assert svc.service_names(0) == []


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({}, None),
        ({CONF_VERSION: 0x59, CONF_SERVICES: {"version": 0x59, "bitmap": TIME_ADJUST}}, True),
        ({CONF_VERSION: 0x59, CONF_SERVICES: {"version": 0x59, "bitmap": 0x00B1}}, False),
        # the bitmap before 4.7 means nothing: the clock reply decides
        ({CONF_VERSION: 0x46, CONF_SERVICES: {"version": 0x46, "bitmap": 0}, CONF_CLOCK_LAST_SET: True}, True),
        ({CONF_VERSION: 0x46, CONF_SERVICES: {"version": 0x46, "bitmap": TIME_ADJUST}}, None),
        # a bitmap read for another firmware version is stale
        ({CONF_VERSION: 0x59, CONF_SERVICES: {"version": 0x48, "bitmap": 0}}, None),
        ({CONF_VERSION: 0x59, CONF_SERVICES: {"version": 0x48, "bitmap": 0}, CONF_CLOCK_LAST_SET: True}, True),
        ({CONF_CLOCK_LAST_SET: False}, False),
        ({CONF_SERVICES: "garbage", CONF_CLOCK_LAST_SET: "x"}, None),
    ],
)
def test_has_time_adjust(data, expected):
    assert svc.has_time_adjust(SimpleNamespace(data=data)) is expected


# -- through the store ------------------------------------------------------------------------------
async def test_the_bitmap_is_read_once_in_the_setup_connection_and_stored(hass: HomeAssistant, enable_bluetooth):
    client = FakeClient(cfg=SAMPLE)
    client.last_set = 1_790_000_000
    entry, calls, ctx = await setup_cfg_entry(hass, client)
    try:
        assert len(calls) == 1 and client.dev_id_requests == 1  # no connection of its own
        assert entry.data[CONF_SERVICES] == {"version": 0x59, "bitmap": 0x00B1 | TIME_ADJUST}
        assert svc.has_time_adjust(entry) is True
        assert ent(hass, "sensor", "clock_drift") is not None
        await entry.runtime_data.async_refresh()
        assert client.dev_id_requests == 1  # known for this firmware version: not asked again
    finally:
        [c.stop() for c in ctx]


async def test_a_board_without_time_adjust_loses_the_drift_sensor(hass: HomeAssistant, enable_bluetooth):
    client = FakeClient(cfg=SAMPLE)  # no last_set: built without SERVICE_TIME_ADJUST
    entry, calls, ctx = await setup_cfg_entry(hass, client)
    try:
        assert entry.data[CONF_SERVICES]["bitmap"] & TIME_ADJUST == 0 and svc.has_time_adjust(entry) is False
        assert ent(hass, "sensor", "clock_drift") is not None  # unknown at the first setup: created, as before
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert ent(hass, "sensor", "clock_drift") is None  # removed; hardware version stays
        assert ent(hass, "sensor", "hw_ver") is not None
    finally:
        [c.stop() for c in ctx]


async def test_a_board_with_time_adjust_keeps_the_drift_sensor_on_reload(hass: HomeAssistant, enable_bluetooth):
    client = FakeClient(cfg=SAMPLE)
    client.last_set = 1_790_000_000
    entry, calls, ctx = await setup_cfg_entry(hass, client)
    try:
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert ent(hass, "sensor", "clock_drift") is not None
    finally:
        [c.stop() for c in ctx]


async def test_no_reply_or_a_short_reply_leaves_it_unknown_and_never_fails_the_read(
    hass: HomeAssistant, enable_bluetooth, monkeypatch
):
    monkeypatch.setattr("custom_components.pvvx_ota.store.CALIB_TIMEOUT", 0.05)
    for no_reply, length in ((True, 20), (False, 5)):
        client = FakeClient(cfg=SAMPLE)
        client.last_set = 1_790_000_000
        client.no_dev_id_reply, client.dev_id_length = no_reply, length
        entry, calls, ctx = await setup_cfg_entry(hass, client)
        try:
            assert CONF_SERVICES not in entry.data and entry.runtime_data.raw is not None  # the block was still read
            assert svc.has_time_adjust(entry) is True  # the clock reply says so
            assert ent(hass, "sensor", "clock_drift") is not None
        finally:
            [c.stop() for c in ctx]
            await hass.config_entries.async_unload(entry.entry_id)
            await hass.config_entries.async_remove(entry.entry_id)


async def test_firmware_before_4_7_uses_the_clock_reply_and_never_sends_0x00(hass: HomeAssistant, enable_bluetooth):
    client = FakeClient(cfg=SAMPLE_46)
    entry, calls, ctx = await setup_cfg_entry(hass, client, version=0x46)
    try:
        assert client.dev_id_requests == 0 and CONF_SERVICES not in entry.data
        assert entry.data[CONF_CLOCK_LAST_SET] is False and svc.has_time_adjust(entry) is False
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert ent(hass, "sensor", "clock_drift") is None
    finally:
        [c.stop() for c in ctx]


async def test_old_firmware_with_a_last_set_keeps_the_sensor(hass: HomeAssistant, enable_bluetooth):
    client = FakeClient(cfg=SAMPLE_46)
    client.last_set = 1_790_000_000
    entry, calls, ctx = await setup_cfg_entry(hass, client, version=0x46)
    try:
        assert svc.has_time_adjust(entry) is True
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert ent(hass, "sensor", "clock_drift") is not None
    finally:
        [c.stop() for c in ctx]


async def test_a_changed_firmware_version_reads_the_bitmap_again(hass: HomeAssistant, enable_bluetooth):
    client = FakeClient(cfg=SAMPLE)
    entry, calls, ctx = await setup_cfg_entry(hass, client)
    try:
        assert client.dev_id_requests == 1
        client.cfg = bytes([0x55, 0x58]) + SAMPLE[2:]  # flashed to another version
        client.services = 0x00B1 | TIME_ADJUST
        await entry.runtime_data.async_refresh()
        assert client.dev_id_requests == 2
        assert entry.data[CONF_SERVICES] == {"version": 0x58, "bitmap": 0x00B1 | TIME_ADJUST}
    finally:
        [c.stop() for c in ctx]


async def test_diagnostics_show_the_bitmap_and_its_names(hass: HomeAssistant, enable_bluetooth):
    client = FakeClient(cfg=SAMPLE)
    client.last_set = 1_790_000_000
    entry, calls, ctx = await setup_cfg_entry(hass, client)
    try:
        shown = json.loads(json.dumps(await async_get_config_entry_diagnostics(hass, entry), default=str))["services"]
        assert shown["bitmap"] == "0x000010B1"
        assert shown["version"] == 0x59 and shown["time_adjust"] is True
        assert "time_adjust" in shown["names"] and "ota" in shown["names"]
    finally:
        [c.stop() for c in ctx]
