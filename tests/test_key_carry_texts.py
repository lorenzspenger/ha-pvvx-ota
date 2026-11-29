"""R2/R8 (the carried key is retried, a lost reply to a key write is read back), P5 (the PIN erased by a flash across
5.7/5.8 is reported) and E2 (the encryption texts agree). Keys never appear in logs, issues, state or exceptions."""

import json
import logging
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir

from custom_components.pvvx_ota import config as cfg
from custom_components.pvvx_ota import store as store_mod
from custom_components.pvvx_ota.const import CONF_PIN_BONDED, DOMAIN
from custom_components.pvvx_ota.diagnostics import async_get_config_entry_diagnostics
from custom_components.pvvx_ota.ota import NotPvvxError, OtaError

from .fake_gatt import FakeClient
from .test_config import KEY, SAMPLE, UPDATE, fast_batch, issue, setup_cfg_entry  # noqa: F401
from .test_eep_boundary import OLD_KEY, REPLACED, carried, sensor
from .test_lifecycle import flash
from .test_review_gaps import boundary_flash
from .translated import raises_key

OTHER_KEY = bytes(range(101, 117))
SECRETS = (OLD_KEY.hex(), OTHER_KEY.hex(), KEY, str(list(OLD_KEY)), repr(OLD_KEY))


async def assert_no_key_anywhere(hass, entry, caplog, *keys):
    keys = keys or SECRETS
    blob = caplog.text + json.dumps(await async_get_config_entry_diagnostics(hass, entry), default=str)
    blob += json.dumps(dict(entry.data), default=str) + repr(hass.states.get(UPDATE).attributes)
    for issue_ in ir.async_get(hass).issues.values():
        blob += repr(issue_.translation_placeholders) + repr(issue_.data)
    for key in keys:
        assert key not in blob


# -- R2 ---------------------------------------------------------------------------------------------------------


async def test_the_key_is_kept_between_attempts_and_dropped_when_it_is_written(
    hass: HomeAssistant, enable_bluetooth, fast_batch, caplog
):
    caplog.set_level(logging.DEBUG)
    client, entry, ctx, entity = await boundary_flash(hass)
    try:
        store = entry.runtime_data
        real, seen = store_mod.ConfigStore._session, []

        def session(self, *args, **kwargs):
            seen.append(carried(store))  # what the session still carries when each attempt starts
            if len(seen) < 3:
                raise OtaError("connect failed")
            return real(self, *args, **kwargs)

        with patch.object(store_mod.ConfigStore, "_session", session):
            await entity._async_verify_after_flash()
        assert seen[:3] == [OLD_KEY] * 3  # the key survives two failed attempts
        assert client.bindkey == OLD_KEY and cfg.get(client.cfg, "adv_crypto") == 1
        assert issue(hass, entry, REPLACED) is None and carried(store) is None
        await assert_no_key_anywhere(hass, entry, caplog)
    finally:
        [c.stop() for c in ctx]


async def test_the_write_back_gives_up_after_the_bounded_attempts_and_drops_the_key(
    hass: HomeAssistant, enable_bluetooth, fast_batch, caplog
):
    caplog.set_level(logging.DEBUG)
    client, entry, ctx, entity = await boundary_flash(hass)
    try:
        store = entry.runtime_data
        calls = []

        def session(self, *args, **kwargs):
            calls.append(1)
            raise OtaError("connect failed")

        with patch.object(store_mod.ConfigStore, "_session", session):
            await entity._async_verify_after_flash()
        assert 3 <= len(calls) <= 4  # three write-back attempts (and no more), the settings batch may add one
        assert client.bindkey != OLD_KEY and issue(hass, entry, REPLACED)
        assert carried(store) is None  # given up: the key is dropped at the end of the post-flash work
        await assert_no_key_anywhere(hass, entry, caplog)
    finally:
        [c.stop() for c in ctx]


async def test_a_flag_write_that_keeps_failing_raises_restore_failed_and_keeps_the_flag_only_restore_open(
    hass: HomeAssistant, enable_bluetooth, fast_batch, caplog
):
    caplog.set_level(logging.DEBUG)
    client, entry, ctx, entity = await boundary_flash(hass)
    try:
        calls = []

        async def refuse(*args, **kwargs):
            calls.append(1)
            raise OtaError("settings write failed")

        with patch.object(store_mod, "write_cfg", refuse):
            await entity._async_verify_after_flash()
        assert len(calls) >= 3  # retried
        assert client.bindkey == OLD_KEY and cfg.get(client.cfg, "adv_crypto") == 0
        assert issue(hass, entry, REPLACED) is None and issue(hass, entry, "encryption_restore_failed")
        await entry.runtime_data._restore_encryption({"crypto": 1})  # not blocked by a "key replaced" issue
        assert cfg.get(client.cfg, "adv_crypto") == 1 and issue(hass, entry, "encryption_restore_failed") is None
        await assert_no_key_anywhere(hass, entry, caplog)
    finally:
        [c.stop() for c in ctx]


