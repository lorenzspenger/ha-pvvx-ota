"""With the option Offer unverified firmware off every way of flashing a verified version uses the pinned build; with it on,
pvvx's current one. Naming a version always means the pinned build."""

import hashlib
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.pvvx_ota import config as cfg
from custom_components.pvvx_ota import firmware_versions as fv
from custom_components.pvvx_ota.const import DOMAIN
from custom_components.pvvx_ota.diagnostics import async_get_config_entry_diagnostics
from custom_components.pvvx_ota.firmware import (
    FirmwareSource,
    build_date,
    choose_target,
    is_checked_build,
    pin_for,
)

from .test_beta import cat, setup_beta_entry
from .test_config import fast_batch, setup_cfg_entry  # noqa: F401
from .test_eep_boundary import OLD_KEY, carried, sensor
from .test_lifecycle import capture_verify
from .translated import raises_key

ENTITY = "update.atc_000001"
CHECKED = object()  # which download ran
CURRENT = object()


def date_of(version: int = 0x59) -> str:
    pin = pin_for(version, "ATC")
    assert pin is not None
    return build_date(pin)


async def setup(hass, catalog, options=None, hw=0):
    """A sensor on 5.9 and a record of which download each flash used."""
    used: list = []

    async def pinned(self, pin):
        used.append((CHECKED, pin.version, pin.commit))
        return image_of(0x0A)

    async def current(self, path, board=None, version=None):
        used.append((CURRENT, version, path))
        return image_of(0x0A)

    entry, _, ctx = await setup_beta_entry(hass, catalog, options=options, hw=hw)
    patches = patch.multiple(FirmwareSource, async_download=current, async_download_pinned=pinned)
    patches.start()
    return entry, used, [*ctx, patches]


def image_of(device_byte: int) -> bytes:
    from .test_ota import image

    fw = bytearray(image(500))
    fw[0x14] = device_byte
    return bytes(fw)


def stop(ctx):
    for c in reversed(ctx):
        c.stop()


def entity_of(hass):
    return hass.data["entity_components"]["update"].get_entity(ENTITY)


async def flash(hass, path: str, version: str | None = None):
    entity = entity_of(hass)
    if path == "install":
        # up to date sensors have no update to install, so call what HA calls after its own check
        await entity.async_install(version, False)
    elif path == "button":
        button = next(s for s in hass.states.async_entity_ids("button") if s.endswith("reflash_firmware"))
        await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
    else:
        data = {"entity_id": ENTITY} | ({} if version is None else {"version": version})
        await hass.services.async_call(DOMAIN, "flash_latest", data, blocking=True)


@pytest.mark.parametrize("path", ["install", "button", "flash_latest"])
@pytest.mark.parametrize(("option", "source"), [(False, CHECKED), (True, CURRENT)])
async def test_the_option_decides_which_build_is_flashed(hass: HomeAssistant, enable_bluetooth, path, option, source):
    entry, used, ctx = await setup(hass, cat(), options={"offer_unverified": option})
    try:
        await flash(hass, path)
        assert [u[0] for u in used] == [source] and used[0][1] == 0x59
        if source is CHECKED:
            assert used[0][2] == fv.RELEASE_COMMITS[0x59]
    finally:
        stop(ctx)


@pytest.mark.parametrize("option", [False, True])
@pytest.mark.parametrize("path", ["install", "flash_latest"])
async def test_a_named_verified_version_is_always_the_checked_build(
    hass: HomeAssistant, enable_bluetooth, option, path
):
    entry, used, ctx = await setup(hass, cat(), options={"offer_unverified": option})
    try:
        await flash(hass, path, "5.9")  # also the offered version
        assert used == [(CHECKED, 0x59, fv.RELEASE_COMMITS[0x59])]
    finally:
        stop(ctx)


@pytest.mark.parametrize("option", [False, True])
async def test_a_named_unverified_version_still_comes_from_the_catalog(hass: HomeAssistant, enable_bluetooth, option):
    catalog = cat(version=0x60, custom=["bin/ATC_v60.bin"])
    entry, used, ctx = await setup(hass, catalog, options={"offer_unverified": option})
    try:
        await flash(hass, "flash_latest", "6.0")
        assert used == [(CURRENT, 0x60, "bin/ATC_v60.bin")]
    finally:
        stop(ctx)


async def test_a_beta_is_flashed_as_before(hass: HomeAssistant, enable_bluetooth):
    catalog = cat(betaver=0x60, betafw=["bin/ATC_v60.bin"])
    entry, used, ctx = await setup(hass, catalog, options={"beta": True})
    try:
        await flash(hass, "flash_latest")
        assert used == [(CURRENT, 0x60, "bin/ATC_v60.bin")]
    finally:
        stop(ctx)


