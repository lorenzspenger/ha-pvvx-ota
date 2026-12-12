"""The Offer unverified firmware option: by default only the newest verified release is offered."""

from unittest.mock import patch

from homeassistant.core import HomeAssistant

from custom_components.pvvx_ota.const import CONF_VERSION, DOMAIN
from custom_components.pvvx_ota.firmware import FirmwareSource, choose_target

from .test_beta import cat, setup_beta_entry
from .test_ota import image
from .translated import raises_key

NEW = {"version": 0x60, "custom": ["bin/ATC_v60.bin", "bin/MHO_C401_v60.bin", "?", "bin/MHO_C401N_v60.bin"]}


def test_a_verified_catalog_release_is_offered_as_before():
    t = choose_target(cat(), 0, False)
    assert t.version == 0x59 and not t.pinned and t.held_back is None


def test_an_unverified_catalog_release_is_held_back_for_the_newest_verified_one():
    t = choose_target(cat(**NEW), 0, False)
    assert t.version == 0x59 and t.pinned and t.held_back == 0x60 and not t.is_beta


def test_the_option_offers_the_catalog_release():
    t = choose_target(cat(**NEW), 0, False, True)
    assert t.version == 0x60 and not t.pinned and t.held_back is None


def test_without_a_verified_image_for_the_board_nothing_is_offered():
    assert choose_target(cat(**NEW), 2, False) is None  # hardware id 2 has no image at all
    other = cat(version=0x60, custom=["bin/NOSUCHBOARD_v60.bin"])
    assert choose_target(other, 0, False) is None  # a board the pinned table does not know
    assert choose_target(other, 0, False, True).version == 0x60  # with the option the catalog decides


def test_a_beta_does_not_need_the_option():
    t = choose_target(cat(**NEW, betaver=0x61, betafw=["bin/ATC_v61.bin"]), 0, True)
    assert t.is_beta and t.version == 0x61


async def test_default_offers_and_flashes_the_pinned_verified_release(hass: HomeAssistant, enable_bluetooth):
    pinned_downloads = []

    async def download_pinned(self, pin):
        pinned_downloads.append(pin.version)
        return image(500)

    with patch.object(FirmwareSource, "async_download_pinned", download_pinned):
        entry, downloads, ctx = await setup_beta_entry(hass, cat(**NEW))
        try:
            st = hass.states.get("update.atc_000001")
            assert st.attributes["latest_version"] == "5.9" and st.state == "off"
            assert st.attributes["unverified_firmware_option"] is False
            assert "V6.0 is out but not verified yet" not in (st.attributes["release_summary"] or "")  # up to date
            await hass.services.async_call(DOMAIN, "flash_latest", {"entity_id": "update.atc_000001"}, blocking=True)
            assert pinned_downloads == [0x59] and downloads == []
            entry.runtime_data.end_session()
            entry.runtime_data.quiet_until = 0.0
            # an explicit 5.9 takes the same pinned path
            await hass.services.async_call(
                DOMAIN, "flash_latest", {"entity_id": "update.atc_000001", "version": "5.9"}, blocking=True
            )
            assert pinned_downloads == [0x59, 0x59] and downloads == []
        finally:
            [c.stop() for c in ctx]


async def test_the_option_offers_and_flashes_the_unverified_release(hass: HomeAssistant, enable_bluetooth):
    entry, downloads, ctx = await setup_beta_entry(hass, cat(**NEW), options={"offer_unverified": True})
    try:
        st = hass.states.get("update.atc_000001")
        assert st.attributes["latest_version"] == "6.0" and st.state == "on"
        assert st.attributes["unverified_firmware_option"] is True
        assert "newer than this integration knows" in st.attributes["release_summary"]
        await hass.services.async_call(DOMAIN, "flash_latest", {"entity_id": "update.atc_000001"}, blocking=True)
        assert downloads == ["bin/ATC_v60.bin"]
    finally:
        [c.stop() for c in ctx]


async def test_a_sensor_below_the_verified_release_is_told_why_it_stops_there(hass: HomeAssistant, enable_bluetooth):
    entry, downloads, ctx = await setup_beta_entry(hass, cat(**NEW))
    try:
        entity = hass.data["entity_components"]["update"].get_entity("update.atc_000001")
        hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_VERSION: 0x58})
        assert "V6.0 is out but not verified yet; offering V5.9" in entity.release_summary
        assert entity.latest_version == "5.9"
    finally:
        [c.stop() for c in ctx]


async def test_nothing_is_offered_for_a_board_without_a_verified_image(hass: HomeAssistant, enable_bluetooth):
    entry, downloads, ctx = await setup_beta_entry(hass, cat(version=0x60, custom=["bin/NOSUCHBOARD_v60.bin"]))
    try:
        assert hass.states.get("update.atc_000001").attributes["latest_version"] is None
        with raises_key("no_verified_firmware"):
            await hass.services.async_call(DOMAIN, "flash_latest", {"entity_id": "update.atc_000001"}, blocking=True)
        assert downloads == []
    finally:
        [c.stop() for c in ctx]