async def test_a_flag_write_that_fails_once_is_retried_and_succeeds(hass: HomeAssistant, enable_bluetooth, fast_batch):
    client, entry, ctx, entity = await boundary_flash(hass)
    try:
        real, calls = store_mod.write_cfg, []

        async def flaky(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise OtaError("settings write failed")
            return await real(*args, **kwargs)

        with patch.object(store_mod, "write_cfg", flaky):
            await entity._async_verify_after_flash()
        assert client.bindkey == OLD_KEY and cfg.get(client.cfg, "adv_crypto") == 1
        assert issue(hass, entry, REPLACED) is None and issue(hass, entry, "encryption_restore_failed") is None
    finally:
        [c.stop() for c in ctx]


# -- R8: a lost reply to the key write -----------------------------------------------------------------------------


def lose_key_reply(client, mode, read_back_fails=False):
    """The first key write (0x18 + 16 bytes) gets no reply. ``mode``: "stored" (the sensor took the key), "kept" (it did
    not) or "other" (it holds a third key)."""
    real, state = store_mod.send_command, {"lost": False, "armed": False}

    async def send(c, request, expect, *args, **kwargs):
        if request[:1] == b"\x18" and len(request) == 17 and not state["lost"]:
            state["lost"] = True
            if mode == "stored":
                await real(c, request, expect, *args, **kwargs)
            elif mode == "other":
                client.bindkey = OTHER_KEY
            state["armed"] = True
            raise NotPvvxError("no answer to the version request")
        if request == b"\x18" and state["armed"] and read_back_fails:
            raise NotPvvxError("no answer to the version request")
        return await real(c, request, expect, *args, **kwargs)

    return patch.object(store_mod, "send_command", send)


@pytest.mark.parametrize("mode", ["stored", "kept"])
async def test_a_lost_reply_in_the_write_back_is_read_back_and_retried_when_needed(
    hass: HomeAssistant, enable_bluetooth, fast_batch, caplog, mode
):
    caplog.set_level(logging.DEBUG)
    client, entry, ctx, entity = await boundary_flash(hass)
    try:
        with lose_key_reply(client, mode):
            await entity._async_verify_after_flash()
        assert client.bindkey == OLD_KEY and cfg.get(client.cfg, "adv_crypto") == 1
        assert issue(hass, entry, REPLACED) is None
        # "stored": the read-back found the key, so no second write; "kept": the key was written once, by the retry
        assert client.key_writes == 1
        await assert_no_key_anywhere(hass, entry, caplog)
    finally:
        [c.stop() for c in ctx]


async def _encryption(hass, **data):
    return await hass.services.async_call(
        DOMAIN, "set_encryption", {"entity_id": UPDATE, "enable": True, **data}, blocking=True, return_response=True
    )


def on_sensor_with_key():
    client = FakeClient(cfg=SAMPLE)
    client.cfg = SAMPLE[:2] + cfg.apply(SAMPLE, {"adv_crypto": 1}, 10, frozenset({"adv_crypto"}))
    client.bindkey = OLD_KEY
    return client


async def test_set_encryption_with_a_lost_reply_and_the_new_key_stored_succeeds(
    hass: HomeAssistant, enable_bluetooth, fast_batch, caplog
):
    caplog.set_level(logging.DEBUG)
    client = on_sensor_with_key()
    entry, calls, ctx = await setup_cfg_entry(hass, client)
    try:
        with lose_key_reply(client, "stored"):
            res = await _encryption(hass, key=KEY)
        assert client.bindkey.hex() == KEY and res[UPDATE]["encryption"] is True
        assert cfg.get(client.cfg, "adv_crypto") == 1
        await assert_no_key_anywhere(hass, entry, caplog, KEY, OLD_KEY.hex())
    finally:
        [c.stop() for c in ctx]


async def test_set_encryption_with_a_lost_reply_returns_a_generated_key_the_sensor_holds(
    hass: HomeAssistant, enable_bluetooth, fast_batch, caplog
):
    caplog.set_level(logging.DEBUG)
    client = FakeClient(cfg=SAMPLE)
    entry, calls, ctx = await setup_cfg_entry(hass, client)
    try:
        with lose_key_reply(client, "stored"):
            res = await _encryption(hass)
        assert bytes.fromhex(res[UPDATE]["bindkey"]) == client.bindkey  # the returned key is the one on the sensor
        assert res[UPDATE]["bindkey"] not in caplog.text
    finally:
        [c.stop() for c in ctx]


async def test_set_encryption_with_a_lost_reply_and_the_old_key_kept_says_nothing_changed(
    hass: HomeAssistant, enable_bluetooth, fast_batch, caplog
):
    caplog.set_level(logging.DEBUG)
    client = on_sensor_with_key()
    entry, calls, ctx = await setup_cfg_entry(hass, client)
    try:
        with lose_key_reply(client, "kept"), raises_key("key_write_failed") as info:
            await _encryption(hass, key=KEY)
        assert client.bindkey == OLD_KEY
        for secret in (KEY, OLD_KEY.hex()):
            assert secret not in str(info.value) + repr(info.value.translation_placeholders)
        await assert_no_key_anywhere(hass, entry, caplog, KEY, OLD_KEY.hex())
    finally:
        [c.stop() for c in ctx]


async def test_set_encryption_with_a_lost_reply_and_another_key_reports_it(
    hass: HomeAssistant, enable_bluetooth, fast_batch, caplog
):
    caplog.set_level(logging.DEBUG)
    client = on_sensor_with_key()
    entry, calls, ctx = await setup_cfg_entry(hass, client)
    try:
        with lose_key_reply(client, "other"), raises_key("key_write_other") as info:
            await _encryption(hass, key=KEY)
        assert OTHER_KEY.hex() not in str(info.value) + repr(info.value.translation_placeholders)
        await assert_no_key_anywhere(hass, entry, caplog, KEY, OLD_KEY.hex(), OTHER_KEY.hex())
    finally:
        [c.stop() for c in ctx]


async def test_set_encryption_with_a_lost_reply_and_a_failed_read_back_reports_it(
    hass: HomeAssistant, enable_bluetooth, fast_batch, caplog
):
    caplog.set_level(logging.DEBUG)
    client = on_sensor_with_key()
    entry, calls, ctx = await setup_cfg_entry(hass, client)
    try:
        with lose_key_reply(client, "stored", read_back_fails=True), raises_key("key_write_unknown"):
            await _encryption(hass, key=KEY)
        await assert_no_key_anywhere(hass, entry, caplog, KEY, OLD_KEY.hex())
    finally:
        [c.stop() for c in ctx]


# -- P5 -----------------------------------------------------------------------------------------------------------

PIN_ISSUE = "pin_erased_after_flash"


def bond(hass, entry):
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_PIN_BONDED: True})