# -- a board without a checked build ---------------------------------------------------------------

NO_PIN = "bin/TH03ZBPS_v59.bin"  # in pvvx's list, but with no image at the pinned 5.9 commit


def test_a_board_without_a_checked_build_is_only_offered_with_the_option():
    catalog = cat(custom=[NO_PIN])
    if pin_for(0x59, "TH03ZBPS") is None:
        assert choose_target(catalog, 0, False) is None
    else:  # a later pin covers the board: then it is offered as that build
        assert choose_target(catalog, 0, False).pinned
    current = choose_target(catalog, 0, False, True)
    assert current.version == 0x59 and not current.pinned


def test_a_board_without_a_checked_build_still_gets_a_beta():
    catalog = cat(custom=["bin/NOSUCHBOARD_v59.bin"], betaver=0x60, betafw=["bin/NOSUCHBOARD_v60.bin"])
    target = choose_target(catalog, 0, True)
    assert target.is_beta and target.version == 0x60
    assert choose_target(cat(custom=["bin/NOSUCHBOARD_v59.bin"]), 0, True) is None


async def test_a_board_without_a_checked_build_is_refused(hass: HomeAssistant, enable_bluetooth):
    entry, used, ctx = await setup(hass, cat(custom=["bin/NOSUCHBOARD_v59.bin"]))
    try:
        assert hass.states.get(ENTITY).attributes["latest_version"] is None
        with raises_key("no_verified_firmware"):
            await flash(hass, "flash_latest")
        with raises_key("version_not_available"):
            await flash(hass, "flash_latest", "5.9")
        assert used == []
    finally:
        stop(ctx)


# -- what was flashed is recorded ------------------------------------------------------------------


def test_is_checked_build():
    sha = fv.IMAGES[0x59]["ATC"][0]
    assert is_checked_build(sha, 0x59, "ATC") is True
    assert is_checked_build("0" * 64, 0x59, "ATC") is False
    assert is_checked_build(sha, 0x59, "CGG1") is False  # another board's pinned image
    assert is_checked_build(sha, 0x60, "ATC") is None and is_checked_build(sha, None, "ATC") is None
    assert is_checked_build(sha, 0x59, None) is None and is_checked_build(sha, 0x59, "NOPE") is None


async def test_another_boards_image_forced_on_is_not_logged_as_the_checked_build(
    hass: HomeAssistant, enable_bluetooth, caplog
):
    caplog.set_level(logging.INFO)
    other = image_of(0x02)
    images = {"ATC": fv.IMAGES[0x59]["ATC"], "CGG1": (hashlib.sha256(other).hexdigest(), len(other))}
    entry, used, ctx = await setup(hass, cat())
    try:
        with (
            patch.dict(fv.IMAGES, {0x59: images}),
            patch.object(hass.config, "is_allowed_path", return_value=True),
            patch("pathlib.Path.stat", return_value=SimpleNamespace(st_size=len(other))),
            patch("pathlib.Path.read_bytes", return_value=other),
        ):
            await entity_of(hass).async_flash_file("/x/CGG1_v59.bin", skip_board_check=True)
        assert entry.runtime_data.last_flash["checked_build"] is False
        assert "the image is the checked build" not in caplog.text
    finally:
        stop(ctx)


# -- what the entity says --------------------------------------------------------------------------


@pytest.mark.parametrize("board", ["TH03ZBPS", "MC7CH", "ZB2TH01SHTC3"])
async def test_a_board_without_a_checked_build_says_why(hass: HomeAssistant, enable_bluetooth, board):
    unpinned = {name: pin for name, pin in fv.IMAGES[0x59].items() if name != board}
    with patch.dict(fv.IMAGES, {0x59: unpinned}):
        entry, used, ctx = await setup(hass, cat(custom=[f"bin/{board}_v59.bin"]))
        try:
            summary = hass.states.get(ENTITY).attributes["release_summary"]
            assert f"No checked build for {board}, so no update is offered." in summary
            assert summary.endswith("pvvx's current build.")  # not cut off at Home Assistant's 255 characters
            assert "Offer unverified firmware" in summary
        finally:
            stop(ctx)


async def test_release_notes_of_unknown_hardware_name_no_build(hass: HomeAssistant, enable_bluetooth):
    """pvvx's list has no image for hardware id 2 here, so nothing would be flashed."""
    entry, used, ctx = await setup(hass, cat(), hw=2)
    try:
        notes = await entity_of(hass).async_release_notes() or ""
        assert "flashes" not in notes and "current build" not in notes
        assert hass.states.get(ENTITY).attributes["release_summary"] is None
    finally:
        stop(ctx)