async def test_a_named_unverified_version_still_works_with_the_option_off(hass: HomeAssistant, enable_bluetooth):
    entry, downloads, ctx = await setup_beta_entry(hass, cat(**NEW))
    try:
        await hass.services.async_call(
            DOMAIN, "flash_latest", {"entity_id": "update.atc_000001", "version": "6.0"}, blocking=True
        )
        assert downloads == ["bin/ATC_v60.bin"]
    finally:
        [c.stop() for c in ctx]


async def test_a_newer_sensor_is_never_downgraded_without_a_version(hass: HomeAssistant, enable_bluetooth):
    entry, downloads, ctx = await setup_beta_entry(hass, cat(version=0x62, custom=NEW["custom"]))
    try:
        hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_VERSION: 0x61})
        entity = hass.data["entity_components"]["update"].get_entity("update.atc_000001")
        assert entity.latest_version == "5.9"
        for call in (
            lambda: hass.services.async_call(DOMAIN, "flash_latest", {"entity_id": "update.atc_000001"}, blocking=True),
            lambda: entity.async_install(None, False),
        ):
            with raises_key("installed_newer_than_offered"):
                await call()
        assert downloads == []
    finally:
        [c.stop() for c in ctx]


async def test_the_installed_catalog_release_is_flashed_again_instead_of_a_downgrade(
    hass: HomeAssistant, enable_bluetooth
):
    entry, downloads, ctx = await setup_beta_entry(hass, cat(**NEW))
    try:
        entity = hass.data["entity_components"]["update"].get_entity("update.atc_000001")
        plan = entity._latest_plan(cat(**NEW), 0x60, 0)
        assert plan.version == 0x60 and not plan.pinned
        assert entity._latest_plan(cat(**NEW), 0x58, 0).version == 0x59  # below the offered one: the pinned release
    finally:
        [c.stop() for c in ctx]


async def test_the_held_back_hint_shows_next_to_the_beta_note(hass: HomeAssistant, enable_bluetooth):
    entry, downloads, ctx = await setup_beta_entry(hass, cat(**NEW), options={"beta": True})
    try:
        hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_VERSION: 0x58})
        entity = hass.data["entity_components"]["update"].get_entity("update.atc_000001")
        assert "staying on stable" in entity.release_summary
        assert "V6.0 is out but not verified yet" in entity.release_summary
    finally:
        [c.stop() for c in ctx]


async def test_a_named_catalog_release_works_while_a_beta_is_offered(hass: HomeAssistant, enable_bluetooth):
    entry, downloads, ctx = await setup_beta_entry(
        hass, cat(**NEW, betaver=0x61, betafw=["bin/ATC_v61.bin"]), options={"beta": True}
    )
    try:
        entity = hass.data["entity_components"]["update"].get_entity("update.atc_000001")
        assert await entity._async_wanted("6.0") == 0x60  # unverified catalog release: its image from the catalog
        await hass.services.async_call(
            DOMAIN, "flash_latest", {"entity_id": "update.atc_000001", "version": "6.0"}, blocking=True
        )
        assert downloads == ["bin/ATC_v60.bin"]
    finally:
        [c.stop() for c in ctx]


async def test_a_named_verified_catalog_release_uses_the_pinned_image_with_beta_on(
    hass: HomeAssistant, enable_bluetooth
):
    pinned_downloads = []

    async def download_pinned(self, pin):
        pinned_downloads.append(pin.version)
        return image(500)

    with patch.object(FirmwareSource, "async_download_pinned", download_pinned):
        entry, downloads, ctx = await setup_beta_entry(
            hass, cat(betaver=0x60, betafw=["bin/ATC_v60.bin"]), options={"beta": True}
        )
        try:
            await hass.services.async_call(
                DOMAIN, "flash_latest", {"entity_id": "update.atc_000001", "version": "5.9"}, blocking=True
            )
            assert pinned_downloads == [0x59] and downloads == []
        finally:
            [c.stop() for c in ctx]


async def test_a_sensor_on_a_newer_beta_is_not_downgraded_by_a_request_without_a_version(
    hass: HomeAssistant, enable_bluetooth
):
    entry, downloads, ctx = await setup_beta_entry(hass, cat())  # catalog 5.9 (verified), no beta offered
    try:
        hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_VERSION: 0x60})
        entity = hass.data["entity_components"]["update"].get_entity("update.atc_000001")
        with raises_key("installed_newer_than_offered"):
            await hass.services.async_call(DOMAIN, "flash_latest", {"entity_id": "update.atc_000001"}, blocking=True)
        with raises_key("installed_newer_than_offered"):
            await entity.async_install(None, False)
        assert downloads == []
    finally:
        [c.stop() for c in ctx]
