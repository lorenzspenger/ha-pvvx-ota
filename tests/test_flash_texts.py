"""Flash failures: translated texts, the repair issue for a failed connection, the unverified end marker, the battery note and
the explicit request for the offered release."""

import logging
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir

from custom_components.pvvx_ota import ota
from custom_components.pvvx_ota import update as upd
from custom_components.pvvx_ota.const import DOMAIN
from custom_components.pvvx_ota.errors import flash_error, flash_reason, ha_error

from .fake_gatt import FakeClient
from .test_config import UPDATE, fast_batch, setup_cfg_entry  # noqa: F401
from .test_lifecycle import HW0, ISSUE, capture_verify, flash
from .test_ota import image
from .translated import raises_key


def issue(hass):
    return ir.async_get(hass).async_get_issue(DOMAIN, ISSUE)


def entity_of(hass):
    return hass.data["entity_components"]["update"].get_entity(UPDATE)


# -- R1: a timeout on the end-marker write may have been applied ----------------------------------------


def marker_timeout(real=ota._write):
    async def write(client, data, response, timeout):
        if data[:2] == b"\x02\xff":
            raise ota.OtaTimeout("GATT write timed out")
        await real(client, data, response, timeout)

    return write


async def test_an_end_marker_write_timeout_is_unverified_not_a_plain_timeout():
    sent = []
    with patch.object(ota, "_write", marker_timeout()), pytest.raises(ota.OtaUnverified, match="may or may not"):
        await ota.flash(FakeClient(), image(100), on_end_marker=lambda: sent.append(1))
    assert sent == [1]


async def test_a_data_block_timeout_stays_a_plain_timeout():
    async def write(client, data, response, timeout):
        raise ota.OtaTimeout("GATT write timed out")

    with patch.object(ota, "_write", write), pytest.raises(ota.OtaTimeout) as info:
        await ota.flash(FakeClient(), image(100))
    assert not isinstance(info.value, ota.OtaUnverified)


async def test_the_whole_flash_timing_out_after_the_end_marker_is_unverified(monkeypatch):
    monkeypatch.setattr(ota, "STALL_WINDOW", 60.0)
    with pytest.raises(ota.OtaUnverified):
        await ota.flash(FakeClient(after_marker="silent"), image(100), total_timeout=1.0)


async def test_the_whole_flash_timing_out_before_the_end_marker_is_a_timeout():
    with pytest.raises(ota.OtaTimeout) as info:
        await ota.flash(FakeClient(hang_write_at=3), image(100), write_timeout=60, total_timeout=0.3)
    assert not isinstance(info.value, ota.OtaUnverified)


async def test_an_end_marker_timeout_keeps_the_key_and_schedules_the_check(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = FakeClient(cfg=HW0)
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0)
    try:
        started, timer = capture_verify()
        with timer, patch.object(ota, "_write", marker_timeout()), raises_key("flash_failed_unverified"):
            await flash(hass)
        assert entry.runtime_data.last_flash["result"].startswith("unverified")
        assert len(started) == 1  # the version is read back like after a normal flash
        session = entry.runtime_data.session
        assert session is not None and session.end_marker_sent
        assert entity_of(hass).in_progress  # until that check ends
        assert issue(hass).translation_key == "flash_failed_unverified"
    finally:
        [c.stop() for c in ctx]


# -- U4: translated flash failures ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("err", "reason"),
    [
        (ota.OtaTimeout("x"), "timeout"),
        (ota.OtaLinkLost("x"), "link_lost"),
        (ota.OtaSlowLink("x"), "slow_link"),
        (ota.OtaUnverified("x"), "unverified"),
        (ota.OtaDeviceError("x"), None),
        (ota.FirmwareError("x"), None),
    ],
)
def test_the_flash_failure_classes_map_to_translation_keys(err, reason):
    assert flash_reason(err) == reason
    exc = flash_error("S", reason, "detail")
    assert exc.translation_key == ("flash_failed" if reason is None else f"flash_failed_{reason}")
    assert exc.translation_placeholders == ({"name": "S", "error": "detail"} if reason is None else {"name": "S"})


@pytest.mark.parametrize(
    ("err", "reason"),
    [
        (ota.OtaTimeout("flash timed out"), "timeout"),
        (ota.OtaLinkLost("the link failed during the transfer: BleakError"), "link_lost"),
        (ota.OtaSlowLink("link too slow (2.0 blocks/s)"), "slow_link"),
    ],
)
async def test_a_flash_failure_is_translated_in_the_error_and_the_issue_and_the_detail_stays_in_the_log(
    hass: HomeAssistant, enable_bluetooth, fast_batch, caplog, err, reason
):
    entry, calls, ctx = await setup_cfg_entry(hass, FakeClient(cfg=HW0), hw=0)
    try:
        with (
            patch.object(upd, "flash", AsyncMock(side_effect=err)),
            patch("custom_components.pvvx_ota.flash_session.async_call_later"),
            caplog.at_level(logging.WARNING),
            raises_key(f"flash_failed_{reason}") as info,
        ):
            await flash(hass)
        assert "error" not in info.value.translation_placeholders  # no English sentence inside the translated text
        found = issue(hass)
        assert found.translation_key == f"flash_failed_{reason}" and found.translation_placeholders == {
            "name": "ATC_000001"
        }
        assert str(err) in caplog.text
        assert str(err) in entry.runtime_data.last_flash["result"]
    finally:
        [c.stop() for c in ctx]