@pytest.mark.parametrize("checked", [True, False])
async def test_diagnostics_and_log_say_whether_it_was_the_checked_build(
    hass: HomeAssistant, enable_bluetooth, caplog, checked
):
    caplog.set_level(logging.INFO)
    sha = hashlib.sha256(image_of(0x0A)).hexdigest()
    images = {"ATC": (sha if checked else "0" * 64, len(image_of(0x0A)))}
    entry, used, ctx = await setup(hass, cat(), options={"offer_unverified": True})
    try:
        with patch.dict(fv.IMAGES, {0x59: images}):
            await flash(hass, "flash_latest")
        record = (await async_get_config_entry_diagnostics(hass, entry))["last_flash"]
        assert record["checked_build"] is checked and record["image_sha256"] == sha
        assert ("the image is the checked build of V5.9" in caplog.text) is checked
        assert ("a different build than the checked one of V5.9" in caplog.text) is not checked
    finally:
        stop(ctx)


# -- release notes name the build -------------------------------------------------------------------


def test_every_pinned_image_has_a_date():
    for version, boards in fv.IMAGES.items():
        for board in boards:
            pin = pin_for(version, board)
            assert pin is not None and pin.commit in fv.COMMIT_DATES and build_date(pin)


def test_the_date_is_written_out():
    with patch.dict(fv.COMMIT_DATES, {fv.RELEASE_COMMITS[0x59]: "2026-08-06"}):
        assert date_of() == "6 August 2026"


@pytest.mark.parametrize("installed", [0x57, 0x59])
@pytest.mark.parametrize("option", [False, True])
async def test_release_notes_name_the_build(hass: HomeAssistant, enable_bluetooth, installed, option):
    entry, used, ctx = await setup(hass, cat(), options={"offer_unverified": option})
    try:
        entity = entity_of(hass)
        entity._store_cfg.set_raw(bytes([0x55, installed]) + entity._store_cfg.raw[2:])
        notes = await entity.async_release_notes()
        action = "Reflash firmware" if installed == 0x59 else "Install"
        if option:
            assert f"{action} flashes pvvx's current build of V5.9." in notes
            assert f"may differ from the build of {date_of()}" in notes
        else:
            assert f"{action} flashes V5.9, build of {date_of()}" in notes
            assert "Offer unverified firmware on, you get pvvx's current build" in notes
    finally:
        stop(ctx)


async def test_release_notes_of_an_unverified_version_have_no_date(hass: HomeAssistant, enable_bluetooth):
    catalog = cat(version=0x60, custom=["bin/ATC_v60.bin"])
    entry, used, ctx = await setup(hass, catalog, options={"offer_unverified": True})
    try:
        notes = await entity_of(hass).async_release_notes()
        assert "Install flashes pvvx's current build of V6.0." in notes and "build of 2" not in notes
    finally:
        stop(ctx)


async def test_release_notes_of_a_beta_and_of_a_newer_sensor_name_no_build(hass: HomeAssistant, enable_bluetooth):
    catalog = cat(betaver=0x60, betafw=["bin/ATC_v60.bin"])
    entry, used, ctx = await setup(hass, catalog, options={"beta": True})
    try:
        assert "flashes" not in (await entity_of(hass).async_release_notes() or "")
        hass.config_entries.async_update_entry(entry, options={})
        await hass.async_block_till_done()
        entity = entity_of(hass)
        entity._store_cfg.set_raw(bytes([0x55, 0x60]) + entity._store_cfg.raw[2:])
        assert "flashes" not in (await entity.async_release_notes() or "")
    finally:
        stop(ctx)


async def test_key_and_settings_are_restored_after_pvvx_current_build(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    """The carry-over goes by the version number, so it also applies to a build that is not the checked one."""
    client = sensor(version=0x57, flash_to=0x59)
    entry, _, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57, options={"offer_unverified": True})
    try:
        before = cfg.get(client.cfg, "adv_interval")
        with (
            patch.object(FirmwareSource, "async_download", AsyncMock(return_value=image_of(0x0A))) as current,
            patch.object(FirmwareSource, "async_download_pinned", AsyncMock()) as pinned,
            capture_verify()[1],
        ):
            await entity_of(hass).async_install(None, False)
        assert current.called and not pinned.called
        assert carried(entry.runtime_data) == OLD_KEY
        await entity_of(hass)._async_verify_after_flash()
        assert client.cfg[1] == 0x59 and client.bindkey == OLD_KEY
        assert cfg.get(client.cfg, "adv_crypto") == 1 and cfg.get(client.cfg, "adv_interval") == before
    finally:
        stop(ctx)