async def test_a_flash_across_5_7_5_8_on_a_pin_entry_raises_the_issue_and_set_pin_clears_it(
    hass: HomeAssistant, enable_bluetooth, fast_batch
):
    client = sensor()
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        bond(hass, entry)
        from .test_review_gaps import capture_timers

        started, timer = capture_timers()
        with timer:
            await flash(hass)
            await hass.async_block_till_done()
        from .test_verify_in_progress import entity_of

        await entity_of(hass)._async_verify_after_flash()
        assert issue(hass, entry, PIN_ISSUE)
        await hass.services.async_call(
            DOMAIN, "set_pin", {"entity_id": UPDATE, "pin": 123456, "confirm": True}, blocking=True
        )
        assert client.pin_writes == 1 and issue(hass, entry, PIN_ISSUE) is None
    finally:
        [c.stop() for c in ctx]


@pytest.mark.parametrize("bonded", [False, True])
async def test_the_pin_issue_needs_a_pin_entry_and_a_boundary_flash(
    hass: HomeAssistant, enable_bluetooth, fast_batch, bonded
):
    client = sensor(flash_to=0x57 if bonded else 0x59)  # bonded: a flash that stays on one side of 5.8
    entry, calls, ctx = await setup_cfg_entry(hass, client, hw=0, version=0x57)
    try:
        if bonded:
            bond(hass, entry)
        from .test_review_gaps import capture_timers
        from .test_verify_in_progress import entity_of

        started, timer = capture_timers()
        with timer:
            try:
                await flash(hass)
            except HomeAssistantError:
                pass
            await hass.async_block_till_done()
        await entity_of(hass)._async_verify_after_flash()
        assert issue(hass, entry, PIN_ISSUE) is None
    finally:
        [c.stop() for c in ctx]


# -- E2: the texts -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("lang", ["strings", "translations/en", "translations/de"])
def test_the_issue_texts_name_keep_key_and_the_bthome_dialog(lang):
    import pathlib

    root = pathlib.Path(__file__).parent.parent / "custom_components" / "pvvx_ota"
    issues = json.loads((root / f"{lang}.json").read_text())["issues"]
    assert "keep_key" in issues["encryption_restore_failed"]["description"]
    assert "BTHome" in issues["encryption_key_replaced"]["description"]
    assert (
        "dialog" in issues["encryption_key_replaced"]["description"].lower()
        or "Dialog" in issues["encryption_key_replaced"]["description"]
    )
    assert "set_pin" in issues[PIN_ISSUE]["description"]