async def test_another_flash_failure_keeps_the_generic_text_with_the_detail(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    entry, calls, ctx = await setup_cfg_entry(hass, FakeClient(cfg=HW0), hw=0)
    try:
        with (
            patch.object(upd, "flash", AsyncMock(side_effect=ota.OtaDeviceError("Firmware CRC check"))),
            patch("custom_components.pvvx_ota.flash_session.async_call_later"),
            raises_key("flash_failed", error="Firmware CRC check"),
        ):
            await flash(hass)
        assert issue(hass).translation_key == "flash_failed"
        assert issue(hass).translation_placeholders["error"] == "Firmware CRC check"
    finally:
        [c.stop() for c in ctx]


async def test_a_weak_signal_does_not_cost_the_translated_text(hass: HomeAssistant, enable_bluetooth, fast_batch):
    entry, calls, ctx = await setup_cfg_entry(hass, FakeClient(cfg=HW0), hw=0)
    try:
        with (
            patch.object(upd, "flash", AsyncMock(side_effect=ota.OtaSlowLink("link too slow"))),
            patch.object(
                upd.UpdateEntity if False else type(entity_of(hass)),
                "_weak_signal_notice",
                return_value="weak signal: -80 dBm",
            ),
            patch("custom_components.pvvx_ota.flash_session.async_call_later"),
            raises_key("flash_failed_slow_link"),
        ):
            await flash(hass)
        found = issue(hass)
        assert found.translation_key == "flash_failed_slow_link" and found.translation_placeholders == {
            "name": "ATC_000001"
        }
        assert (
            "weak signal: -80 dBm" in entry.runtime_data.last_flash["result"]
        )  # the hint stays in the record and the log
    finally:
        [c.stop() for c in ctx]


# -- U3: a failure before the connection raises the issue too ------------------------------------------


async def test_a_flash_that_cannot_connect_raises_the_repair_issue(hass: HomeAssistant, enable_bluetooth, fast_batch):
    entry, calls, ctx = await setup_cfg_entry(hass, FakeClient(cfg=HW0), hw=0)
    try:
        refused = ha_error("not_connectable", name="ATC_000001", address="x", reason="out of range")
        assert issue(hass) is None
        with patch.object(upd, "async_connected", side_effect=refused), raises_key("not_connectable"):
            await flash(hass)
        found = issue(hass)
        assert found is not None and found.translation_key == "flash_failed_connect"
        assert found.translation_placeholders == {"name": "ATC_000001"}
        assert entry.runtime_data.last_flash["result"].startswith("failed before the transfer")
        assert not entity_of(hass).in_progress
    finally:
        [c.stop() for c in ctx]


async def test_a_refused_request_raises_no_repair_issue(hass: HomeAssistant, enable_bluetooth, fast_batch):
    entry, calls, ctx = await setup_cfg_entry(hass, FakeClient(cfg=HW0), hw=0)
    try:
        with (
            patch.object(type(entity_of(hass)), "_battery_voltage", return_value=2.0),
            raises_key("battery_low", HomeAssistantError),
        ):
            await flash(hass)
        assert issue(hass) is None
    finally:
        [c.stop() for c in ctx]


# -- U6: the skipped battery check is visible ----------------------------------------------------------


async def test_an_unknown_battery_is_shown_as_an_attribute_and_in_the_flash_record(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = FakeClient(cfg=HW0)
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0)
    try:
        entity = entity_of(hass)
        assert "without a battery check" in entity.extra_state_attributes["battery_check"]
        started, timer = capture_verify()
        with timer:
            await flash(hass)
        assert entry.runtime_data.last_flash["battery"].startswith("unknown, not checked")
        with patch.object(type(entity), "_battery_voltage", return_value=3.0):
            assert "battery_check" not in entity.extra_state_attributes
    finally:
        [c.stop() for c in ctx]


async def test_a_known_battery_leaves_no_note_in_the_flash_record(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client = FakeClient(cfg=HW0)
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0)
    try:
        started, timer = capture_verify()
        with timer, patch.object(type(entity_of(hass)), "_battery_voltage", return_value=3.0):
            await flash(hass)
        assert "battery" not in entry.runtime_data.last_flash
    finally:
        [c.stop() for c in ctx]


# -- R9: a verified release named by number is always the pinned build -----------------------------------------------------


async def test_asking_for_the_offered_release_needs_its_pinned_image(hass: HomeAssistant, enable_bluetooth, fast_batch):
    entry, calls, ctx = await setup_cfg_entry(hass, FakeClient(cfg=HW0), hw=0)
    try:
        entity = entity_of(hass)
        offered = entity.latest_version
        with patch.object(
            upd, "installable_versions", return_value=[]
        ):  # the table does not know the offered release yet
            with raises_key("version_not_available"):
                await entity._async_wanted(offered)
            with raises_key("version_not_available"):
                await entity._async_wanted("5.7")
    finally:
        [c.stop() for c in ctx]
